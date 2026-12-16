"""Data Platform Client Infrastructure Adapter.

Contract: `odayplus.data-platform-foundation-client.v1`, `odayplus.data-platform-product-client.v1`.
Part of Task: `ODP-LEGACY-FACADE-001`.

This infrastructure adapter encapsulates communication with the generated foundation and product
contract clients published by `alfloop-dev/oday-data-platform`. It provides typed access to versioned
product models (e.g. SiteMarketContext, MarketCellProfile, CatchmentProfile, PropertyObservation)
and foundation datasets (e.g. StoreReference, StoreDayCoverage, PlatformFoundation) without exposing
raw producer tables or direct database credentials.
"""

from __future__ import annotations

import math
import re
from calendar import monthrange
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from itertools import product
from typing import Any, Protocol, TypeVar, runtime_checkable
from zoneinfo import ZoneInfo

import h3

# Foundation contracts client
from packages.oday_data_contracts_client import (
    ContractClientError as FoundationClientError,
)
from packages.oday_data_contracts_client import (
    FoundationRelease,
    FoundationVersion,
    foundation_version,
)
from packages.oday_data_contracts_client import (
    diagnostics as foundation_diagnostics,
)
from packages.oday_data_contracts_client import (
    load_release as load_foundation_release,
)
from packages.oday_data_contracts_client import (
    verify_release as verify_foundation_release,
)
from packages.oday_data_contracts_client.models import (
    EMGIPlatformFoundationConfig,
    OperationalStartObservation,
    StoreDailyPerformance,
    StoreDayCoverage,
    StoreReference,
)

# Product contracts client
from packages.oday_data_product_contracts_client import (
    ContractClientError as ProductClientError,
)
from packages.oday_data_product_contracts_client import (
    ProductRelease,
    ProductVersion,
    load_release,
    product_version,
)
from packages.oday_data_product_contracts_client import (
    diagnostics as product_diagnostics,
)
from packages.oday_data_product_contracts_client import (
    verify_release as verify_product_release,
)
from packages.oday_data_product_contracts_client.models import (
    CatchmentProfileDocument,
    MarketCellProfileDocument,
    PropertyObservationDocument,
    SiteMarketContextDocument,
)
from packages.oday_data_product_contracts_client.models.catchment_profile import (
    CatchmentBoundary,
    CatchmentCompetitors,
    CatchmentDemographics,
    CatchmentMobility,
    CatchmentProfile,
    CatchmentRent,
    CatchmentTrafficAccess,
)
from packages.oday_data_product_contracts_client.models.coverage_surface import (
    CoverageCell,
    CoverageSurface,
    DataGap,
    DataGapDocument,
)
from packages.oday_data_product_contracts_client.models.coverage_surface import (
    ReadinessReason as CoverageReason,
)
from packages.oday_data_product_contracts_client.models.market_cell_profile import (
    MarketCellCompetitors,
    MarketCellDemographics,
    MarketCellMobility,
    MarketCellProfile,
    MarketCellRent,
    MarketZoneProfile,
)
from packages.oday_data_product_contracts_client.models.property_observation import (
    ListingStatus,
    ListingStatusHistory,
    PropertyEntity,
    PropertyListingObservation,
)
from packages.oday_data_product_contracts_client.models.site_market_context import (
    PeriodGrain,
    SiteCatchment,
    SiteCompetitor,
    SiteDemand,
    SiteEvent,
    SiteListing,
    SiteMarketContext,
    SiteMobility,
    SitePOI,
    SiteRent,
    SiteTraffic,
)


class DataPlatformClientError(Exception):
    """Base exception for all DataPlatformClient infrastructure errors."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "data_platform_error",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.details = dict(details) if details else {}


class DataPlatformConnectionError(DataPlatformClientError):
    """Raised when communication with the data platform fails."""

    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message, code="data_platform_connection_error", details=details)


class DataPlatformDocumentNotFoundError(DataPlatformClientError):
    """Raised when a requested contract document or entity is not found."""

    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message, code="document_not_found", details=details)


class DataPlatformValidationError(DataPlatformClientError):
    """Raised when platform data fails schema validation.

    Public context must stay independent of unvalidated payloads and decoder
    values: parsing can fail before the product envelope is tenant-checked.
    """

    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message, code="contract_validation_error", details=details)


class DataPlatformTenantConflictError(DataPlatformValidationError):
    """Raised when a fetched envelope contains conflicting or dropped tenant identifiers."""

    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message, details=details)
        self.code = "tenant_envelope_conflict"


class DataPlatformIntegrityError(DataPlatformClientError):
    """Raised when release digests or contract lock verification fails."""

    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message, code="release_integrity_error", details=details)


@runtime_checkable
class DataPlatformTransport(Protocol):
    """Transport protocol for querying documents from the data platform."""

    def fetch_document(
        self,
        contract_id: str,
        *,
        document_id: str | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any] | None:
        """Fetch a single document payload by contract ID and optional document ID or query parameters."""
        ...

    def query_records(
        self,
        contract_id: str,
        *,
        filter_params: Mapping[str, Any] | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        """Query multiple record payloads matching filter parameters."""
        ...


# Query parameters of `emgi.coverage-surface.v1` that describe a coverage cell
# rather than the surface envelope. Consumers filter a surface down to the
# cells they asked about, so these must never be matched top-level.
COVERAGE_CELL_PARAMS = ("admin_code", "h3_index", "business_date", "readiness", "state")

# Root-document fields that carry a product document's contract/version
# identity. Only the names live here: which of them a document declares, and
# what each may hold, come from the pinned release schema of that contract.
PRODUCT_VERSION_ENVELOPE_FIELDS = ("contract_id", "contract_version", "product_version")
# Root fields naming the published document itself, where the pin declares them.
_PRODUCT_IDENTITY_FIELDS = ("document_id", "profile_id")

# Scalar fields of `emgi.coverage-surface.v1` that say whose, where and how
# complete the evidence is. They are checked against the pinned model they
# belong to, before the generated decoder fills in defaults for missing ones.
_COVERAGE_SURFACE_FIELDS = (
    "surface_id",
    "domain",
    "scope_principal_id",
    "spatial_grain",
    "temporal_grain",
    "store_timezone",
)
_COVERAGE_REASON_FIELDS = ("code", "severity", "detail", "affected_cell_count")
_COVERAGE_STATE_COUNT_FIELDS = (
    "complete",
    "empty",
    "saturated",
    "truncated",
    "partial",
    "source_error",
    "unknown",
)

# Keywords in a version-envelope field schema that annotate rather than
# constrain. Any other keyword is a constraint this boundary does not
# evaluate, so it fails closed instead of being silently skipped.
_ENVELOPE_ANNOTATION_KEYWORDS = frozenset(
    {"default", "description", "title", "examples", "$comment"}
)

_JSON_TYPE_CHECKS = {
    "string": lambda value: isinstance(value, str),
    "null": lambda value: value is None,
    "boolean": lambda value: isinstance(value, bool),
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "number": lambda value: isinstance(value, int | float) and not isinstance(value, bool),
}

_ProductDocumentT = TypeVar(
    "_ProductDocumentT",
    SiteMarketContextDocument,
    MarketCellProfileDocument,
    CatchmentProfileDocument,
    PropertyObservationDocument,
)

_FoundationDocumentT = TypeVar(
    "_FoundationDocumentT",
    EMGIPlatformFoundationConfig,
    StoreReference,
    StoreDayCoverage,
    StoreDailyPerformance,
    OperationalStartObservation,
)

_SHA256_HEX_RE = re.compile(r"^[a-f0-9]{64}$")
_DECIMAL_STR_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")
_COVERAGE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]*$")
_H3_INDEX_RE = re.compile(r"^[0-9a-fA-F]{15}$")

_PRODUCT_DOMAIN_ATTRS: dict[type[Any], tuple[str, ...]] = {
    SiteMarketContext: (
        "catchment",
        "demand",
        "poi",
        "competitor",
        "rent",
        "listing",
        "mobility",
        "traffic",
        "event",
        "coverage",
    ),
    MarketCellProfile: ("demographics", "competitors", "rent", "mobility", "coverage"),
    CatchmentProfile: ("demographics", "competitors", "rent", "mobility", "traffic", "coverage"),
}

_TIME_CONTRACT_TIMESTAMP_FIELDS = (
    "available_at",
    "build_at",
    "effective_from",
    "effective_to",
    "event_time",
    "fetched_at",
    "ingested_at",
    "knowledge_as_of",
    "label_maturity_time",
    "observed_at",
    "prediction_origin_time",
    "retracted_at",
    "source_published_at",
)

_VALID_COVERAGE_SURFACE_CELL_STATES = frozenset({
    "complete",
    "empty",
    "saturated",
    "truncated",
    "partial",
    "source_error",
    "unknown",
})
_INCOMPLETE_COVERAGE_SURFACE_CELL_STATES = frozenset({
    "saturated",
    "truncated",
    "partial",
    "source_error",
    "unknown",
})
_VALID_COVERAGE_SURFACE_READINESS = frozenset({
    "ready",
    "usable_with_gaps",
    "blocked",
    "unknown",
})
_STALE_REASON_CODE = "stale_beyond_sla"
_QUARANTINED_REASON_CODE = "quarantined_partition"
_UNKNOWN_FRESHNESS_REASON_CODE = "freshness_unknown"
# Reasons explain a readiness verdict. These are the only ones that can explain
# "ready"; any other contradicts it, however low the producer put its severity.
_READY_REASON_CODES = frozenset({
    "complete_coverage",
    "valid_zero_evidence",
    "point_in_time_withheld",
})
# The facts a surface can state about a cell. A cell bears one when it is labelled
# accordingly: freshness "stale" or "unknown", or any readiness but "ready".
_STALE = "stale"
_UNDATED = "undated"
_WITHDRAWN = "withdrawn"
_FACT_BY_REASON_CODE = {
    _STALE_REASON_CODE: _STALE,
    _UNKNOWN_FRESHNESS_REASON_CODE: _UNDATED,
}
# Reasons whose ``affected_cell_count`` is no number of cells. The pinned producer
# counts a missing cell twice when it is also quarantined, counts searches for
# "search_incomplete" and proofs for "point_in_time_withheld"; they still say that
# some cell is missing, or nothing about cells unless they name evidence or their
# severity says that a cell cannot be used.
_REASON_CODES_OF_SOME_CELL = frozenset({"source_error", "unobserved_partition"})
_REASON_CODES_OF_NO_CELL = frozenset({"search_incomplete", *_READY_REASON_CODES})
_WITHHELD_REASON_CODE = "point_in_time_withheld"
# What a surface fails when it states a fact and no cell can be the one that bears it.
_UNATTRIBUTED_VIOLATIONS = {
    _STALE_REASON_CODE: "freshness.stale_cell_count:unattributed_stale_cells",
    _UNKNOWN_FRESHNESS_REASON_CODE: "freshness.unknown_cell_count:unattributed_unknown_cells",
    _QUARANTINED_REASON_CODE: "cells.readiness:unattributed_quarantined_cells",
}


_GapScope = tuple[frozenset[int], list[tuple[frozenset[int], frozenset[int]]], frozenset[int]]


@dataclass(frozen=True)
class _CoverageClaim:
    """One statement of a coverage surface that cells are stale, undated or withdrawn.

    Cells are given by position. ``concerned`` are those the statement is certainly
    about, ``possible`` also those it leaves open, and ``count`` how many it says
    there are at least. ``scope`` is the gap telling apart what it is about.
    ``unlikely`` are possible cells that name other evidence of some kind the gap
    names: what they leave out keeps them in doubt, but does not make them bear it.
    """

    fact: str
    told_by: str
    concerned: frozenset[int] = frozenset()
    possible: frozenset[int] = frozenset()
    count: int = 0
    proven_by_age: bool = False
    contradicted: str = ""
    unattributed: str = ""
    scope: DataGap | None = None
    unlikely: frozenset[int] = frozenset()


_ALLOWED_FOUNDATION_BACKENDS = frozenset({"local", "gcs", "s3"})
_COMPLETE_COVERAGE_STATES = frozenset({"complete", "empty"})
_VALID_COVERAGE_STATES = frozenset({
    "complete",
    "partial",
    "empty",
    "missing",
    "withheld",
    "quarantined",
    "stale",
    "degraded",
    "unobserved",
})
_VALID_FRESHNESS_STATES = frozenset({"fresh", "stale", "unknown", "not_applicable"})
# Note: "empty" is valid affirmative negative evidence (e.g. 0 competitors), not unusable.
_UNUSABLE_DOMAIN_COVERAGE_STATES = frozenset({
    "quarantined",
    "withheld",
    "stale",
    "missing",
    "unobserved",
})
# Note: "transport" and "events" are intentionally excluded from _STALE_STRICT_DOMAINS when
# absent from domain_coverage/blocked_domains, because existing immutable contract fixtures
# (tests/contract/test_market_intelligence_api.py) publish TRANSPORT:stale on ready site/cell
# contexts (asserting traffic.hourly_volume_vph==1200 and domains.traffic.freshness_state=="stale")
# and EVENTS:stale on usable_with_gaps contexts.
_STALE_STRICT_DOMAINS = frozenset({
    "geography",
    "catchment",
    "demographics",
    "demand",
    "poi",
    "competitor",
    "competitors",
    "competition",
    "rent",
    "listing",
    "listings",
    "property",
    "mobility",
})

_SITE_CONTEXT_DOMAIN_ATTR_MAP: dict[str, str] = {
    "geography": "catchment",
    "catchment": "catchment",
    "demographics": "demand",
    "demand": "demand",
    "poi": "poi",
    "competitor": "competitor",
    "competitors": "competitor",
    "competition": "competitor",
    "rent": "rent",
    "listing": "listing",
    "listings": "listing",
    "property": "listing",
    "mobility": "mobility",
    "transport": "traffic",
    "traffic": "traffic",
    "events": "event",
    "event": "event",
}

_CATCHMENT_DOMAIN_ATTR_MAP: dict[str, str] = {
    "demographics": "demographics",
    "demand": "demographics",
    "competitor": "competitors",
    "competitors": "competitors",
    "competition": "competitors",
    "rent": "rent",
    "mobility": "mobility",
    "transport": "traffic",
    "traffic": "traffic",
}

_CELL_DOMAIN_ATTR_MAP: dict[str, str] = {
    "demographics": "demographics",
    "demand": "demographics",
    "competitor": "competitors",
    "competitors": "competitors",
    "competition": "competitors",
    "rent": "rent",
    "mobility": "mobility",
}

_ZONE_DOMAIN_ATTR_MAP: dict[str, str] = {
    "demographics": "aggregated_demographics",
    "demand": "aggregated_demographics",
    "competitor": "aggregated_competitors",
    "competitors": "aggregated_competitors",
    "competition": "aggregated_competitors",
    "rent": "aggregated_rent",
    "mobility": "aggregated_mobility",
}

_PRODUCT_ITEM_DOMAIN_ATTR_MAPS: dict[type[Any], dict[str, str]] = {
    SiteMarketContext: _SITE_CONTEXT_DOMAIN_ATTR_MAP,
    CatchmentProfile: _CATCHMENT_DOMAIN_ATTR_MAP,
    MarketCellProfile: _CELL_DOMAIN_ATTR_MAP,
    MarketZoneProfile: _ZONE_DOMAIN_ATTR_MAP,
}

_NumericBound = tuple[str, float | None, float | None]

_SOURCE_SUPPORT_BOUNDS: dict[str, _NumericBound] = {
    "observation_count": ("integer", 0.0, None),
    "sample_count": ("integer", 0.0, None),
    "uncertainty_pct": ("number", 0.0, 100.0),
}

_COMPONENT_REF_BOUNDS: dict[str, _NumericBound] = {
    "row_count": ("integer", 0.0, None),
    "size_bytes": ("integer", 0.0, None),
}

_SITE_IDENTITY_BOUNDS: dict[str, _NumericBound] = {
    "latitude": ("number", -90.0, 90.0),
    "longitude": ("number", -180.0, 180.0),
    "h3_resolution": ("integer", 0.0, 15.0),
}

_CATCHMENT_BOUNDS: dict[str, _NumericBound] = {
    "area_sq_meters": ("number", 0.0, None),
    "cutoff_seconds": ("integer", 1.0, None),
    "h3_resolution": ("integer", 0.0, 15.0),
    "isochrone_cutoff_minutes": ("number", 0.0, None),
    "total_cells_count": ("integer", 0.0, None),
}

_DEMAND_BOUNDS: dict[str, _NumericBound] = {
    "total_population": ("number", 0.0, None),
    "male_population": ("number", 0.0, None),
    "female_population": ("number", 0.0, None),
    "household_count": ("number", 0.0, None),
    "density_per_sq_km": ("number", 0.0, None),
    "daytime_population_ratio": ("number", 0.0, None),
    "uncertainty_pct": ("number", 0.0, 100.0),
}

_CELL_DEMOGRAPHICS_BOUNDS: dict[str, _NumericBound] = {
    "total_population": ("decimal_number", 0.0, None),
    "male_population": ("decimal_number", 0.0, None),
    "female_population": ("decimal_number", 0.0, None),
    "household_count": ("decimal_number", 0.0, None),
    "daytime_population_ratio": ("number", 0.0, None),
    "uncertainty_pct": ("number", 0.0, 100.0),
}

_POI_BOUNDS: dict[str, _NumericBound] = {
    "total_poi_count": ("integer", 0.0, None),
    "convenience_stores_count": ("integer", 0.0, None),
    "commercial_centers_count": ("integer", 0.0, None),
    "transit_stations_count": ("integer", 0.0, None),
    "schools_count": ("integer", 0.0, None),
    "hospitals_count": ("integer", 0.0, None),
    "restaurants_count": ("integer", 0.0, None),
    "density_per_sq_km": ("number", 0.0, None),
}

_COMPETITOR_BOUNDS: dict[str, _NumericBound] = {
    "active_competitors": ("integer", 0.0, None),
    "total_competitors": ("integer", 0.0, None),
    "competitor_density_per_sq_km": ("number", 0.0, None),
    "competitor_density": ("number", 0.0, None),
    "total_capacity": ("number", 0.0, None),
    "average_capacity": ("number", 0.0, None),
    "capacity_sample_count": ("integer", 0.0, None),
}

_RENT_BOUNDS: dict[str, _NumericBound] = {
    "mean_rent_per_ping": ("number", 0.0, None),
    "median_rent_per_ping": ("number", 0.0, None),
    "p25_rent_per_ping": ("number", 0.0, None),
    "p75_rent_per_ping": ("number", 0.0, None),
    "sample_count": ("integer", 0.0, None),
    "weighted_sample_count": ("number", 0.0, None),
    "confidence_pct": ("number", 0.0, 100.0),
    "uncertainty_pct": ("number", 0.0, 100.0),
}

_CELL_RENT_BOUNDS: dict[str, _NumericBound] = {
    "mean_rent_per_ping": ("decimal_number", 0.0, None),
    "median_rent_per_ping": ("decimal_number", 0.0, None),
    "p25_rent_per_ping": ("decimal_number", 0.0, None),
    "p75_rent_per_ping": ("decimal_number", 0.0, None),
    "sample_count": ("integer", 0.0, None),
    "weighted_sample_count": ("decimal_number", 0.0, None),
    "confidence_pct": ("number", 0.0, 100.0),
    "uncertainty_pct": ("number", 0.0, 100.0),
}

_LISTING_DOMAIN_BOUNDS: dict[str, _NumericBound] = {
    "active_listings_count": ("integer", 0.0, None),
    "mean_asking_rent_per_ping": ("number", 0.0, None),
    "median_asking_rent_per_ping": ("number", 0.0, None),
    "p25_asking_rent_per_ping": ("number", 0.0, None),
    "p75_asking_rent_per_ping": ("number", 0.0, None),
    "average_area_ping": ("number", 0.0, None),
    "median_days_on_market": ("number", 0.0, None),
}

_MOBILITY_BOUNDS: dict[str, _NumericBound] = {
    "activity_population": ("number", 0.0, None),
    "resident_population": ("number", 0.0, None),
    "visitor_population": ("number", 0.0, None),
    "worker_population": ("number", 0.0, None),
    "dwell_time_minutes": ("number", 0.0, None),
    "uncertainty_pct": ("number", 0.0, 100.0),
}

_TRAFFIC_BOUNDS: dict[str, _NumericBound] = {
    "hourly_volume_vph": ("integer", 0.0, None),
    "mean_speed_kph": ("number", 0.0, None),
    "motorcycle_hourly_volume": ("integer", 0.0, None),
    "motorcycle_ratio": ("number", 0.0, 1.0),
    "parking_facilities_count": ("integer", 0.0, None),
    "speed_ratio": ("number", 0.0, None),
    "total_parking_spaces": ("integer", 0.0, None),
    "transit_daily_boardings": ("integer", 0.0, None),
    "transit_lines_count": ("integer", 0.0, None),
    "transit_stops_count": ("integer", 0.0, None),
}

_EVENT_BOUNDS: dict[str, _NumericBound] = {
    "active_events_count": ("integer", 0.0, None),
    "upcoming_events_count": ("integer", 0.0, None),
}

_EVENT_SUMMARY_BOUNDS: dict[str, _NumericBound] = {
    "confidence": ("number", 0.0, 1.0),
    "distance_meters": ("number", 0.0, None),
}

_PROPERTY_ENTITY_BOUNDS: dict[str, _NumericBound] = {
    "latitude": ("number", -90.0, 90.0),
    "longitude": ("number", -180.0, 180.0),
    "total_floors": ("integer", 0.0, None),
}

_LISTING_OBS_BOUNDS: dict[str, _NumericBound] = {
    "deposit": ("decimal_number", 0.0, None),
    "floor_area_ping": ("decimal_number", 0.0, None),
    "floor_area_sqm": ("decimal_number", 0.0, None),
    "monthly_rent": ("decimal_number", 0.0, None),
    "unit_rent_per_ping": ("decimal_number", 0.0, None),
}

_STATUS_HISTORY_BOUNDS: dict[str, _NumericBound] = {
    "days_on_market": ("number", 0.0, None),
}

_STATUS_TRANSITION_BOUNDS: dict[str, _NumericBound] = {
    "duration_on_market_days": ("number", 0.0, None),
    "price_before": ("decimal_number", 0.0, None),
    "price_after": ("decimal_number", 0.0, None),
}

_CELL_ITEM_BOUNDS: dict[str, _NumericBound] = {
    "centroid_lat": ("number", -90.0, 90.0),
    "centroid_lng": ("number", -180.0, 180.0),
    "h3_resolution": ("integer", 0.0, 15.0),
}

_ZONE_ITEM_BOUNDS: dict[str, _NumericBound] = {
    "h3_resolution": ("integer", 0.0, 15.0),
    "total_cells_count": ("integer", 1.0, None),
}

_CATCHMENT_ORIGIN_BOUNDS: dict[str, _NumericBound] = {
    "latitude": ("number", -90.0, 90.0),
    "longitude": ("number", -180.0, 180.0),
}

_FOUNDATION_CONFIG_BOUNDS: dict[str, _NumericBound] = {
    "h3_resolution": ("integer", 0.0, 15.0),
    "source_max_retries": ("integer", 0.0, None),
    "source_timeout_seconds": ("number", 1.0, None),
}

_STORE_DAILY_PERFORMANCE_BOUNDS: dict[str, _NumericBound] = {
    "gross_amount": ("decimal_number", 0.0, None),
    "paid_amount": ("decimal_number", 0.0, None),
    "transaction_count": ("integer", 0.0, None),
}

_STORE_COVERAGE_BOUNDS: dict[str, _NumericBound] = {
    "expected_count": ("integer", 0.0, None),
    "observed_count": ("integer", 0.0, None),
    "saturation_limit": ("decimal_number", None, None),
    "truncation_limit": ("integer", 0.0, None),
}

_DOMAIN_BOUNDS_BY_TYPE: dict[type[Any], dict[str, _NumericBound]] = {
    SiteCatchment: _CATCHMENT_BOUNDS,
    CatchmentBoundary: _CATCHMENT_BOUNDS,
    SiteDemand: _DEMAND_BOUNDS,
    CatchmentDemographics: _DEMAND_BOUNDS,
    MarketCellDemographics: _CELL_DEMOGRAPHICS_BOUNDS,
    SitePOI: _POI_BOUNDS,
    SiteCompetitor: _COMPETITOR_BOUNDS,
    CatchmentCompetitors: _COMPETITOR_BOUNDS,
    MarketCellCompetitors: _COMPETITOR_BOUNDS,
    SiteRent: _RENT_BOUNDS,
    CatchmentRent: _RENT_BOUNDS,
    MarketCellRent: _CELL_RENT_BOUNDS,
    SiteListing: _LISTING_DOMAIN_BOUNDS,
    SiteMobility: _MOBILITY_BOUNDS,
    CatchmentMobility: _MOBILITY_BOUNDS,
    MarketCellMobility: _MOBILITY_BOUNDS,
    SiteTraffic: _TRAFFIC_BOUNDS,
    CatchmentTrafficAccess: _TRAFFIC_BOUNDS,
    SiteEvent: _EVENT_BOUNDS,
}

# Domain fields telling how a domain was obtained, how much evidence it rests on,
# how good that is or why it is missing. These explain a gap and may accompany an
# unusable domain; any other field is a measure, including one a later pin adds.
_DOMAIN_SUPPORT_FIELDS = frozenset({
    "status",
    "unavailable_reason",
    "source_support",
    "sample_count",
    "weighted_sample_count",
    "capacity_sample_count",
    "confidence_pct",
    "uncertainty_pct",
    "fallback_level",
    "property_tier",
    "is_calibrated",
    "weight_method",
    "weight_methods",
    # What a catchment was asked to be, not what was found.
    "catchment_id",
    "travel_mode",
    "cutoff_seconds",
    "isochrone_cutoff_minutes",
    "routing_engine",
    "graph_version",
    "h3_resolution",
    "estimation_status",
    "is_scooter_estimated",
    "quality_flags",
})

_DOMAIN_REQUIRED_NUMERIC_FIELDS_BY_TYPE: dict[type[Any], tuple[str, ...]] = {
    MarketCellRent: ("sample_count",),
    SiteRent: ("sample_count",),
    CatchmentRent: ("sample_count",),
    MarketCellCompetitors: ("active_competitors", "total_competitors", "capacity_sample_count"),
    SiteCompetitor: ("capacity_sample_count",),
    CatchmentCompetitors: ("capacity_sample_count",),
    SitePOI: (
        "commercial_centers_count",
        "convenience_stores_count",
        "hospitals_count",
        "restaurants_count",
        "schools_count",
        "transit_stations_count",
    ),
    SiteCatchment: ("cutoff_seconds", "h3_resolution", "total_cells_count"),
    CatchmentBoundary: ("cutoff_seconds", "h3_resolution", "total_cells_count"),
}


def _add_tenant_value(value: Any, tenants: set[str]) -> None:
    if value is not None:
        cleaned = str(value).strip()
        if cleaned:
            tenants.add(cleaned)


_PRIMITIVE_TENANT_SKIP_TYPES = (str, bytes, int, float, bool, Decimal, datetime, date, Enum)


def _collect_tenants_recursive(value: Any, tenants: set[str], seen: set[int]) -> None:
    if value is None or isinstance(value, _PRIMITIVE_TENANT_SKIP_TYPES):
        return
    obj_id = id(value)
    if obj_id in seen:
        return
    seen.add(obj_id)

    if isinstance(value, Mapping):
        _add_tenant_value(value.get("tenant_id"), tenants)
        _add_tenant_value(value.get("tenantId"), tenants)
        for nested in value.values():
            _collect_tenants_recursive(nested, tenants, seen)
        return

    if isinstance(value, (list, tuple, set, frozenset)):
        for element in value:
            _collect_tenants_recursive(element, tenants, seen)
        return

    if is_dataclass(value) and not isinstance(value, type):
        _add_tenant_value(getattr(value, "tenant_id", None), tenants)
        _add_tenant_value(getattr(value, "tenantId", None), tenants)
        for dc_field in fields(value):
            _collect_tenants_recursive(getattr(value, dc_field.name), tenants, seen)
        return

    _add_tenant_value(getattr(value, "tenant_id", None), tenants)
    _add_tenant_value(getattr(value, "tenantId", None), tenants)
    if hasattr(value, "metadata"):
        _collect_tenants_recursive(getattr(value, "metadata", None), tenants, seen)


_COVERAGE_ENVELOPE_TENANT_CONTRACTS = frozenset({"oday.store-coverage.v1"})


def _collect_direct_item_tenants(
    item: Any, tenants: set[str], *, include_direct_metadata: bool
) -> None:
    if item is None:
        return
    if isinstance(item, Mapping):
        _add_tenant_value(item.get("tenant_id"), tenants)
        if include_direct_metadata:
            meta = item.get("metadata")
            if isinstance(meta, Mapping):
                _add_tenant_value(meta.get("tenant_id"), tenants)
                _add_tenant_value(meta.get("tenantId"), tenants)
        return

    _add_tenant_value(getattr(item, "tenant_id", None), tenants)
    if include_direct_metadata:
        meta = getattr(item, "metadata", None)
        if isinstance(meta, Mapping):
            _add_tenant_value(meta.get("tenant_id"), tenants)
            _add_tenant_value(meta.get("tenantId"), tenants)


def extract_authoritative_envelope_tenants(
    envelope: Any,
    *,
    contract_id: str | None = None,
) -> set[str]:
    """Collect tenant identifiers from authoritative current-ownership fields only.

    Only direct declared document-level ownership fields (and direct
    ``coverage`` tenant fields on contracts that declare ``coverage`` as an
    ownership envelope, i.e. ``oday.store-coverage.v1`` / ``StoreDayCoverage``)
    prove current ownership. Child items (``properties``,
    ``listing_observations``), undeclared wrapper fields, and nested structures
    (e.g. ``metadata["previous_owner"]``, ``status_histories``) are scanned by
    ``extract_envelope_tenants`` for conflict detection, never as proof of
    document or sibling-target ownership.
    """
    if envelope is None:
        return set()
    tenants: set[str] = set()
    _collect_direct_item_tenants(envelope, tenants, include_direct_metadata=True)

    if isinstance(envelope, StoreDayCoverage) or (
        contract_id is not None and contract_id in _COVERAGE_ENVELOPE_TENANT_CONTRACTS
    ):
        coverage = (
            envelope.get("coverage")
            if isinstance(envelope, Mapping)
            else getattr(envelope, "coverage", None)
        )
        if coverage is not None:
            _collect_direct_item_tenants(coverage, tenants, include_direct_metadata=False)

    return tenants


def extract_envelope_tenants(envelope: Any) -> set[str]:
    """Collect every non-empty tenant identifier declared anywhere on an envelope or its items."""
    if envelope is None:
        return set()
    tenants: set[str] = set()
    _collect_tenants_recursive(envelope, tenants, set())
    return tenants


def with_document_tenant[ItemT: (PropertyEntity, PropertyListingObservation)](
    item: ItemT, doc: PropertyObservationDocument
) -> ItemT:
    """``item`` as used apart from ``doc``, carrying the tenant its document states."""
    owner = next(iter(extract_authoritative_envelope_tenants(doc)), None)
    if owner is None or extract_envelope_tenants(item):
        return item
    return replace(item, metadata={**item.metadata, "tenant_id": owner})


def check_raw_tenant_integrity(contract_id: str, raw: Mapping[str, Any], doc: Any) -> None:
    """Reject conflicting or dropped tenant identifiers before decoded models lose them."""
    raw_tenants = extract_envelope_tenants(raw)
    decoded_tenants = extract_envelope_tenants(doc)
    raw_auth = extract_authoritative_envelope_tenants(raw, contract_id=contract_id)
    decoded_auth = extract_authoritative_envelope_tenants(doc, contract_id=contract_id)
    if len(raw_tenants) > 1:
        raise DataPlatformTenantConflictError(
            "Document payload contains conflicting tenant identifiers",
            details={
                "contract_id": contract_id,
                "reason": "conflicting_tenant_envelope",
                "integrity_violations": ["tenant_id:conflict"],
            },
        )
    if (raw_tenants - decoded_tenants) or (raw_auth - decoded_auth):
        raise DataPlatformTenantConflictError(
            "Document payload contains tenant identifier dropped during decoding",
            details={
                "contract_id": contract_id,
                "reason": "dropped_tenant_envelope",
                "integrity_violations": ["tenant_id:dropped"],
            },
        )


_check_raw_tenant_integrity = check_raw_tenant_integrity


def normalize_domain_key(key: Any) -> str:
    """Normalize a domain identifier across casing, whitespace, and punctuation."""
    candidate = getattr(key, "value", key)
    return re.sub(r"[\s-]+", "_", str(candidate).strip().casefold())


_normalize_domain_key = normalize_domain_key


def _names_listing(
    identity: tuple[Any, Any, Any],
    *,
    listing_id: str | None = None,
    source_listing_id: str | None = None,
    property_id: str | None = None,
) -> bool:
    """Whether one listing satisfies every condition the caller gave.

    ``identity`` is its (listing_obs_id, source_listing_id, property_id).
    ``listing_id`` may be either of its IDs; ``source_listing_id`` only the source's.
    """
    obs_id, source_id, owner_id = identity
    return (
        (property_id is None or owner_id == property_id)
        and (source_listing_id is None or source_id == source_listing_id)
        and (listing_id is None or listing_id in (obs_id, source_id))
    )


def _listing_identity(obs: PropertyListingObservation) -> tuple[str, str | None, str]:
    return (obs.listing_obs_id, obs.source_listing_id, obs.property_id)


def select_matching_listing_observation(
    observations: Sequence[PropertyListingObservation],
    *,
    listing_id: str | None = None,
    source_listing_id: str | None = None,
    property_id: str | None = None,
    contract_id: str = "emgi.property-observation.v1",
) -> PropertyListingObservation | None:
    """Select a single listing observation satisfying all explicit target conditions."""
    matched = [
        obs
        for obs in observations
        if _names_listing(
            _listing_identity(obs),
            listing_id=listing_id,
            source_listing_id=source_listing_id,
            property_id=property_id,
        )
    ]

    if listing_id is not None or source_listing_id is not None:
        if not matched:
            return None
        if len(matched) > 1:
            raise DataPlatformValidationError(
                "PropertyListingObservation target match is ambiguous",
                details={
                    "contract_id": contract_id,
                    "integrity_violations": ["listing_observations:ambiguous_target"],
                },
            )
        return matched[0]

    if property_id is not None:
        return matched[0] if len(matched) == 1 else None

    return observations[0] if len(observations) == 1 else None


def select_matching_property_entity(
    properties: Sequence[PropertyEntity],
    *,
    property_id: str | None = None,
    allow_singleton_fallback: bool = False,
    contract_id: str = "emgi.property-observation.v1",
) -> PropertyEntity | None:
    """Select a single PropertyEntity matching ``property_id``, rejecting ambiguous duplicates."""
    if property_id is not None:
        matched = [prop for prop in properties if prop.property_id == property_id]
        if len(matched) > 1:
            raise DataPlatformValidationError(
                "PropertyEntity target match is ambiguous",
                details={
                    "contract_id": contract_id,
                    "integrity_violations": ["properties:ambiguous_target"],
                },
            )
        return matched[0] if len(matched) == 1 else None
    return properties[0] if allow_singleton_fallback and len(properties) == 1 else None


# Observation metadata key naming why a document read cannot offer the listing as
# evidence. The document stays readable as history; intake refuses the listing.
LISTING_EVIDENCE_CONFLICTS_KEY = "evidence_conflicts"

WITHDRAWN_LISTING_STATUSES: frozenset[ListingStatus] = frozenset(
    {
        ListingStatus.REMOVED,
        ListingStatus.EXPIRED,
        ListingStatus.DELISTED,
        ListingStatus.OFF_MARKET,
        ListingStatus.RENTED,
    }
)


def _latest_valid_timestamp(values: Sequence[Any]) -> datetime | None:
    latest: datetime | None = None
    for raw in values:
        dt = _parse_iso_timestamp(raw) if raw is not None else None
        if dt is None:
            continue
        if latest is None or _compare_ts(latest, dt):
            latest = dt
    return latest


def select_matching_status_history(
    histories: Sequence[ListingStatusHistory],
    *,
    listing_obs: PropertyListingObservation | None,
    target_prop_id: str | None,
    contract_id: str = "emgi.property-observation.v1",
) -> ListingStatusHistory | None:
    """Select a unique ListingStatusHistory for an observation or property, rejecting conflicts.

    Several listings at one property each have their own history: none of them is
    *the* history of the property, but only two versions for one listing conflict.
    """
    if listing_obs is not None:
        matched = [
            hist
            for hist in histories
            if hist.listing_obs_id == listing_obs.listing_obs_id
            and (target_prop_id is None or hist.property_id == target_prop_id)
        ]
    elif target_prop_id is not None:
        matched = [hist for hist in histories if hist.property_id == target_prop_id]
    else:
        return histories[0] if len(histories) == 1 else None

    distinct: list[ListingStatusHistory] = []
    for hist in matched:
        if not any(existing == hist for existing in distinct):
            distinct.append(hist)
    if len({hist.listing_obs_id for hist in distinct}) != len(distinct):
        raise DataPlatformValidationError(
            "ListingStatusHistory target match is ambiguous",
            details={
                "contract_id": contract_id,
                "integrity_violations": ["status_histories:ambiguous_target"],
            },
        )
    return distinct[0] if len(distinct) == 1 else None


def resolve_effective_listing_status(
    observation: PropertyListingObservation,
    status_history: ListingStatusHistory | None,
) -> ListingStatus:
    """Resolve effective listing status, preventing active adoption of withdrawn history."""
    if status_history is None or status_history.listing_obs_id != observation.listing_obs_id:
        return observation.listing_status
    return _status_after_history(
        observation.listing_status,
        _latest_valid_timestamp((observation.last_seen_at, observation.observed_at)),
        status_history,
    )


def withdrawn_listings(
    observations: Iterable[PropertyListingObservation],
    histories: Iterable[ListingStatusHistory],
) -> dict[str, ListingStatus]:
    """The listings that observations and histories, taken together, withdraw.

    A history may be all that is published about a listing; it then speaks alone.
    """
    observations, histories = list(observations), list(histories)
    observed = {obs.listing_obs_id for obs in observations}
    statuses = [
        (obs.listing_obs_id, resolve_effective_listing_status(obs, history))
        for obs in observations
        for history in (None, *histories)
    ] + [
        (history.listing_obs_id, _status_after_history(history.current_status, None, history))
        for history in histories
        if history.listing_obs_id not in observed
    ]
    return {name: status for name, status in statuses if status in WITHDRAWN_LISTING_STATUSES}


def _status_after_history(
    status: ListingStatus, obs_ts: datetime | None, status_history: ListingStatusHistory
) -> ListingStatus:
    """A status seen at ``obs_ts``, unless the listing's own history withdrew it since."""
    hist_ts = _latest_valid_timestamp(
        (
            status_history.last_seen_at,
            *(tr.transition_time for tr in status_history.transitions),
        )
    )
    if status_history.current_status in WITHDRAWN_LISTING_STATUSES and (
        obs_ts is None or hist_ts is None or _compare_ts(obs_ts, hist_ts)
    ):
        return status_history.current_status

    latest_tr_ts: datetime | None = None
    latest_tr_statuses: list[ListingStatus] = []
    for tr in status_history.transitions:
        tr_dt = _parse_iso_timestamp(tr.transition_time)
        if tr_dt is None:
            continue
        if latest_tr_ts is None or not _compare_ts(tr_dt, latest_tr_ts):
            latest_tr_ts = tr_dt
            latest_tr_statuses = [tr.to_status]
        elif _compare_ts(tr_dt, latest_tr_ts) and _compare_ts(latest_tr_ts, tr_dt):
            latest_tr_statuses.append(tr.to_status)

    if latest_tr_statuses and (
        obs_ts is None or latest_tr_ts is None or _compare_ts(obs_ts, latest_tr_ts)
    ):
        for status_val in latest_tr_statuses:
            if status_val in WITHDRAWN_LISTING_STATUSES:
                return status_val

    return status


def select_matching_site_market_context(
    contexts: Sequence[SiteMarketContext],
    *,
    site_id: str,
    period_grain: PeriodGrain,
    period_key: str | None = None,
    contract_id: str = "emgi.site-market-context.v1",
) -> SiteMarketContext | None:
    """Select a single SiteMarketContext matching site/period, rejecting ambiguous duplicates."""
    matched: list[SiteMarketContext] = []
    for ctx in contexts:
        if ctx.identity.site_id == site_id:
            if ctx.period_grain != period_grain:
                continue
            if period_key is not None and ctx.period_key != period_key:
                continue
            matched.append(ctx)
    if len(matched) > 1:
        raise DataPlatformValidationError(
            "SiteMarketContext target match is ambiguous",
            details={
                "contract_id": contract_id,
                "integrity_violations": ["contexts:ambiguous_target"],
            },
        )
    return matched[0] if len(matched) == 1 else None


def same_h3_cell(left: Any, right: Any) -> bool:
    """Whether two values are spellings of one real H3 cell (hex digits ignore case)."""
    return (
        isinstance(left, str)
        and isinstance(right, str)
        and left.lower() == right.lower()
        and _H3_INDEX_RE.match(left) is not None
        and h3.is_valid_cell(left)
    )


def names_market_cell(target: Any, *, cell_id: Any, h3_index: Any) -> bool:
    """Whether ``target`` names a cell by its exact ``cell_id`` or by its H3 index.

    Only the H3 index ignores letter case: a ``cell_id`` is an opaque key, even
    when it happens to look like the index of some other cell.
    """
    return target in (cell_id, h3_index) or same_h3_cell(h3_index, target)


def coverage_cell_value(cell: Any, name: str) -> Any:
    """One published field of a coverage cell, raw or decoded.

    A cell may publish its H3 index or admin code only inside ``query_geometry``;
    wherever it is, it is the same place to a check and to a query.
    """

    def read(source: Any) -> Any:
        return source.get(name) if isinstance(source, Mapping) else getattr(source, name, None)

    value = read(cell)
    if not value and name in ("h3_index", "admin_code"):
        is_raw = isinstance(cell, Mapping)
        value = read(cell.get("query_geometry") if is_raw else cell.query_geometry)
    return value


def coverage_cell_matches(cell: Any, predicates: Mapping[str, Any]) -> bool:
    """Whether a coverage cell, raw or decoded, satisfies every query predicate."""
    for name, target in predicates.items():
        value = coverage_cell_value(cell, name)
        if str(value) != str(target) and not (name == "h3_index" and same_h3_cell(value, target)):
            return False
    return True


def _h3_cells_overlap(left: str, right: str) -> bool:
    """Whether one of two valid H3 cells is, or contains, the other."""
    coarse, fine = sorted((left, right), key=h3.get_resolution)
    return same_h3_cell(h3.cell_to_parent(fine, h3.get_resolution(coarse)), coarse)


def select_matching_market_cell_profile(
    cells: Sequence[MarketCellProfile],
    *,
    cell_id: str,
    period_grain: PeriodGrain,
    period_key: str | None = None,
    contract_id: str = "emgi.market-cell-profile.v1",
) -> MarketCellProfile | None:
    """Select a single MarketCellProfile matching cell_id/h3_index and period, rejecting ambiguous matches."""
    matched: list[MarketCellProfile] = []
    for cell in cells:
        if names_market_cell(cell_id, cell_id=cell.cell_id, h3_index=cell.h3_index):
            if cell.period_grain != period_grain:
                continue
            if period_key is not None and cell.period_key != period_key:
                continue
            matched.append(cell)
    if len(matched) > 1:
        raise DataPlatformValidationError(
            "MarketCellProfile target match is ambiguous",
            details={
                "contract_id": contract_id,
                "integrity_violations": ["cells:ambiguous_target"],
            },
        )
    return matched[0] if len(matched) == 1 else None


def select_matching_catchment_profile(
    profiles: Sequence[CatchmentProfile],
    *,
    catchment_id: str,
    period_grain: PeriodGrain,
    period_key: str | None = None,
    contract_id: str = "emgi.catchment-profile.v1",
) -> CatchmentProfile | None:
    """Select a single CatchmentProfile matching profile_id/boundary and period, rejecting ambiguous matches."""
    matched: list[CatchmentProfile] = []
    for prof in profiles:
        is_match = prof.profile_id == catchment_id or (
            hasattr(prof, "boundary") and prof.boundary.catchment_id == catchment_id
        )
        if is_match:
            if prof.period_grain != period_grain:
                continue
            if period_key is not None and prof.period_key != period_key:
                continue
            matched.append(prof)
    if len(matched) > 1:
        raise DataPlatformValidationError(
            "CatchmentProfile target match is ambiguous",
            details={
                "contract_id": contract_id,
                "integrity_violations": ["profiles:ambiguous_target"],
            },
        )
    return matched[0] if len(matched) == 1 else None


def extract_property_observation_cutoffs(
    doc: PropertyObservationDocument,
) -> list[tuple[str, datetime]]:
    """Extract upper-bound observation timestamps from a document."""
    cutoffs: list[tuple[str, datetime]] = []
    created_dt = _parse_iso_timestamp(doc.created_at)
    if created_dt is not None:
        cutoffs.append(("created_at", created_dt))
    if doc.knowledge_as_of is not None:
        knowledge_dt = _parse_iso_timestamp(doc.knowledge_as_of)
        if knowledge_dt is not None:
            cutoffs.append(("knowledge_as_of", knowledge_dt))
    return cutoffs


def validate_property_entity_cutoffs(
    prop: PropertyEntity,
    *,
    cutoffs: Sequence[tuple[str, datetime]],
    violations: list[str],
) -> None:
    """Verify a PropertyEntity does not post-date observation cutoffs."""
    created_dt = _parse_iso_timestamp(prop.created_at)
    updated_dt = _parse_iso_timestamp(prop.updated_at)
    for cutoff_label, cutoff_dt in cutoffs:
        if created_dt is not None and not _compare_ts(created_dt, cutoff_dt):
            violations.append(f"properties.created_at:after_{cutoff_label}")
        if updated_dt is not None and not _compare_ts(updated_dt, cutoff_dt):
            violations.append(f"properties.updated_at:after_{cutoff_label}")


def validate_status_history_cutoffs(
    hist: ListingStatusHistory,
    *,
    cutoffs: Sequence[tuple[str, datetime]],
    violations: list[str],
) -> None:
    """Verify a ListingStatusHistory and its transitions do not post-date observation cutoffs."""
    first_dt = _parse_iso_timestamp(hist.first_seen_at)
    last_dt = _parse_iso_timestamp(hist.last_seen_at)
    for cutoff_label, cutoff_dt in cutoffs:
        if first_dt is not None and not _compare_ts(first_dt, cutoff_dt):
            violations.append(f"status_histories.first_seen_at:after_{cutoff_label}")
        if last_dt is not None and not _compare_ts(last_dt, cutoff_dt):
            violations.append(f"status_histories.last_seen_at:after_{cutoff_label}")
    for tr in hist.transitions:
        tr_dt = _parse_iso_timestamp(tr.transition_time)
        if tr_dt is not None:
            for cutoff_label, cutoff_dt in cutoffs:
                if not _compare_ts(tr_dt, cutoff_dt):
                    violations.append(
                        f"status_histories.transitions.transition_time:after_{cutoff_label}"
                    )


@dataclass(frozen=True)
class PropertyListingEvidence:
    """One listing/property resolved across every published document that mentions it.

    ``documents`` holds only the documents that contributed evidence, starting
    with ``observation_document``. ``listing_observation`` and every listing inside
    those documents already carry their effective status, so no part of the result
    still presents a withdrawn listing as active. ``withdrawn_listings`` names
    every listing at the property that any related document withdraws, also when
    that document is not among ``documents``.
    """

    observation_document: PropertyObservationDocument
    documents: tuple[PropertyObservationDocument, ...]
    listing_observation: PropertyListingObservation | None = None
    property_entity: PropertyEntity | None = None
    status_history: ListingStatusHistory | None = None
    withdrawn_listings: Mapping[str, ListingStatus] = field(default_factory=dict)


def _property_observation_mentions(raw: Mapping[str, Any], params: Mapping[str, Any]) -> bool:
    """Whether any section of a raw property-observation document names the identity.

    Listing, property and status history may be published in separate documents,
    so no single section may be used to rule a document out.
    """

    def names(section: str, keys: tuple[str, ...], target: Any) -> bool:
        items = raw.get(section)
        return isinstance(items, (list, tuple)) and any(
            isinstance(item, Mapping) and any(item.get(key) == target for key in keys)
            for item in items
        )

    listing_id = params.get("listing_id")
    if listing_id is not None and not (
        names("listing_observations", ("listing_obs_id", "source_listing_id"), listing_id)
        or names("status_histories", ("listing_obs_id",), listing_id)
    ):
        return False
    source_listing_id = params.get("source_listing_id")
    if source_listing_id is not None and not names(
        "listing_observations", ("source_listing_id",), source_listing_id
    ):
        return False
    property_id = params.get("property_id")
    return property_id is None or any(
        names(section, ("property_id",), property_id)
        for section in ("properties", "listing_observations", "status_histories")
    )


_CUTOFF_MESSAGE = "Related property observation evidence exceeds observation time cutoff"


def _property_observation_error(message: str, violations: Sequence[str]) -> DataPlatformValidationError:
    return DataPlatformValidationError(
        message,
        details={
            "contract_id": "emgi.property-observation.v1",
            "integrity_violations": list(violations),
        },
    )


def _validate_bool_field(
    obj: Any,
    field_name: str,
    *,
    prefix: str,
    violations: list[str],
) -> None:
    """Require an actual JSON boolean rather than a truthy string or integer."""
    val = getattr(obj, field_name, None)
    if not isinstance(val, bool):
        violations.append(f"{prefix}{field_name}:type")


def _validate_required_string(
    obj: Any,
    field_name: str,
    *,
    max_len: int | None,
    prefix: str,
    violations: list[str],
) -> None:
    """Require a non-empty string within pinned maxLength bounds."""
    val = getattr(obj, field_name, None)
    if not isinstance(val, str):
        violations.append(f"{prefix}{field_name}:type")
    elif len(val.strip()) < 1:
        violations.append(f"{prefix}{field_name}:minLength")
    elif max_len is not None and len(val) > max_len:
        violations.append(f"{prefix}{field_name}:maxLength")


def _validate_optional_string(
    obj: Any,
    field_name: str,
    *,
    max_len: int | None,
    prefix: str,
    violations: list[str],
) -> None:
    """Validate an optional string field is ``None`` or a string within pinned maxLength bounds."""
    val = getattr(obj, field_name, None)
    if val is None:
        return
    if not isinstance(val, str):
        violations.append(f"{prefix}{field_name}:type")
    elif max_len is not None and len(val) > max_len:
        violations.append(f"{prefix}{field_name}:maxLength")


def _validate_optional_bool(
    obj: Any,
    field_name: str,
    *,
    prefix: str,
    violations: list[str],
) -> None:
    """Validate an optional boolean field is ``None`` or an actual ``bool``."""
    val = getattr(obj, field_name, None)
    if val is not None and not isinstance(val, bool):
        violations.append(f"{prefix}{field_name}:type")


def _canonical_domain_group(norm_key: str) -> str:
    return _SITE_CONTEXT_DOMAIN_ATTR_MAP.get(norm_key, norm_key)


def _validate_numeric_bounds(
    obj: Any,
    bounds: Mapping[str, _NumericBound],
    *,
    prefix: str,
    violations: list[str],
    required_fields: Sequence[str] = (),
) -> None:
    """Validate pinned schema numeric types, nullability, and finite bounds."""
    for field_name, (kind, min_val, max_val) in bounds.items():
        raw_val = getattr(obj, field_name, None)
        if raw_val is None:
            if field_name in required_fields:
                violations.append(f"{prefix}.{field_name}:type")
            continue
        if isinstance(raw_val, bool):
            violations.append(f"{prefix}.{field_name}:type")
            continue

        if kind == "integer":
            if not isinstance(raw_val, int):
                violations.append(f"{prefix}.{field_name}:type")
                continue
            num: int | float = raw_val
        elif kind == "number":
            if not isinstance(raw_val, (int, float)):
                violations.append(f"{prefix}.{field_name}:type")
                continue
            num = raw_val
        elif kind == "decimal_number":
            if isinstance(raw_val, (int, float)):
                num = raw_val
            elif isinstance(raw_val, str) and _DECIMAL_STR_RE.match(raw_val) is not None:
                try:
                    num = float(raw_val)
                except (ValueError, OverflowError):
                    violations.append(f"{prefix}.{field_name}:type")
                    continue
            else:
                violations.append(f"{prefix}.{field_name}:type")
                continue
        else:
            violations.append(f"{prefix}.{field_name}:type")
            continue

        # JSON integers are finite without conversion; float(huge_int) can
        # overflow before a pinned minimum/maximum is checked.
        if isinstance(num, float) and not math.isfinite(num):
            violations.append(f"{prefix}.{field_name}:finite")
            continue
        if min_val is not None and num < min_val:
            violations.append(f"{prefix}.{field_name}:minimum")
        if max_val is not None and num > max_val:
            violations.append(f"{prefix}.{field_name}:maximum")


def _holds_a_value(value: Any) -> bool:
    if isinstance(value, Mapping):
        return any(_holds_a_value(nested) for nested in value.values())
    if isinstance(value, (list, tuple)):
        return bool(value)
    return value is not None


def _publishes_measures(domain_obj: Any) -> bool:
    """Whether a domain states anything about the market, rather than about its evidence.

    A field left at its contract default is what decoding yields for one that
    was never published, so only a required field can state a zero by itself.
    """
    return any(
        _holds_a_value(value := getattr(domain_obj, dc_field.name)) and value != dc_field.default
        for dc_field in fields(domain_obj)
        if dc_field.name not in _DOMAIN_SUPPORT_FIELDS
    )


def _parse_finite_decimal(value: Any) -> float | None:
    """Parse an int, float, or decimal string into a finite float, or return None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            num = float(value)
        except OverflowError:
            return None
    elif isinstance(value, str) and _DECIMAL_STR_RE.match(value.strip()) is not None:
        try:
            num = float(value.strip())
        except (ValueError, OverflowError):
            return None
    else:
        return None
    return num if math.isfinite(num) else None


def _parse_iso_timestamp(value: Any, *, allow_date_only: bool = False) -> datetime | None:
    """Parse an ISO-8601 timestamp string without raising or leaking untrusted values.

    Any timestamp carrying a time component must include an explicit timezone
    designator so offset-naive/aware comparisons cannot crash downstream checks.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    has_time = any(sep in text for sep in ("T", "t", " "))
    if not allow_date_only and not has_time:
        return None
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if has_time and parsed.tzinfo is None:
        return None
    return parsed


def _normalize_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def _compare_ts(earlier: datetime, later: datetime) -> bool:
    """Return True when ``earlier <= later``, normalizing naive datetimes to UTC."""
    return _normalize_utc(earlier) <= _normalize_utc(later)


def _elapsed_seconds(earlier: datetime, later: datetime) -> float:
    """Return ``(later - earlier).total_seconds()``, normalizing naive datetimes to UTC."""
    return (_normalize_utc(later) - _normalize_utc(earlier)).total_seconds()


def _oldest_stated_age(
    age_seconds: Any, knowledge_as_of: Any, evaluated: datetime | None
) -> float | None:
    """The greatest age, in seconds, that an age or a timestamp states; None when neither does."""
    ages: list[float] = []
    if isinstance(age_seconds, int) and not isinstance(age_seconds, bool):
        ages.append(age_seconds)
    known = _parse_iso_timestamp(knowledge_as_of) if knowledge_as_of is not None else None
    if known is not None and evaluated is not None:
        ages.append(_elapsed_seconds(known, evaluated))
    return max(ages, default=None)


def _validate_component_manifest_refs(
    refs: Sequence[Any],
    violations: list[str],
    *,
    seen_digests: dict[tuple[str, ...], str],
) -> None:
    """Verify component manifest reference identities, numeric bounds, and sha256 digests.

    ``sha256`` digests the component itself, so it must agree wherever the same
    component or the same stored object is referenced. Source and feature
    manifests are lineage: one manifest may feed many different components.
    """
    for ref in refs:
        component_id = getattr(ref, "component_id", None)
        valid_comp_id = isinstance(component_id, str) and (1 <= len(component_id.strip()) <= 200)
        if not valid_comp_id:
            violations.append("component_manifest_refs.component_id:invalid")
        contract_id = getattr(ref, "contract_id", None)
        valid_contract_id = isinstance(contract_id, str) and (1 <= len(contract_id.strip()) <= 200)
        if not valid_contract_id:
            violations.append("component_manifest_refs.contract_id:invalid")
        for opt_field in ("source_manifest_id", "feature_manifest_id", "storage_uri"):
            opt_val = getattr(ref, opt_field, None)
            if opt_val is not None and not isinstance(opt_val, str):
                violations.append(f"component_manifest_refs.{opt_field}:type")
        sha256 = getattr(ref, "sha256", None)
        valid_sha = isinstance(sha256, str) and _SHA256_HEX_RE.match(sha256) is not None
        if not valid_sha:
            violations.append("component_manifest_refs.sha256:pattern")
        _validate_numeric_bounds(
            ref, _COMPONENT_REF_BOUNDS, prefix="component_manifest_refs", violations=violations
        )
        if valid_sha and valid_comp_id and valid_contract_id:
            digest = sha256.strip().lower()
            keys: list[tuple[str, ...]] = [
                ("component", component_id.strip(), contract_id.strip()),
            ]
            storage_uri = getattr(ref, "storage_uri", None)
            if isinstance(storage_uri, str) and storage_uri.strip():
                keys.append(("storage_uri", storage_uri.strip()))
            conflict = any(
                key in seen_digests and seen_digests[key] != digest for key in keys
            )
            if conflict:
                if "component_manifest_refs.sha256:conflict" not in violations:
                    violations.append("component_manifest_refs.sha256:conflict")
            else:
                for key in keys:
                    seen_digests[key] = digest


def validate_component_digests(
    doc: SiteMarketContextDocument | MarketCellProfileDocument | CatchmentProfileDocument,
    violations: list[str],
    *,
    seen_digests: dict[tuple[str, ...], str],
) -> None:
    """Check the component references of a document and of every item it publishes.

    Pass one ``seen_digests`` for all documents used together: how they were
    split into files must not decide whether a digest conflict is seen.
    """
    items: Sequence[Any]
    if isinstance(doc, SiteMarketContextDocument):
        items = doc.contexts
    elif isinstance(doc, MarketCellProfileDocument):
        items = (*doc.cells, *doc.zones)
    else:
        items = doc.profiles
    for owner in (doc, *items):
        _validate_component_manifest_refs(
            owner.component_manifest_refs, violations, seen_digests=seen_digests
        )


def _hashable_coordinates(value: Any) -> Any:
    """Coordinates as nested tuples, so equal positions compare equal as a key."""
    if isinstance(value, (list, tuple)):
        return tuple(_hashable_coordinates(item) for item in value)
    return value if isinstance(value, (str, int, float)) else repr(value)


def _validate_h3_cells(
    indexes: Sequence[Any],
    *,
    key: str,
    violations: list[str],
    resolution: Any = None,
) -> None:
    """Check H3 indexes are real cells at the declared resolution.

    The resolution is encoded in the index itself, so agreement between two
    declared resolutions says nothing about the area the evidence covers.
    """
    found: set[str] = set()
    for index in indexes:
        if not isinstance(index, str) or _H3_INDEX_RE.match(index) is None:
            found.add(f"{key}:pattern")
        elif not h3.is_valid_cell(index):
            found.add(f"{key}:invalid_cell")
        elif (
            isinstance(resolution, int)
            and not isinstance(resolution, bool)
            and h3.get_resolution(index) != resolution
        ):
            found.add(f"{key}:resolution_mismatch")
    violations.extend(sorted(found))


def _validate_raw_string_list(
    mapping: Mapping[str, Any],
    field_name: str,
    *,
    prefix: str,
    violations: list[str],
    required: bool = False,
    min_items: int | None = None,
    min_item_length: int | None = None,
) -> None:
    """Ensure a JSON string-array field is a list/tuple of strings before ``from_dict`` runs ``list()``."""
    key = f"{prefix}.{field_name}" if prefix else field_name
    if field_name not in mapping:
        if required:
            violations.append(f"{key}:required")
        return
    raw_val = mapping[field_name]
    if not isinstance(raw_val, (list, tuple)):
        violations.append(f"{key}:type")
        return
    if min_items is not None and len(raw_val) < min_items:
        violations.append(f"{key}:minItems")
    if any(not isinstance(item, str) for item in raw_val):
        violations.append(f"{key}:item_type")
    elif min_item_length is not None and any(len(item) < min_item_length for item in raw_val):
        violations.append(f"{key}:item_minLength")


def _validate_raw_metadata(
    mapping: Mapping[str, Any],
    *,
    prefix: str,
    violations: list[str],
) -> None:
    """Ensure optional ``metadata`` is a JSON object before generated ``from_dict`` preserves non-objects."""
    if "metadata" not in mapping:
        return
    if not isinstance(mapping["metadata"], Mapping):
        key = f"{prefix}.metadata" if prefix else "metadata"
        violations.append(f"{key}:type")


def _validate_raw_readiness_reasons(
    raw_reasons: Any,
    *,
    prefix: str,
    violations: list[str],
) -> None:
    """Ensure raw ``readiness_reasons`` / ``reasons`` items are objects with string fields."""
    if not isinstance(raw_reasons, (list, tuple)):
        violations.append(f"{prefix}:type")
        return
    for reason in raw_reasons:
        if not isinstance(reason, Mapping):
            violations.append(f"{prefix}:item_type")
            continue
        for str_field in ("severity", "code", "detail"):
            if str_field in reason and not isinstance(reason[str_field], str):
                violations.append(f"{prefix}.{str_field}:type")
        for opt_field in ("domain", "cell_id"):
            if opt_field in reason and reason[opt_field] is not None and not isinstance(
                reason[opt_field], str
            ):
                violations.append(f"{prefix}.{opt_field}:type")


def _validate_raw_coverage_map(
    raw_cov: Mapping[str, Any],
    *,
    prefix: str,
    violations: list[str],
) -> None:
    """Ensure coverage maps/flags have JSON object/boolean types before decoding."""
    if "domain_coverage" not in raw_cov:
        violations.append(f"{prefix}.domain_coverage:required")
    elif not isinstance(raw_cov["domain_coverage"], Mapping):
        violations.append(f"{prefix}.domain_coverage:type")
    if "domain_freshness" in raw_cov and not isinstance(raw_cov["domain_freshness"], Mapping):
        violations.append(f"{prefix}.domain_freshness:type")
    if "has_gaps" in raw_cov and not isinstance(raw_cov["has_gaps"], bool):
        violations.append(f"{prefix}.has_gaps:type")
    if "readiness_reasons" in raw_cov:
        _validate_raw_readiness_reasons(
            raw_cov["readiness_reasons"],
            prefix=f"{prefix}.readiness_reasons",
            violations=violations,
        )


def _validate_raw_source_support(
    raw_support: Any,
    *,
    prefix: str,
    violations: list[str],
) -> None:
    """Verify raw ``source_support`` required counts and string-array types prior to dataclass decoding."""
    if raw_support is None:
        return
    if not isinstance(raw_support, Mapping):
        violations.append(f"{prefix}:type")
        return
    for count_field in ("observation_count", "sample_count"):
        if count_field not in raw_support:
            violations.append(f"{prefix}.{count_field}:required")
        else:
            raw_count = raw_support[count_field]
            if (
                raw_count is None
                or isinstance(raw_count, bool)
                or not isinstance(raw_count, int)
            ):
                violations.append(f"{prefix}.{count_field}:type")
    for list_field in ("source_dataset_ids", "source_manifest_ids", "weight_methods"):
        _validate_raw_string_list(raw_support, list_field, prefix=prefix, violations=violations)


def _validate_source_support(
    support: Any,
    *,
    cutoffs: Sequence[tuple[str, datetime]],
    prefix: str,
    violations: list[str],
) -> None:
    """Verify observation timestamp syntax, numeric bounds, window order, and causality."""
    if support is None:
        return
    _validate_numeric_bounds(
        support,
        _SOURCE_SUPPORT_BOUNDS,
        prefix=prefix,
        violations=violations,
        required_fields=("observation_count", "sample_count"),
    )
    first_raw = getattr(support, "first_observed_at", None)
    last_raw = getattr(support, "last_observed_at", None)
    first_dt = _parse_iso_timestamp(first_raw) if first_raw is not None else None
    last_dt = _parse_iso_timestamp(last_raw) if last_raw is not None else None
    if first_raw is not None and first_dt is None:
        violations.append(f"{prefix}.first_observed_at:format")
    if last_raw is not None and last_dt is None:
        violations.append(f"{prefix}.last_observed_at:format")
    if first_dt is not None and last_dt is not None and not _compare_ts(first_dt, last_dt):
        violations.append(f"{prefix}.observed_window:inverted")
    for label, cutoff_dt in cutoffs:
        if first_dt is not None and not _compare_ts(first_dt, cutoff_dt):
            violations.append(f"{prefix}.first_observed_at:after_{label}")
        if last_dt is not None and not _compare_ts(last_dt, cutoff_dt):
            violations.append(f"{prefix}.last_observed_at:after_{label}")


def _validate_data_gap_item(
    gap: DataGap,
    *,
    prefix: str,
    violations: list[str],
    doc_generated_dt: datetime | None = None,
    surface_knowledge_dt: datetime | None = None,
    expected_surface_id: str | None = None,
    generated_cutoff_suffix: str = "generated_at",
) -> None:
    """Validate one DataGap/blocker entry's booleans, identities, counts, and timestamps."""
    _validate_bool_field(gap, "blocking", prefix=prefix, violations=violations)
    _validate_required_string(
        gap, "scope_principal_id", max_len=None, prefix=prefix, violations=violations
    )
    _validate_required_string(gap, "gap_id", max_len=200, prefix=prefix, violations=violations)
    _validate_required_string(
        gap, "dataset_id", max_len=None, prefix=prefix, violations=violations
    )
    _validate_required_string(gap, "domain", max_len=100, prefix=prefix, violations=violations)
    _validate_required_string(gap, "detail", max_len=1000, prefix=prefix, violations=violations)
    if gap.surface_id is not None:
        if not isinstance(gap.surface_id, str):
            violations.append(f"{prefix}surface_id:type")
        elif expected_surface_id is not None and gap.surface_id.strip() != expected_surface_id:
            violations.append(f"{prefix}surface_id:mismatch")
    _validate_numeric_bounds(
        gap,
        {
            "observed_count": ("integer", 0.0, None),
            "expected_count": ("integer", 0.0, None),
            "age_seconds": ("integer", 0.0, None),
        },
        prefix=prefix.rstrip(".") or "gap",
        violations=violations,
        required_fields=("observed_count",),
    )
    det_dt = _parse_iso_timestamp(gap.detected_at)
    if det_dt is None:
        violations.append(f"{prefix}detected_at:format")
    elif doc_generated_dt is not None and not _compare_ts(det_dt, doc_generated_dt):
        violations.append(f"{prefix}detected_at:after_{generated_cutoff_suffix}")
    if gap.knowledge_as_of is not None:
        gap_k_dt = _parse_iso_timestamp(gap.knowledge_as_of)
        if gap_k_dt is None:
            violations.append(f"{prefix}knowledge_as_of:format")
        else:
            if surface_knowledge_dt is not None and not _compare_ts(
                gap_k_dt, surface_knowledge_dt
            ):
                violations.append(f"{prefix}knowledge_as_of:after_surface_knowledge_as_of")
            if doc_generated_dt is not None and not _compare_ts(gap_k_dt, doc_generated_dt):
                violations.append(
                    f"{prefix}knowledge_as_of:after_{generated_cutoff_suffix}"
                )
            if det_dt is not None and not _compare_ts(gap_k_dt, det_dt):
                violations.append(f"{prefix}knowledge_as_of:after_detected_at")
    if gap.time_window is not None:
        g_start = _parse_iso_timestamp(gap.time_window.window_start)
        g_end = _parse_iso_timestamp(gap.time_window.window_end)
        if g_start is None:
            violations.append(f"{prefix}time_window.window_start:format")
        if g_end is None:
            violations.append(f"{prefix}time_window.window_end:format")
        if g_start is not None and g_end is not None and not _compare_ts(g_start, g_end):
            violations.append(f"{prefix}time_window:inverted")


def index_data_gaps(gaps: Sequence[DataGap]) -> tuple[dict[str, DataGap], list[str]]:
    """Gaps by ID, and the IDs under which two different gaps were published.

    ``gap_id`` is the contract's unique key: repeating one gap adds nothing, but
    no order may choose between two versions of it.
    """
    by_id: dict[str, DataGap] = {}
    ambiguous: list[str] = []
    for gap in gaps:
        if by_id.setdefault(gap.gap_id, gap) != gap and gap.gap_id not in ambiguous:
            ambiguous.append(gap.gap_id)
    return by_id, ambiguous


# Root collections whose items are named by field alone in violations.
_PRODUCT_ITEM_COLLECTIONS: dict[str, frozenset[str]] = {
    "emgi.site-market-context.v1": frozenset({"contexts"}),
    "emgi.market-cell-profile.v1": frozenset({"cells", "zones"}),
    "emgi.catchment-profile.v1": frozenset({"profiles"}),
}
# The transport's scope envelope, which some pinned documents do not declare. The
# tenant isolation checks own it and have settled it before fields are compared.
_TENANT_ENVELOPE_KEYS = frozenset({"tenant_id", "tenantId"})


def _undeclared_field_violations(
    schema: Mapping[str, Any],
    defs: Mapping[str, Any],
    value: Any,
    prefix: str = "",
    *,
    unnamed: frozenset[str] = frozenset(),
) -> list[str]:
    """Find every field, at any depth, that the pin forbids by ``additionalProperties: false``.

    The generated decoder drops such fields silently, so a producer's statement
    that evidence is withheld would be lost if it were not refused before that.
    """
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        schema = defs[ref.removeprefix("#/$defs/")]
    found: list[str] = []
    for keyword in ("oneOf", "anyOf"):
        for option in schema.get(keyword) or ():
            found += _undeclared_field_violations(option, defs, value, prefix, unnamed=unnamed)
    items = schema.get("items")
    if isinstance(value, (list, tuple)) and isinstance(items, Mapping):
        for item in value:
            found += _undeclared_field_violations(items, defs, item, prefix)
    properties = schema.get("properties")
    if isinstance(value, Mapping) and isinstance(properties, Mapping):
        for key, item in value.items():
            declared = properties.get(key)
            if isinstance(declared, Mapping):
                found += _undeclared_field_violations(
                    declared, defs, item, prefix if key in unnamed else f"{prefix}{key}."
                )
            elif schema.get("additionalProperties") is False:
                found.append(f"{prefix}{key}:additional_property")
    return list(dict.fromkeys(found))


def _validate_raw_product_structure(
    contract_id: str,
    raw: Mapping[str, Any],
    *,
    contract_defs: Mapping[str, Any],
) -> None:
    """Validate raw nested ``source_support``, ``metadata``, coverage maps, and string-array types prior to ``from_dict``."""
    collection_spec: dict[str, tuple[str, tuple[str, ...]]] = {
        "emgi.site-market-context.v1": (
            "contexts",
            ("demand", "poi", "competitor", "rent", "listing", "mobility", "traffic", "event"),
        ),
        "emgi.market-cell-profile.v1": (
            "cells",
            ("demographics", "competitors", "rent", "mobility"),
        ),
        "emgi.catchment-profile.v1": (
            "profiles",
            ("demographics", "competitors", "rent", "mobility", "traffic"),
        ),
    }
    coverage_def_names: dict[str, str] = {
        "emgi.site-market-context.v1": "SiteCoverage",
        "emgi.market-cell-profile.v1": "MarketCellCoverage",
        "emgi.catchment-profile.v1": "CatchmentCoverage",
    }
    if contract_id not in collection_spec and contract_id != "emgi.property-observation.v1":
        return

    cov_schema_def: Mapping[str, Any] | None = None
    cov_def_name = coverage_def_names.get(contract_id)
    if cov_def_name:
        candidate_def = contract_defs.get(cov_def_name)
        if isinstance(candidate_def, Mapping):
            cov_schema_def = candidate_def
    cov_allows_blocked = (
        isinstance(cov_schema_def, Mapping)
        and isinstance(cov_schema_def.get("properties"), Mapping)
        and "blocked_domains" in cov_schema_def["properties"]
    )

    violations: list[str] = []
    _validate_raw_metadata(raw, prefix="", violations=violations)

    if contract_id == "emgi.property-observation.v1":
        for list_field in ("properties", "listing_observations", "rent_benchmarks"):
            raw_entries = raw.get(list_field)
            if isinstance(raw_entries, (list, tuple)):
                for entry in raw_entries:
                    if isinstance(entry, Mapping):
                        _validate_raw_metadata(entry, prefix=list_field, violations=violations)
        raw_histories = raw.get("status_histories")
        if isinstance(raw_histories, (list, tuple)):
            for hist in raw_histories:
                if not isinstance(hist, Mapping):
                    continue
                raw_transitions = hist.get("transitions")
                if isinstance(raw_transitions, (list, tuple)):
                    for tr in raw_transitions:
                        if isinstance(tr, Mapping):
                            _validate_raw_metadata(
                                tr, prefix="status_histories.transitions", violations=violations
                            )
                if "price_history" in hist:
                    raw_price_hist = hist["price_history"]
                    if not isinstance(raw_price_hist, (list, tuple)):
                        violations.append("status_histories.price_history:type")
                    elif any(not isinstance(entry, Mapping) for entry in raw_price_hist):
                        violations.append("status_histories.price_history:item_type")
        if violations:
            raise DataPlatformValidationError(
                f"{contract_id} failed contract integrity validation",
                details={
                    "contract_id": contract_id,
                    "integrity_violations": violations,
                },
            )
        return

    if "source_support" in raw:
        _validate_raw_source_support(
            raw.get("source_support"), prefix="source_support", violations=violations
        )

    items_key, domain_attrs = collection_spec[contract_id]
    raw_items = raw.get(items_key)
    item_meta_prefix = "cell" if contract_id == "emgi.market-cell-profile.v1" else "item"
    if isinstance(raw_items, (list, tuple)):
        for item in raw_items:
            if not isinstance(item, Mapping):
                continue
            _validate_raw_metadata(item, prefix=item_meta_prefix, violations=violations)
            if contract_id == "emgi.site-market-context.v1":
                raw_identity = item.get("identity")
                if isinstance(raw_identity, Mapping):
                    _validate_raw_metadata(raw_identity, prefix="identity", violations=violations)
            if "source_support" in item:
                _validate_raw_source_support(
                    item.get("source_support"), prefix="item.source_support", violations=violations
                )
            if "coverage" in item:
                raw_cov = item.get("coverage")
                if not isinstance(raw_cov, Mapping):
                    violations.append("coverage:type")
                else:
                    _validate_raw_coverage_map(raw_cov, prefix="coverage", violations=violations)
                    if cov_schema_def is None or cov_allows_blocked:
                        _validate_raw_string_list(
                            raw_cov, "blocked_domains", prefix="coverage", violations=violations
                        )
                    if "source_support" in raw_cov:
                        _validate_raw_source_support(
                            raw_cov.get("source_support"),
                            prefix="coverage.source_support",
                            violations=violations,
                        )
            for attr in domain_attrs:
                domain_raw = item.get(attr)
                if not isinstance(domain_raw, Mapping):
                    continue
                if contract_id == "emgi.market-cell-profile.v1":
                    if attr == "rent" and "sample_count" not in domain_raw:
                        violations.append("rent.sample_count:required")
                    if attr == "competitors":
                        for req_field in ("active_competitors", "total_competitors"):
                            if req_field not in domain_raw:
                                violations.append(f"competitors.{req_field}:required")
                if "source_support" in domain_raw:
                    _validate_raw_source_support(
                        domain_raw.get("source_support"),
                        prefix=f"{attr}.source_support",
                        violations=violations,
                    )
                if attr in ("competitor", "competitors"):
                    _validate_raw_string_list(
                        domain_raw, "brands_present", prefix=attr, violations=violations
                    )
                if attr == "demand":
                    _validate_raw_string_list(
                        domain_raw, "weight_methods", prefix=attr, violations=violations
                    )
                if attr == "event":
                    raw_events = domain_raw.get("events")
                    if isinstance(raw_events, (list, tuple)):
                        for ev in raw_events:
                            if isinstance(ev, Mapping):
                                _validate_raw_string_list(
                                    ev, "affected_h3", prefix="event.events", violations=violations
                                )
            for spatial_attr in ("catchment", "boundary"):
                spatial_raw = item.get(spatial_attr)
                if isinstance(spatial_raw, Mapping):
                    _validate_raw_string_list(
                        spatial_raw, "h3_cells", prefix=spatial_attr, violations=violations
                    )
                    _validate_raw_string_list(
                        spatial_raw, "quality_flags", prefix=spatial_attr, violations=violations
                    )

    if contract_id == "emgi.market-cell-profile.v1":
        raw_zones = raw.get("zones")
        if isinstance(raw_zones, (list, tuple)):
            for zone in raw_zones:
                if not isinstance(zone, Mapping):
                    continue
                _validate_raw_metadata(zone, prefix="zone", violations=violations)
                _validate_raw_string_list(
                    zone, "h3_cells", prefix="zone", violations=violations
                )
                if "source_support" in zone:
                    _validate_raw_source_support(
                        zone.get("source_support"),
                        prefix="zone.source_support",
                        violations=violations,
                    )
                if "zone_coverage" in zone:
                    raw_zcov = zone.get("zone_coverage")
                    if not isinstance(raw_zcov, Mapping):
                        violations.append("zone_coverage:type")
                    else:
                        _validate_raw_coverage_map(
                            raw_zcov, prefix="zone_coverage", violations=violations
                        )
                        if cov_schema_def is None or cov_allows_blocked:
                            _validate_raw_string_list(
                                raw_zcov, "blocked_domains", prefix="zone_coverage", violations=violations
                            )
                        if "source_support" in raw_zcov:
                            _validate_raw_source_support(
                                raw_zcov.get("source_support"),
                                prefix="zone_coverage.source_support",
                                violations=violations,
                            )
                for attr in (
                    "aggregated_demographics",
                    "aggregated_competitors",
                    "aggregated_rent",
                    "aggregated_mobility",
                ):
                    domain_raw = zone.get(attr)
                    if not isinstance(domain_raw, Mapping):
                        continue
                    if attr == "aggregated_rent" and "sample_count" not in domain_raw:
                        violations.append("aggregated_rent.sample_count:required")
                    if attr == "aggregated_competitors":
                        for req_field in ("active_competitors", "total_competitors"):
                            if req_field not in domain_raw:
                                violations.append(f"aggregated_competitors.{req_field}:required")
                    if "source_support" in domain_raw:
                        _validate_raw_source_support(
                            domain_raw.get("source_support"),
                            prefix=f"{attr}.source_support",
                            violations=violations,
                        )
                    if attr == "aggregated_competitors":
                        _validate_raw_string_list(
                            domain_raw, "brands_present", prefix=attr, violations=violations
                        )

    if violations:
        raise DataPlatformValidationError(
            f"{contract_id} failed contract integrity validation",
            details={
                "contract_id": contract_id,
                "integrity_violations": violations,
            },
        )


def _validate_product_coverage(
    coverage: Any,
    violations: list[str],
    *,
    item: Any = None,
) -> None:
    """Validate coverage/freshness consistency and ensure unusable domains are not marked available."""
    if coverage is None:
        return
    readiness = getattr(coverage, "overall_readiness", None)
    readiness_val = getattr(readiness, "value", readiness)
    if not isinstance(readiness_val, str):
        violations.append("coverage.overall_readiness:type")

    blocked_domains = getattr(coverage, "blocked_domains", None) or ()
    readiness_reasons = getattr(coverage, "readiness_reasons", None) or ()
    raw_domain_coverage = getattr(coverage, "domain_coverage", None)
    raw_domain_freshness = getattr(coverage, "domain_freshness", None)

    if not isinstance(raw_domain_coverage, Mapping):
        violations.append("coverage.domain_coverage:type")
        domain_coverage: Mapping[Any, Any] = {}
    else:
        domain_coverage = raw_domain_coverage
    if not isinstance(raw_domain_freshness, Mapping):
        violations.append("coverage.domain_freshness:type")
        domain_freshness: Mapping[Any, Any] = {}
    else:
        domain_freshness = raw_domain_freshness

    norm_cov_states: dict[str, set[str]] = {}
    cov_conflict = False
    for raw_key, raw_state in domain_coverage.items():
        if not isinstance(raw_key, str):
            violations.append("coverage.domain_coverage:key_type")
            continue
        state_raw = getattr(raw_state, "value", raw_state)
        if not isinstance(state_raw, str):
            violations.append("coverage.domain_coverage:value_type")
            continue
        state = state_raw.strip()
        if state not in _VALID_COVERAGE_STATES:
            violations.append("coverage.domain_coverage:enum")
        group = _canonical_domain_group(_normalize_domain_key(raw_key))
        existing = norm_cov_states.setdefault(group, set())
        if existing and state not in existing:
            cov_conflict = True
        existing.add(state)

    norm_fresh_states: dict[str, set[str]] = {}
    fresh_conflict = False
    for raw_key, raw_state in domain_freshness.items():
        if not isinstance(raw_key, str):
            violations.append("coverage.domain_freshness:key_type")
            continue
        state_raw = getattr(raw_state, "value", raw_state)
        if not isinstance(state_raw, str):
            violations.append("coverage.domain_freshness:value_type")
            continue
        state = state_raw.strip()
        if state not in _VALID_FRESHNESS_STATES:
            violations.append("coverage.domain_freshness:enum")
        group = _canonical_domain_group(_normalize_domain_key(raw_key))
        existing = norm_fresh_states.setdefault(group, set())
        if existing and state not in existing:
            fresh_conflict = True
        existing.add(state)

    if cov_conflict:
        violations.append("coverage.domain_coverage:conflicting_keys")
    if fresh_conflict:
        violations.append("coverage.domain_freshness:conflicting_keys")

    for group, cov_states in norm_cov_states.items():
        if "complete" in cov_states and "stale" in norm_fresh_states.get(group, ()):
            violations.append("coverage.domain_freshness:contradicts_complete_coverage")
            break

    has_blocking_reason = False
    for reason in readiness_reasons:
        sev_raw = getattr(getattr(reason, "severity", None), "value", getattr(reason, "severity", None))
        if not isinstance(sev_raw, str):
            violations.append("coverage.readiness_reasons.severity:type")
        elif sev_raw == "blocking":
            has_blocking_reason = True
        reason_dom = getattr(reason, "domain", None)
        if reason_dom is not None and not isinstance(reason_dom, str):
            violations.append("coverage.readiness_reasons.domain:type")
        reason_cell = getattr(reason, "cell_id", None)
        if reason_cell is not None and not isinstance(reason_cell, str):
            violations.append("coverage.readiness_reasons.cell_id:type")

    stale_strict_or_covered = {
        group
        for group, fresh_states in norm_fresh_states.items()
        if "stale" in fresh_states
        and (group in _STALE_STRICT_DOMAINS or group in norm_cov_states)
    }

    if readiness_val == "ready":
        if blocked_domains:
            violations.append("coverage.overall_readiness:blocked_domains_present")
        if has_blocking_reason:
            violations.append("coverage.overall_readiness:blocking_reason_present")
        if any(
            state in _UNUSABLE_DOMAIN_COVERAGE_STATES
            for states in norm_cov_states.values()
            for state in states
        ):
            violations.append("coverage.overall_readiness:unusable_domain_coverage")
        if stale_strict_or_covered:
            violations.append("coverage.overall_readiness:stale_domain_freshness")

    unusable_domains: set[str] = set()
    whole_item_blocked = False
    for dom in blocked_domains:
        if not isinstance(dom, str):
            violations.append("coverage.blocked_domains:item_type")
            continue
        norm_dom = _canonical_domain_group(_normalize_domain_key(dom))
        if norm_dom:
            unusable_domains.add(norm_dom)
    for reason in readiness_reasons:
        severity = getattr(reason, "severity", None)
        sev_val = getattr(severity, "value", severity)
        if sev_val == "blocking":
            reason_dom = getattr(reason, "domain", None)
            if isinstance(reason_dom, str) and reason_dom.strip():
                unusable_domains.add(_canonical_domain_group(_normalize_domain_key(reason_dom)))
            else:
                whole_item_blocked = True
    for group, cov_states in norm_cov_states.items():
        if cov_states & _UNUSABLE_DOMAIN_COVERAGE_STATES:
            unusable_domains.add(group)
    unusable_domains.update(stale_strict_or_covered)
    if readiness_val == "blocked" and not unusable_domains:
        whole_item_blocked = True

    if item is not None and (whole_item_blocked or unusable_domains):
        attr_map = _PRODUCT_ITEM_DOMAIN_ATTR_MAPS.get(type(item), {})
        if whole_item_blocked:
            attrs_to_check = list(dict.fromkeys(attr_map.values()))
        else:
            attrs_to_check = list(
                dict.fromkeys(attr_map[dom_key] for dom_key in unusable_domains if dom_key in attr_map)
            )
        for attr in attrs_to_check:
            domain_obj = getattr(item, attr, None)
            if domain_obj is None:
                continue
            dom_status = getattr(domain_obj, "status", None)
            if getattr(dom_status, "value", dom_status) == "available":
                violations.append(f"{attr}.status:available_when_unusable")
            elif _publishes_measures(domain_obj):
                violations.append(f"{attr}:populated_when_unusable")


def _require_tc_timestamp(
    tc: Any,
    field_name: str,
    reason_suffix: str,
    violations: list[str],
) -> None:
    """Enforce conditionally required timezone-aware timestamps on TimeContract."""
    raw_val = getattr(tc, field_name, None)
    if raw_val is None:
        violations.append(f"time_contract.{field_name}:required_for_{reason_suffix}")
        return
    dt = _parse_iso_timestamp(raw_val, allow_date_only=False)
    if dt is None or dt.tzinfo is None:
        fmt_violation = f"time_contract.{field_name}:format"
        if fmt_violation not in violations:
            violations.append(fmt_violation)


def _validate_time_contract(tc: Any, violations: list[str]) -> None:
    """Validate TimeContract timestamp syntax, conditional requirements, and causality."""
    if tc is None:
        return
    parsed: dict[str, datetime] = {}
    for field_name in _TIME_CONTRACT_TIMESTAMP_FIELDS:
        raw_val = getattr(tc, field_name, None)
        if raw_val is None:
            continue
        dt = _parse_iso_timestamp(raw_val, allow_date_only=True)
        if dt is None:
            violations.append(f"time_contract.{field_name}:format")
        else:
            parsed[field_name] = dt
    env_val = getattr(
        getattr(tc, "materialization_environment", None),
        "value",
        getattr(tc, "materialization_environment", None),
    )
    kind_val = getattr(
        getattr(tc, "materialization_kind", None),
        "value",
        getattr(tc, "materialization_kind", None),
    )
    if env_val == "production":
        for field_name in ("knowledge_as_of", "build_at"):
            _require_tc_timestamp(tc, field_name, "production", violations)
    if kind_val == "feature":
        for field_name in ("available_at", "knowledge_as_of", "prediction_origin_time"):
            _require_tc_timestamp(tc, field_name, "feature", violations)
    if kind_val == "label":
        for field_name in ("prediction_origin_time", "label_maturity_time"):
            _require_tc_timestamp(tc, field_name, "label", violations)
    if (
        "effective_from" in parsed
        and "effective_to" in parsed
        and not _compare_ts(parsed["effective_from"], parsed["effective_to"])
    ):
        violations.append("time_contract.effective_window:inverted")
    if (
        "observed_at" in parsed
        and "knowledge_as_of" in parsed
        and not _compare_ts(parsed["observed_at"], parsed["knowledge_as_of"])
    ):
        violations.append("time_contract.observed_at:after_knowledge_as_of")
    if (
        "available_at" in parsed
        and "knowledge_as_of" in parsed
        and not _compare_ts(parsed["available_at"], parsed["knowledge_as_of"])
    ):
        violations.append("time_contract.available_at:after_knowledge_as_of")


def _schema_version_envelope_violations(
    contract_id: str,
    root: Mapping[str, Any],
    raw: Mapping[str, Any],
    *,
    fields: Sequence[str] = PRODUCT_VERSION_ENVELOPE_FIELDS,
) -> list[str]:
    """Check raw scalar ``fields`` (the version envelope by default) against one pinned model."""
    properties = root.get("properties")
    if not isinstance(properties, Mapping):
        raise DataPlatformIntegrityError(
            f"Pinned contract {contract_id} declares no root model properties"
        )
    required = set(root.get("required") or ())

    violations: list[str] = []
    for name in fields:
        declared = properties.get(name)
        if not isinstance(declared, Mapping):
            continue
        if name not in raw:
            if name in required:
                violations.append(f"{name}:required")
            continue
        violations.extend(
            f"{name}:{keyword}"
            for keyword in _envelope_field_violations(declared, raw[name])
        )
    return violations


def _coverage_field_violations(
    contract_id: str, defs: Mapping[str, Any], raw: Mapping[str, Any]
) -> list[str]:
    """Check a raw coverage surface's identity, scope, reasons and counts against the pin."""
    violations: list[str] = []

    def check(model: str, value: Any, prefix: str, fields: Sequence[str]) -> None:
        # Non-objects are reported by the structural checks of their own section.
        if isinstance(value, Mapping):
            for violation in _schema_version_envelope_violations(
                contract_id, defs[model], value, fields=fields
            ):
                if f"{prefix}{violation}" not in violations:
                    violations.append(f"{prefix}{violation}")

    def each(value: Any) -> Sequence[Any]:
        return value if isinstance(value, (list, tuple)) else ()

    check("CoverageSurface", raw, "", _COVERAGE_SURFACE_FIELDS)
    if raw.get("readiness_reasons") == []:
        violations.append("readiness_reasons:minItems")
    for reason in each(raw.get("readiness_reasons")):
        check("ReadinessReason", reason, "readiness_reasons.", _COVERAGE_REASON_FIELDS)
    for cell in each(raw.get("cells")):
        check("CoverageCell", cell, "cells.", ("cell_id",))
        if isinstance(cell, Mapping):
            for reason in each(cell.get("reasons")):
                check("ReadinessReason", reason, "cells.reasons.", _COVERAGE_REASON_FIELDS)
    for section, model in (
        ("state_breakdown", "CoverageStateBreakdown"),
        ("search_completeness", "SearchCompletenessSummary"),
    ):
        if not isinstance(raw.get(section), Mapping):
            violations.append(f"{section}:{'type' if section in raw else 'required'}")
        check(
            model,
            raw.get(section),
            f"{section}.",
            (*_COVERAGE_STATE_COUNT_FIELDS, "refinement_required"),
        )
    return violations


def _json_equal(value: Any, expected: Any) -> bool:
    """JSON equality: ``true`` is not ``1``."""
    return value == expected and isinstance(value, bool) == isinstance(expected, bool)


def _envelope_field_violations(declared: Mapping[str, Any], value: Any) -> list[str]:
    """Return the schema keywords of one declared envelope field that ``value`` fails."""
    failed: list[str] = []
    for keyword, constraint in declared.items():
        if keyword in _ENVELOPE_ANNOTATION_KEYWORDS:
            continue
        if keyword == "type":
            types = [constraint] if isinstance(constraint, str) else list(constraint)
            ok = any(_JSON_TYPE_CHECKS.get(name, lambda _v: False)(value) for name in types)
        elif keyword == "enum":
            ok = any(_json_equal(value, option) for option in constraint)
        elif keyword == "const":
            ok = _json_equal(value, constraint)
        elif keyword == "minLength":
            ok = not isinstance(value, str) or len(value) >= constraint
        elif keyword == "maxLength":
            ok = not isinstance(value, str) or len(value) <= constraint
        elif keyword == "pattern":
            ok = not isinstance(value, str) or re.search(constraint, value) is not None
        elif keyword == "minimum":
            ok = not _JSON_TYPE_CHECKS["number"](value) or value >= constraint
        else:
            ok = False
        if not ok:
            failed.append(keyword)
    return failed


@dataclass
class InMemoryDataPlatformTransport:
    """In-memory transport implementation for testing and local replay."""

    _documents: dict[str, dict[str, Mapping[str, Any]]] = field(default_factory=dict)
    _records: dict[str, list[Mapping[str, Any]]] = field(default_factory=dict)

    def store_document(
        self,
        contract_id: str,
        document_id: str,
        data: Mapping[str, Any],
    ) -> None:
        """Store a document by contract ID and document ID."""
        if contract_id not in self._documents:
            self._documents[contract_id] = {}
        self._documents[contract_id][document_id] = data

    def store_record(self, contract_id: str, data: Mapping[str, Any]) -> None:
        """Store a single record under a contract ID."""
        if contract_id not in self._records:
            self._records[contract_id] = []
        self._records[contract_id].append(data)

    @staticmethod
    def _dedupe_mappings(items: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        distinct: list[Mapping[str, Any]] = []
        for item in items:
            if not any(existing == item for existing in distinct):
                distinct.append(item)
        return distinct

    @staticmethod
    def _ambiguous_document_violations(
        contract_id: str, params: Mapping[str, Any]
    ) -> list[str]:
        violations: list[str] = []
        if contract_id == "emgi.market-cell-profile.v1" and params.get("cell_id") is not None:
            violations.append("cells:ambiguous_target")
        elif contract_id == "emgi.site-market-context.v1" and params.get("site_id") is not None:
            violations.append("contexts:ambiguous_target")
        elif contract_id == "emgi.catchment-profile.v1" and params.get("catchment_id") is not None:
            violations.append("profiles:ambiguous_target")
        elif contract_id == "emgi.data-acquisition-plan.v1":
            violations.append("plans:ambiguous_target")
        elif contract_id == "emgi.property-observation.v1":
            if params.get("listing_id") is not None or params.get("source_listing_id") is not None:
                violations.append("listing_observations:ambiguous_target")
            if params.get("property_id") is not None:
                violations.append("properties:ambiguous_target")
        violations.append("document:ambiguous_target")
        return violations

    def _matching_documents(
        self,
        contract_id: str,
        *,
        document_id: str | None,
        query_params: Mapping[str, Any],
        include_records: bool,
    ) -> list[Mapping[str, Any]]:
        """Every distinct published payload matching the query, wherever it is stored."""
        candidates = list(self._documents.get(contract_id, {}).items())
        if include_records:
            candidates.extend((None, rec) for rec in self._records.get(contract_id, []))
        return self._dedupe_mappings(
            [
                doc
                for doc_key, doc in candidates
                if (
                    not document_id
                    or document_id
                    in (
                        doc_key,
                        doc.get("document_id"),
                        doc.get("profile_id"),
                        doc.get("plan_id"),
                        doc.get("surface_id"),
                    )
                )
                and self._document_matches_params(contract_id, doc, query_params)
            ]
        )

    def fetch_document(
        self,
        contract_id: str,
        *,
        document_id: str | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any] | None:
        query_params = dict(params) if params else {}

        # Stored documents and stored records are searched together: which
        # bucket or order a payload was published in must never decide the
        # answer or mask a conflict. Two exceptions leave records to
        # query_records so repositories validate the whole batch: DataGap
        # records have their own pinned schema, and a plan listing without a
        # plan_id asks for every plan.
        include_records = contract_id != "emgi.data-gap.v1" and not (
            contract_id == "emgi.data-acquisition-plan.v1"
            and document_id is None
            and "plan_id" not in query_params
        )
        distinct = self._matching_documents(
            contract_id,
            document_id=document_id,
            query_params=query_params,
            include_records=include_records,
        )
        if contract_id == "emgi.coverage-surface.v1" and len(distinct) == 1:
            # Cell predicates choose which cells to report; they must not
            # silently choose between conflicting versions of one surface.
            surface_id = distinct[0].get("surface_id")
            if surface_id:
                distinct = self._matching_documents(
                    contract_id,
                    document_id=surface_id,
                    query_params={
                        key: value
                        for key, value in query_params.items()
                        if key not in COVERAGE_CELL_PARAMS
                    },
                    include_records=include_records,
                )
        if len(distinct) > 1:
            raise DataPlatformValidationError(
                f"{contract_id} query matched multiple distinct documents",
                details={
                    "contract_id": contract_id,
                    "document_id": document_id,
                    "integrity_violations": self._ambiguous_document_violations(
                        contract_id, query_params
                    ),
                },
            )
        return distinct[0] if distinct else None

    def query_records(
        self,
        contract_id: str,
        *,
        filter_params: Mapping[str, Any] | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        records = self._records.get(contract_id, [])
        # Property observations are published as whole documents; enumerate every
        # one naming the identity so split evidence is never hidden by where, or
        # in which section, it was published.
        if contract_id == "emgi.property-observation.v1" and filter_params:
            return self._dedupe_mappings(
                [
                    doc
                    for doc in (*self._documents.get(contract_id, {}).values(), *records)
                    if self._tenant_matches_params(doc, filter_params)
                    and _property_observation_mentions(doc, filter_params)
                ]
            )
        if not filter_params:
            return list(records)
        matched = []
        for rec in records:
            if self._record_matches_params(contract_id, rec, filter_params):
                matched.append(rec)
        return matched

    @staticmethod
    def _tenant_matches_params(doc: Mapping[str, Any], params: Mapping[str, Any]) -> bool:
        # Check tenant_id at top level or metadata if specified. Collect both snake_case and
        # camelCase keys without short-circuiting so conflicting documents still reach facade
        # tenant-isolation enforcement and fail closed with an audit denial.
        if "tenant_id" in params:
            doc_tenants: set[str] = set()
            for key in ("tenant_id", "tenantId"):
                raw_val = doc.get(key)
                if raw_val is not None and str(raw_val).strip():
                    doc_tenants.add(str(raw_val).strip())
            meta = doc.get("metadata")
            if isinstance(meta, Mapping):
                for key in ("tenant_id", "tenantId"):
                    raw_val = meta.get(key)
                    if raw_val is not None and str(raw_val).strip():
                        doc_tenants.add(str(raw_val).strip())
            requested_tenant = str(params["tenant_id"]).strip()
            if doc_tenants and requested_tenant not in doc_tenants:
                return False
        return True

    def _document_matches_params(
        self,
        contract_id: str,
        doc: Mapping[str, Any],
        params: Mapping[str, Any],
    ) -> bool:
        """Check if a document payload matches the requested query parameters."""
        if not params:
            return True

        if not self._tenant_matches_params(doc, params):
            return False

        if contract_id == "emgi.site-market-context.v1":
            if not self._has_item_params(params, "site_id"):
                return True
            contexts = doc.get("contexts", [])
            return any(self._context_item_matches(ctx, params) for ctx in contexts)

        if contract_id == "emgi.market-cell-profile.v1":
            if not self._has_item_params(params, "cell_id"):
                return True
            cells = doc.get("cells", [])
            return any(self._cell_item_matches(cell, params) for cell in cells)

        if contract_id == "emgi.catchment-profile.v1":
            if not self._has_item_params(params, "catchment_id"):
                return True
            profiles = doc.get("profiles", [])
            return any(self._catchment_item_matches(prof, params) for prof in profiles)

        if contract_id == "emgi.coverage-surface.v1":
            if not self._coverage_surface_matches(doc, params):
                return False
            for k, v in params.items():
                if k in COVERAGE_CELL_PARAMS:
                    continue
                if k in doc and str(doc[k]) != str(v):
                    return False
            return True

        if contract_id == "emgi.property-observation.v1":
            conditions = {
                key: params.get(key) for key in ("listing_id", "source_listing_id", "property_id")
            }
            if conditions["listing_id"] is not None or conditions["source_listing_id"] is not None:
                id_fields = ("listing_obs_id", "source_listing_id", "property_id")
                return any(
                    isinstance(obs, Mapping)
                    and _names_listing(tuple(obs.get(name) for name in id_fields), **conditions)
                    for obs in doc.get("listing_observations", [])
                )
            if "property_id" in params:
                props = doc.get("properties", [])
                if not any(
                    isinstance(p, Mapping) and p.get("property_id") == params["property_id"]
                    for p in props
                ):
                    return False
            return True

        if contract_id in (
            "oday.store-reference.v1",
            "oday.store-coverage.v1",
            "oday.store-daily-performance.v1",
        ):
            for k, v in params.items():
                if k == "date_key":
                    if doc.get("business_date") != v and doc.get("date_key") != v:
                        return False
                elif k in doc and doc[k] != v:
                    return False
            return True

        for k, v in params.items():
            if k in doc and str(doc[k]) != str(v):
                return False
        return True

    def _context_item_matches(self, ctx: Mapping[str, Any], params: Mapping[str, Any]) -> bool:
        if "site_id" in params:
            identity = ctx.get("identity", {})
            if identity.get("site_id") != params["site_id"]:
                return False
        if "period_grain" in params:
            grain = str(ctx.get("period_grain"))
            target_grain = str(
                params["period_grain"].value
                if hasattr(params["period_grain"], "value")
                else params["period_grain"]
            )
            if grain != target_grain:
                return False
        if "period_key" in params and params["period_key"] is not None:
            if ctx.get("period_key") != params["period_key"]:
                return False
        return True

    def _cell_item_matches(self, cell: Mapping[str, Any], params: Mapping[str, Any]) -> bool:
        if "cell_id" in params:
            if not names_market_cell(
                params["cell_id"], cell_id=cell.get("cell_id"), h3_index=cell.get("h3_index")
            ):
                return False
        if "period_grain" in params:
            grain = str(cell.get("period_grain"))
            target_grain = str(
                params["period_grain"].value
                if hasattr(params["period_grain"], "value")
                else params["period_grain"]
            )
            if grain != target_grain:
                return False
        if "period_key" in params and params["period_key"] is not None:
            if cell.get("period_key") != params["period_key"]:
                return False
        return True

    @staticmethod
    def _has_item_params(params: Mapping[str, Any], identity_key: str) -> bool:
        """True when the query names a predicate about the nested items.

        A tenant-only query says nothing about individual contexts, cells or
        profiles, so the nested list must not decide the match: an envelope
        that carries an empty or absent list is still the document asked for.
        """
        return any(
            params.get(key) is not None for key in (identity_key, "period_grain", "period_key")
        )

    def _coverage_surface_matches(self, doc: Mapping[str, Any], params: Mapping[str, Any]) -> bool:
        """Match a coverage surface by the cell-level predicates in the query.

        `admin_code`, `h3_index`, `business_date`, `readiness` and `state`
        describe individual coverage cells, not the surface envelope, so a
        surface qualifies only when at least one of its cells satisfies every
        supplied predicate. Matching them against the envelope instead would
        select a ready surface for a query that asked for blocked coverage.
        """
        predicates = {k: params[k] for k in COVERAGE_CELL_PARAMS if params.get(k) is not None}
        if not predicates:
            return True
        return any(coverage_cell_matches(cell, predicates) for cell in doc.get("cells", []))

    def _catchment_item_matches(self, prof: Mapping[str, Any], params: Mapping[str, Any]) -> bool:
        if "catchment_id" in params:
            boundary_id = (
                prof.get("boundary", {}).get("catchment_id")
                if isinstance(prof.get("boundary"), dict)
                else None
            )
            if (
                prof.get("profile_id") != params["catchment_id"]
                and boundary_id != params["catchment_id"]
            ):
                return False
        if "period_grain" in params:
            grain = str(prof.get("period_grain"))
            target_grain = str(
                params["period_grain"].value
                if hasattr(params["period_grain"], "value")
                else params["period_grain"]
            )
            if grain != target_grain:
                return False
        if "period_key" in params and params["period_key"] is not None:
            if prof.get("period_key") != params["period_key"]:
                return False
        return True

    def _record_matches_params(
        self, contract_id: str, rec: Mapping[str, Any], params: Mapping[str, Any]
    ) -> bool:
        for k, v in params.items():
            if k == "tenant_id":
                requested = str(v).strip()
                if requested not in extract_authoritative_envelope_tenants(
                    rec, contract_id=contract_id
                ):
                    return False
            elif k not in rec or str(rec[k]) != str(v):
                return False
        return True


class DataPlatformClient:
    """Client adapter for reading released foundation and product data contracts.

    Guarantees:
    1. Read models are generated only from pinned contract releases (`oday_data_contracts_client`
       and `oday_data_product_contracts_client`).
    2. Strict read-only semantics: no provider credentials, no raw fetch, and no direct source-snapshot writes.
    3. Fail-closed contract validation and comprehensive release diagnostics.
    4. Strict polymorphic transport communication via DataPlatformTransport.
    """

    def __init__(self, transport: DataPlatformTransport | None = None) -> None:
        if transport is None:
            raise DataPlatformClientError(
                "DataPlatformClient requires an explicit DataPlatformTransport; "
                "InMemoryDataPlatformTransport is not a silent production default.",
                code="missing_transport",
            )
        self._transport = transport
        self._product_release: ProductRelease | None = None
        self._foundation_release: FoundationRelease | None = None

    def _verified_product_release(self) -> ProductRelease:
        """Load the checksum-verified pinned product release once per client."""
        if self._product_release is None:
            try:
                release = load_release()
                verify_product_release(release)
            except ProductClientError as err:
                raise DataPlatformIntegrityError(
                    f"Product contract release verification failed: {err}"
                ) from err
            self._product_release = release
        return self._product_release

    def _verified_foundation_release(self) -> FoundationRelease:
        """Load the checksum-verified pinned foundation release once per client."""
        if self._foundation_release is None:
            try:
                release = load_foundation_release()
                verify_foundation_release(release)
            except FoundationClientError as err:
                raise DataPlatformIntegrityError(
                    f"Foundation contract release verification failed: {err}"
                ) from err
            self._foundation_release = release
        return self._foundation_release

    def _pinned_product_schema(
        self, contract_id: str, *, schema_model: str | None = None
    ) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
        """The pinned model of a product document and the definitions it refers to."""
        release = self._verified_product_release()
        # DataGap is an addressable product defined in the pinned coverage
        # schema, not a separately pinned release. Use its actual definitions
        # for both document and record envelopes; do not validate as a surface.
        schema_contract_id = (
            "emgi.coverage-surface.v1" if contract_id == "emgi.data-gap.v1" else contract_id
        )
        try:
            pinned = release.pin.contract(schema_contract_id)
            schema = release.schema_for(pinned)
        except ProductClientError as err:
            raise DataPlatformIntegrityError(
                f"Pinned product contract {contract_id} is unavailable: {err}"
            ) from err
        defs = schema.get("$defs") or {}
        root_model = schema_model or (
            "DataGapDocument" if contract_id == "emgi.data-gap.v1" else pinned.root_model
        )
        if (schema_model or contract_id == "emgi.data-gap.v1") and root_model not in defs:
            raise DataPlatformIntegrityError(
                f"Pinned product contract {contract_id} has no {root_model} definition"
            )
        root = defs[root_model] if root_model in defs else schema
        return root, defs

    def _version_envelope_violations(
        self, contract_id: str, raw: Mapping[str, Any], *, schema_model: str | None = None
    ) -> list[str]:
        """Check the raw root envelope against its pinned version-field constraints.

        Generated ``from_dict`` fills a missing ``contract_version`` or
        ``product_version`` from its default and keeps any other string, so
        this must run on the fetched mapping before decoding. Only fields the
        pinned root model declares are checked, with exactly the constraints
        the schema states; a document that declares none is not given any.
        Violations name the field and keyword only, never the payload value.
        """
        root, defs = self._pinned_product_schema(contract_id, schema_model=schema_model)
        required_fields = set(root.get("required") or ())
        violations = _schema_version_envelope_violations(
            contract_id,
            root,
            raw,
            fields=(*PRODUCT_VERSION_ENVELOPE_FIELDS, *_PRODUCT_IDENTITY_FIELDS),
        )
        properties = root.get("properties")
        if isinstance(properties, Mapping) and isinstance(defs, Mapping):
            for field_name in ("blockers", "gaps"):
                prop_schema = properties.get(field_name)
                if not isinstance(prop_schema, Mapping):
                    continue
                if field_name not in raw:
                    if field_name in required_fields:
                        violations.append(f"{field_name}:required")
                    continue
                items_schema = prop_schema.get("items")
                if not isinstance(items_schema, Mapping):
                    continue
                ref = items_schema.get("$ref")
                if not isinstance(ref, str) or not ref.startswith("#/$defs/"):
                    continue
                target_schema = defs.get(ref.removeprefix("#/$defs/"))
                if not isinstance(target_schema, Mapping):
                    continue
                raw_items = raw.get(field_name)
                if not isinstance(raw_items, (list, tuple)):
                    violations.append(f"{field_name}:type")
                    continue
                for item in raw_items:
                    if not isinstance(item, Mapping):
                        violations.append(f"{field_name}:type")
                        continue
                    for item_violation in _schema_version_envelope_violations(
                        f"{contract_id}.{field_name}", target_schema, item
                    ):
                        prefixed = f"{field_name}.{item_violation}"
                        if prefixed not in violations:
                            violations.append(prefixed)
                    if contract_id in ("emgi.coverage-surface.v1", "emgi.data-gap.v1"):
                        for list_field in ("coverage_ids", "search_execution_ids"):
                            _validate_raw_string_list(
                                item, list_field, prefix=field_name, violations=violations
                            )
                        _validate_raw_metadata(item, prefix=field_name, violations=violations)

        if contract_id == "emgi.coverage-surface.v1":
            violations.extend(_coverage_field_violations(contract_id, defs, raw))
            _validate_raw_metadata(raw, prefix="", violations=violations)
            _validate_raw_string_list(
                raw,
                "dataset_ids",
                prefix="",
                violations=violations,
                required=True,
                min_items=1,
                min_item_length=1,
            )
            if "readiness" not in raw:
                violations.append("readiness:required")
            elif not isinstance(raw["readiness"], str):
                violations.append("readiness:type")
            if "readiness_reasons" in raw:
                _validate_raw_readiness_reasons(
                    raw["readiness_reasons"],
                    prefix="readiness_reasons",
                    violations=violations,
                )
            if "freshness" not in raw:
                violations.append("freshness:required")
            elif not isinstance(raw["freshness"], Mapping):
                violations.append("freshness:type")
            else:
                raw_fresh = raw["freshness"]
                for req_key in ("state", "evaluated_at", "stale_cell_count", "unknown_cell_count"):
                    if req_key not in raw_fresh:
                        violations.append(f"freshness.{req_key}:required")
                for str_key in ("state", "evaluated_at"):
                    if str_key in raw_fresh and not isinstance(raw_fresh[str_key], str):
                        violations.append(f"freshness.{str_key}:type")
                for int_key in ("stale_cell_count", "unknown_cell_count"):
                    if int_key in raw_fresh and (
                        isinstance(raw_fresh[int_key], bool)
                        or not isinstance(raw_fresh[int_key], int)
                    ):
                        violations.append(f"freshness.{int_key}:type")
                for opt_int_key in ("max_age_seconds", "sla_seconds"):
                    if (
                        opt_int_key in raw_fresh
                        and raw_fresh[opt_int_key] is not None
                        and (
                            isinstance(raw_fresh[opt_int_key], bool)
                            or not isinstance(raw_fresh[opt_int_key], int)
                        )
                    ):
                        violations.append(f"freshness.{opt_int_key}:type")

            if "cells" not in raw:
                violations.append("cells:required")
            elif not isinstance(raw["cells"], (list, tuple)):
                violations.append("cells:type")
            else:
                for cell in raw["cells"]:
                    if not isinstance(cell, Mapping):
                        violations.append("cells:item_type")
                        continue
                    for req_key in (
                        "cell_id",
                        "state",
                        "is_complete",
                        "negative_evidence_valid",
                        "observed_count",
                        "freshness_state",
                        "readiness",
                    ):
                        if req_key not in cell:
                            violations.append(f"cells.{req_key}:required")
                    for str_key in ("cell_id", "state", "freshness_state", "readiness"):
                        if str_key in cell and not isinstance(cell[str_key], str):
                            violations.append(f"cells.{str_key}:type")
                    for bool_key in ("is_complete", "negative_evidence_valid"):
                        if bool_key in cell and not isinstance(cell[bool_key], bool):
                            violations.append(f"cells.{bool_key}:type")
                    if "observed_count" in cell and (
                        isinstance(cell["observed_count"], bool)
                        or not isinstance(cell["observed_count"], int)
                    ):
                        violations.append("cells.observed_count:type")
                    for opt_int_key in ("expected_count", "age_seconds"):
                        if (
                            opt_int_key in cell
                            and cell[opt_int_key] is not None
                            and (
                                isinstance(cell[opt_int_key], bool)
                                or not isinstance(cell[opt_int_key], int)
                            )
                        ):
                            violations.append(f"cells.{opt_int_key}:type")
                    for opt_str_key in (
                        "quarantine_reason",
                        "admin_code",
                        "h3_index",
                        "entity_id",
                        "entity_type",
                        "business_date",
                    ):
                        if (
                            opt_str_key in cell
                            and cell[opt_str_key] is not None
                            and not isinstance(cell[opt_str_key], str)
                        ):
                            violations.append(f"cells.{opt_str_key}:type")
                    if "reasons" in cell:
                        _validate_raw_readiness_reasons(
                            cell["reasons"],
                            prefix="cells.reasons",
                            violations=violations,
                        )
                    for list_field in ("coverage_ids", "search_execution_ids"):
                        _validate_raw_string_list(
                            cell, list_field, prefix="cells", violations=violations
                        )
        elif contract_id == "emgi.data-gap.v1":
            _validate_raw_metadata(raw, prefix="", violations=violations)
            if schema_model == "DataGap":
                for list_field in ("coverage_ids", "search_execution_ids"):
                    _validate_raw_string_list(raw, list_field, prefix="", violations=violations)

        return violations

    def _foundation_version_envelope_violations(
        self, contract_id: str, raw: Mapping[str, Any]
    ) -> list[str]:
        """Check the raw foundation envelope and nested versioned contracts against pinned constraints."""
        release = self._verified_foundation_release()
        try:
            pinned = release.pin.contract(contract_id)
            schema = release.schema_for(pinned)
        except FoundationClientError as err:
            raise DataPlatformIntegrityError(
                f"Pinned foundation contract {contract_id} is unavailable: {err}"
            ) from err
        violations = _schema_version_envelope_violations(contract_id, schema, raw)

        properties = schema.get("properties")
        defs = schema.get("$defs")
        if isinstance(properties, Mapping) and isinstance(defs, Mapping):
            for sub_field in ("time_contract", "coverage"):
                sub_raw = raw.get(sub_field)
                sub_prop = properties.get(sub_field)
                if not isinstance(sub_raw, Mapping) or not isinstance(sub_prop, Mapping):
                    continue
                ref = sub_prop.get("$ref")
                sub_schema: Mapping[str, Any] | None = None
                if isinstance(ref, str) and ref.startswith("#/$defs/"):
                    candidate = defs.get(ref.removeprefix("#/$defs/"))
                    if isinstance(candidate, Mapping):
                        sub_schema = candidate
                elif isinstance(sub_prop.get("properties"), Mapping):
                    sub_schema = sub_prop
                if sub_schema is None:
                    continue
                sub_violations = _schema_version_envelope_violations(
                    f"{contract_id}.{sub_field}", sub_schema, sub_raw
                )
                x_contract_id = sub_schema.get("x-contract-id")
                if isinstance(x_contract_id, str) and x_contract_id.strip():
                    try:
                        x_pinned = release.pin.contract(x_contract_id.strip())
                        x_schema = release.schema_for(x_pinned)
                    except FoundationClientError:
                        x_schema = None
                    if isinstance(x_schema, Mapping):
                        scoped_x_schema = {
                            **x_schema,
                            "required": sub_schema.get("required") or (),
                        }
                        for item in _schema_version_envelope_violations(
                            f"{contract_id}.{sub_field}", scoped_x_schema, sub_raw
                        ):
                            if item not in sub_violations:
                                sub_violations.append(item)
                violations.extend(f"{sub_field}.{item}" for item in sub_violations)
        return violations

    def _validate_product_document(self, contract_id: str, doc: _ProductDocumentT) -> None:
        """Verify temporal causality, digest formats, and readiness consistency."""
        violations: list[str] = []

        if isinstance(
            doc,
            (SiteMarketContextDocument, MarketCellProfileDocument, CatchmentProfileDocument),
        ):
            doc_generated_dt = _parse_iso_timestamp(doc.generated_at)
            if doc_generated_dt is None:
                violations.append("generated_at:format")
            if doc.effective_as_of is not None and _parse_iso_timestamp(doc.effective_as_of) is None:
                violations.append("effective_as_of:format")
            doc_knowledge_dt: datetime | None = None
            if doc.knowledge_as_of is not None:
                doc_knowledge_dt = _parse_iso_timestamp(doc.knowledge_as_of)
                if doc_knowledge_dt is None:
                    violations.append("knowledge_as_of:format")

            if isinstance(doc, MarketCellProfileDocument):
                _validate_numeric_bounds(
                    doc,
                    {"h3_resolution": ("integer", 0.0, 15.0)},
                    prefix="document",
                    violations=violations,
                    required_fields=("h3_resolution",),
                )
            _validate_required_string(
                doc, "period_key", max_len=50, prefix="document.", violations=violations
            )

            doc_cutoffs: list[tuple[str, datetime]] = []
            if doc_generated_dt is not None:
                doc_cutoffs.append(("generated_at", doc_generated_dt))
            if doc_knowledge_dt is not None:
                doc_cutoffs.append(("knowledge_as_of", doc_knowledge_dt))

            validate_component_digests(doc, violations, seen_digests={})
            _validate_source_support(
                doc.source_support,
                cutoffs=doc_cutoffs,
                prefix="source_support",
                violations=violations,
            )

            items: Sequence[Any]
            if isinstance(doc, SiteMarketContextDocument):
                items = doc.contexts
            elif isinstance(doc, MarketCellProfileDocument):
                items = doc.cells
            else:
                items = doc.profiles

            for item in items:
                item_cutoffs = list(doc_cutoffs)
                doc_grain = getattr(doc.period_grain, "value", doc.period_grain)
                item_grain = getattr(item.period_grain, "value", item.period_grain)
                if item_grain != doc_grain:
                    violations.append("item.period_grain:document_mismatch")
                if item.period_key != doc.period_key:
                    violations.append("item.period_key:document_mismatch")
                if isinstance(item, SiteMarketContext):
                    _validate_required_string(
                        item, "context_id", max_len=200, prefix="item.", violations=violations
                    )
                    if item.effective_as_of is not None and _parse_iso_timestamp(item.effective_as_of) is None:
                        violations.append("item.effective_as_of:format")
                    if item.knowledge_as_of is not None:
                        ctx_knowledge_dt = _parse_iso_timestamp(item.knowledge_as_of)
                        if ctx_knowledge_dt is None:
                            violations.append("item.knowledge_as_of:format")
                        else:
                            if doc_knowledge_dt is not None:
                                if not _compare_ts(ctx_knowledge_dt, doc_knowledge_dt):
                                    violations.append(
                                        "item.knowledge_as_of:after_document_knowledge_as_of"
                                    )
                            elif doc_generated_dt is not None and not _compare_ts(
                                ctx_knowledge_dt, doc_generated_dt
                            ):
                                violations.append("item.knowledge_as_of:after_document_generated_at")
                            effective_ctx_k = ctx_knowledge_dt
                            if doc_knowledge_dt is not None and _compare_ts(
                                doc_knowledge_dt, ctx_knowledge_dt
                            ):
                                effective_ctx_k = doc_knowledge_dt
                            item_cutoffs = [
                                (lbl, dt) for lbl, dt in doc_cutoffs if lbl != "knowledge_as_of"
                            ]
                            item_cutoffs.append(("knowledge_as_of", effective_ctx_k))

                    _validate_required_string(
                        item.identity,
                        "site_id",
                        max_len=200,
                        prefix="identity.",
                        violations=violations,
                    )
                    _validate_numeric_bounds(
                        item.identity,
                        _SITE_IDENTITY_BOUNDS,
                        prefix="identity",
                        violations=violations,
                        required_fields=("latitude", "longitude", "h3_resolution"),
                    )
                    _validate_h3_cells(
                        [item.identity.primary_h3_index],
                        key="identity.primary_h3_index",
                        violations=violations,
                        resolution=item.identity.h3_resolution,
                    )
                    if item.catchment is not None:
                        _validate_h3_cells(
                            item.catchment.h3_cells,
                            key="catchment.h3_cells",
                            violations=violations,
                            resolution=item.catchment.h3_resolution,
                        )
                elif isinstance(item, MarketCellProfile):
                    _validate_required_string(
                        item, "cell_id", max_len=200, prefix="cell.", violations=violations
                    )
                    _validate_numeric_bounds(
                        item,
                        _CELL_ITEM_BOUNDS,
                        prefix="cell",
                        violations=violations,
                        required_fields=("h3_resolution",),
                    )
                    _validate_h3_cells(
                        [item.h3_index],
                        key="cell.h3_index",
                        violations=violations,
                        resolution=item.h3_resolution,
                    )
                    if isinstance(doc, MarketCellProfileDocument) and (
                        item.h3_resolution != doc.h3_resolution
                    ):
                        violations.append("cell.h3_resolution:document_mismatch")
                elif isinstance(item, CatchmentProfile):
                    _validate_required_string(
                        item, "profile_id", max_len=200, prefix="profile.", violations=violations
                    )
                    _validate_required_string(
                        item.boundary,
                        "catchment_id",
                        max_len=200,
                        prefix="boundary.",
                        violations=violations,
                    )
                    _validate_numeric_bounds(
                        item.origin,
                        _CATCHMENT_ORIGIN_BOUNDS,
                        prefix="origin",
                        violations=violations,
                        required_fields=("latitude", "longitude"),
                    )
                    _validate_h3_cells(
                        [item.origin.origin_h3], key="origin.origin_h3", violations=violations
                    )
                    _validate_h3_cells(
                        item.boundary.h3_cells,
                        key="boundary.h3_cells",
                        violations=violations,
                        resolution=item.boundary.h3_resolution,
                    )
                    _validate_numeric_bounds(
                        item.boundary,
                        _CATCHMENT_BOUNDS,
                        prefix="boundary",
                        violations=violations,
                        required_fields=("cutoff_seconds", "h3_resolution", "total_cells_count"),
                    )

                _validate_source_support(
                    item.source_support,
                    cutoffs=item_cutoffs,
                    prefix="item.source_support",
                    violations=violations,
                )
                _validate_product_coverage(item.coverage, violations, item=item)
                for attr in _PRODUCT_DOMAIN_ATTRS.get(type(item), ()):
                    domain_obj = getattr(item, attr, None)
                    if domain_obj is not None:
                        bounds = _DOMAIN_BOUNDS_BY_TYPE.get(type(domain_obj))
                        if bounds is not None:
                            _validate_numeric_bounds(
                                domain_obj,
                                bounds,
                                prefix=attr,
                                violations=violations,
                                required_fields=_DOMAIN_REQUIRED_NUMERIC_FIELDS_BY_TYPE.get(
                                    type(domain_obj), ()
                                ),
                            )
                        # A domain that says why it is unavailable is not available,
                        # and one that is unavailable has nothing to report.
                        unusable: str | None = None
                        reason = getattr(domain_obj, "unavailable_reason", None)
                        status = getattr(domain_obj, "status", None)
                        status = getattr(status, "value", status)
                        if status == "available" and reason is not None and str(reason).strip():
                            unusable = f"{attr}.status:available_when_unusable"
                        elif status == "unavailable" and _publishes_measures(domain_obj):
                            unusable = f"{attr}:populated_when_unusable"
                        if unusable is not None and unusable not in violations:
                            violations.append(unusable)
                        if isinstance(domain_obj, SiteEvent):
                            for ev in domain_obj.events:
                                _validate_numeric_bounds(
                                    ev,
                                    _EVENT_SUMMARY_BOUNDS,
                                    prefix=f"{attr}.events",
                                    violations=violations,
                                    required_fields=("confidence",),
                                )
                        _validate_source_support(
                            getattr(domain_obj, "source_support", None),
                            cutoffs=item_cutoffs,
                            prefix=f"{attr}.source_support",
                            violations=violations,
                        )

            if isinstance(doc, MarketCellProfileDocument):
                doc_grain = getattr(doc.period_grain, "value", doc.period_grain)
                for zone in doc.zones:
                    _validate_required_string(
                        zone, "zone_id", max_len=200, prefix="zone.", violations=violations
                    )
                    _validate_numeric_bounds(
                        zone,
                        _ZONE_ITEM_BOUNDS,
                        prefix="zone",
                        violations=violations,
                        required_fields=("h3_resolution", "total_cells_count"),
                    )
                    if zone.h3_resolution != doc.h3_resolution:
                        violations.append("zone.h3_resolution:document_mismatch")
                    _validate_h3_cells(
                        zone.h3_cells,
                        key="zone.h3_cells",
                        violations=violations,
                        resolution=zone.h3_resolution,
                    )
                    zone_grain = getattr(zone.period_grain, "value", zone.period_grain)
                    if zone_grain != doc_grain:
                        violations.append("zone.period_grain:document_mismatch")
                    if zone.period_key != doc.period_key:
                        violations.append("zone.period_key:document_mismatch")
                    _validate_source_support(
                        zone.source_support,
                        cutoffs=doc_cutoffs,
                        prefix="zone.source_support",
                        violations=violations,
                    )
                    _validate_product_coverage(zone.zone_coverage, violations, item=zone)
                    for attr in (
                        "aggregated_demographics",
                        "aggregated_competitors",
                        "aggregated_rent",
                        "aggregated_mobility",
                    ):
                        domain_obj = getattr(zone, attr, None)
                        if domain_obj is not None:
                            bounds = _DOMAIN_BOUNDS_BY_TYPE.get(type(domain_obj))
                            if bounds is not None:
                                _validate_numeric_bounds(
                                    domain_obj,
                                    bounds,
                                    prefix=attr,
                                    violations=violations,
                                    required_fields=_DOMAIN_REQUIRED_NUMERIC_FIELDS_BY_TYPE.get(
                                        type(domain_obj), ()
                                    ),
                                )
                            _validate_source_support(
                                getattr(domain_obj, "source_support", None),
                                cutoffs=doc_cutoffs,
                                prefix=f"{attr}.source_support",
                                violations=violations,
                            )

        elif isinstance(doc, PropertyObservationDocument):
            doc_created_dt = _parse_iso_timestamp(doc.created_at)
            if doc_created_dt is None:
                violations.append("created_at:format")
            doc_knowledge_dt = None
            if doc.knowledge_as_of is not None:
                doc_knowledge_dt = _parse_iso_timestamp(doc.knowledge_as_of)
                if doc_knowledge_dt is None:
                    violations.append("knowledge_as_of:format")

            obs_cutoffs: list[tuple[str, datetime]] = []
            if doc_created_dt is not None:
                obs_cutoffs.append(("created_at", doc_created_dt))
            if doc_knowledge_dt is not None:
                obs_cutoffs.append(("knowledge_as_of", doc_knowledge_dt))

            for prop in doc.properties:
                _validate_required_string(
                    prop, "property_id", max_len=200, prefix="properties.", violations=violations
                )
                _validate_required_string(
                    prop,
                    "normalized_address",
                    max_len=1000,
                    prefix="properties.",
                    violations=violations,
                )
                _validate_required_string(
                    prop, "county", max_len=50, prefix="properties.", violations=violations
                )
                _validate_required_string(
                    prop, "district", max_len=50, prefix="properties.", violations=violations
                )
                for opt_str_field, max_len in (
                    ("address_id", 200),
                    ("building_type", 100),
                    ("cadastral_parcel_id", 100),
                    ("h3_index", 20),
                ):
                    _validate_optional_string(
                        prop,
                        opt_str_field,
                        max_len=max_len,
                        prefix="properties.",
                        violations=violations,
                    )
                _validate_numeric_bounds(
                    prop, _PROPERTY_ENTITY_BOUNDS, prefix="properties", violations=violations
                )
                created_dt = _parse_iso_timestamp(prop.created_at)
                updated_dt = _parse_iso_timestamp(prop.updated_at)
                if created_dt is None:
                    violations.append("properties.created_at:format")
                if updated_dt is None:
                    violations.append("properties.updated_at:format")
                if created_dt is not None and updated_dt is not None and not _compare_ts(
                    created_dt, updated_dt
                ):
                    violations.append("properties.lifecycle:inverted")
                validate_property_entity_cutoffs(
                    prop, cutoffs=obs_cutoffs, violations=violations
                )

            obs_property_by_id: dict[str, set[str]] = {}
            for obs in doc.listing_observations:
                _validate_required_string(
                    obs,
                    "listing_obs_id",
                    max_len=200,
                    prefix="listing_observations.",
                    violations=violations,
                )
                _validate_required_string(
                    obs,
                    "property_id",
                    max_len=200,
                    prefix="listing_observations.",
                    violations=violations,
                )
                _validate_required_string(
                    obs,
                    "channel",
                    max_len=50,
                    prefix="listing_observations.",
                    violations=violations,
                )
                _validate_required_string(
                    obs,
                    "listing_kind",
                    max_len=50,
                    prefix="listing_observations.",
                    violations=violations,
                )
                for opt_str_field, max_len in (
                    ("source_listing_id", 200),
                    ("source_entity_id", 500),
                    ("raw_observation_id", 200),
                    ("target_floor", 50),
                    ("primary_use", 100),
                ):
                    _validate_optional_string(
                        obs,
                        opt_str_field,
                        max_len=max_len,
                        prefix="listing_observations.",
                        violations=violations,
                    )
                _validate_optional_bool(
                    obs, "has_elevator", prefix="listing_observations.", violations=violations
                )
                _validate_optional_bool(
                    obs, "has_furniture", prefix="listing_observations.", violations=violations
                )
                if isinstance(obs.listing_obs_id, str) and isinstance(obs.property_id, str):
                    obs_property_by_id.setdefault(obs.listing_obs_id, set()).add(obs.property_id)
                _validate_numeric_bounds(
                    obs, _LISTING_OBS_BOUNDS, prefix="listing_observations", violations=violations
                )
                obs_dt = _parse_iso_timestamp(obs.observed_at)
                first_dt = _parse_iso_timestamp(obs.first_seen_at)
                last_dt = _parse_iso_timestamp(obs.last_seen_at)
                avail_dt = (
                    _parse_iso_timestamp(obs.available_at)
                    if obs.available_at is not None
                    else None
                )
                if obs_dt is None:
                    violations.append("listing_observations.observed_at:format")
                if first_dt is None:
                    violations.append("listing_observations.first_seen_at:format")
                if last_dt is None:
                    violations.append("listing_observations.last_seen_at:format")
                if obs.available_at is not None and avail_dt is None:
                    violations.append("listing_observations.available_at:format")
                if first_dt is not None and last_dt is not None and not _compare_ts(
                    first_dt, last_dt
                ):
                    violations.append("listing_observations.seen_window:inverted")
                for cutoff_label, cutoff_dt in obs_cutoffs:
                    if obs_dt is not None and not _compare_ts(obs_dt, cutoff_dt):
                        violations.append(f"listing_observations.observed_at:after_{cutoff_label}")
                    if first_dt is not None and not _compare_ts(first_dt, cutoff_dt):
                        violations.append(f"listing_observations.first_seen_at:after_{cutoff_label}")
                    if last_dt is not None and not _compare_ts(last_dt, cutoff_dt):
                        violations.append(f"listing_observations.last_seen_at:after_{cutoff_label}")
                    if avail_dt is not None and not _compare_ts(avail_dt, cutoff_dt):
                        violations.append(f"listing_observations.available_at:after_{cutoff_label}")

            for hist in doc.status_histories:
                _validate_required_string(
                    hist,
                    "listing_obs_id",
                    max_len=200,
                    prefix="status_histories.",
                    violations=violations,
                )
                _validate_required_string(
                    hist,
                    "property_id",
                    max_len=200,
                    prefix="status_histories.",
                    violations=violations,
                )
                if (
                    isinstance(hist.listing_obs_id, str)
                    and isinstance(hist.property_id, str)
                    and hist.listing_obs_id in obs_property_by_id
                    and hist.property_id not in obs_property_by_id[hist.listing_obs_id]
                ):
                    violations.append("status_histories.property_id:mismatch")
                _validate_numeric_bounds(
                    hist, _STATUS_HISTORY_BOUNDS, prefix="status_histories", violations=violations,
                    required_fields=("days_on_market",),
                )
                first_dt = _parse_iso_timestamp(hist.first_seen_at)
                last_dt = _parse_iso_timestamp(hist.last_seen_at)
                if first_dt is None:
                    violations.append("status_histories.first_seen_at:format")
                if last_dt is None:
                    violations.append("status_histories.last_seen_at:format")
                if first_dt is not None and last_dt is not None and not _compare_ts(
                    first_dt, last_dt
                ):
                    violations.append("status_histories.seen_window:inverted")
                for tr in hist.transitions:
                    _validate_required_string(
                        tr,
                        "transition_id",
                        max_len=200,
                        prefix="status_histories.transitions.",
                        violations=violations,
                    )
                    _validate_required_string(
                        tr,
                        "listing_obs_id",
                        max_len=200,
                        prefix="status_histories.transitions.",
                        violations=violations,
                    )
                    _validate_required_string(
                        tr,
                        "property_id",
                        max_len=200,
                        prefix="status_histories.transitions.",
                        violations=violations,
                    )
                    if tr.listing_obs_id != hist.listing_obs_id:
                        violations.append("status_histories.transitions.listing_obs_id:mismatch")
                    if tr.property_id != hist.property_id:
                        violations.append("status_histories.transitions.property_id:mismatch")
                    _validate_numeric_bounds(
                        tr,
                        _STATUS_TRANSITION_BOUNDS,
                        prefix="status_histories.transitions",
                        violations=violations,
                    )
                    _validate_optional_string(
                        tr,
                        "reason",
                        max_len=500,
                        prefix="status_histories.transitions.",
                        violations=violations,
                    )
                    tr_dt = _parse_iso_timestamp(tr.transition_time)
                    if tr_dt is None:
                        violations.append("status_histories.transitions.transition_time:format")
                validate_status_history_cutoffs(
                    hist, cutoffs=obs_cutoffs, violations=violations
                )

        if violations:
            raise DataPlatformValidationError(
                f"{type(doc).__name__} failed contract integrity validation",
                details={
                    "contract_id": contract_id,
                    "integrity_violations": violations,
                },
            )

    def _validate_foundation_document(
        self,
        contract_id: str,
        doc: _FoundationDocumentT,
        *,
        raw: Mapping[str, Any] | None = None,
    ) -> None:
        """Verify pinned consts, boolean types, temporal windows, and completeness consistency."""
        violations: list[str] = []

        if isinstance(doc, EMGIPlatformFoundationConfig):
            _validate_bool_field(doc, "require_h3_extension", prefix="", violations=violations)
            _validate_bool_field(doc, "strict_prod", prefix="", violations=violations)
            _validate_numeric_bounds(
                doc, _FOUNDATION_CONFIG_BOUNDS, prefix="foundation_config", violations=violations
            )
            if type(doc.default_crs) is not int or doc.default_crs != 4326:
                violations.append("default_crs:const")
            if type(doc.taiwan_crs) is not int or doc.taiwan_crs != 3826:
                violations.append("taiwan_crs:const")
            if doc.object_store_backend not in _ALLOWED_FOUNDATION_BACKENDS:
                violations.append("object_store_backend:enum")

        elif isinstance(doc, StoreReference):
            if not isinstance(doc.store_id, str) or len(doc.store_id) < 1:
                violations.append("store_id:minLength")
            if not isinstance(doc.store_name, str) or len(doc.store_name) < 1:
                violations.append("store_name:minLength")
            if not isinstance(doc.entity_type, str) or doc.entity_type != "store":
                violations.append("entity_type:const")
            if (
                not isinstance(doc.source_row_digest, str)
                or _SHA256_HEX_RE.match(doc.source_row_digest) is None
            ):
                violations.append("source_row_digest:pattern")
            reg_dt = _parse_iso_timestamp(doc.registered_at)
            if reg_dt is None:
                violations.append("registered_at:format")
            eff_from = _parse_iso_timestamp(doc.effective_from, allow_date_only=True)
            if eff_from is None:
                violations.append("effective_from:format")
            eff_to = None
            if doc.effective_to is not None:
                eff_to = _parse_iso_timestamp(doc.effective_to, allow_date_only=True)
                if eff_to is None:
                    violations.append("effective_to:format")
            if eff_from is not None and eff_to is not None and not _compare_ts(eff_from, eff_to):
                violations.append("effective_window:inverted")
            if doc.geolocation is not None:
                _validate_numeric_bounds(
                    doc.geolocation,
                    {
                        "latitude": ("number", -90.0, 90.0),
                        "longitude": ("number", -180.0, 180.0),
                        "srid": ("integer", None, None),
                    },
                    prefix="geolocation",
                    violations=violations,
                )
            _validate_time_contract(doc.time_contract, violations)
            tc_k = (
                _parse_iso_timestamp(doc.time_contract.knowledge_as_of, allow_date_only=True)
                if doc.time_contract is not None and doc.time_contract.knowledge_as_of is not None
                else None
            )
            if reg_dt is not None and tc_k is not None and not _compare_ts(reg_dt, tc_k):
                violations.append("time_contract.knowledge_as_of:before_registered_at")

        elif isinstance(doc, StoreDayCoverage):
            if not isinstance(doc.store_id, str) or len(doc.store_id.strip()) < 1:
                violations.append("store_id:minLength")
            if (
                not isinstance(doc.business_date, str)
                or _parse_iso_timestamp(doc.business_date, allow_date_only=True) is None
            ):
                violations.append("business_date:format")
            if not isinstance(doc.raw_source_table, str) or doc.raw_source_table != "transactions":
                violations.append("raw_source_table:const")
            if (
                not isinstance(doc.raw_contract_fingerprint, str)
                or len(doc.raw_contract_fingerprint) < 1
            ):
                violations.append("raw_contract_fingerprint:minLength")
            win_start = _parse_iso_timestamp(doc.window_start, allow_date_only=True)
            win_end = _parse_iso_timestamp(doc.window_end, allow_date_only=True)
            if win_start is None:
                violations.append("window_start:format")
            if win_end is None:
                violations.append("window_end:format")
            if win_start is not None and win_end is not None and not _compare_ts(win_start, win_end):
                violations.append("window:inverted")

            cov = doc.coverage
            _validate_bool_field(cov, "is_complete", prefix="coverage.", violations=violations)
            _validate_bool_field(
                cov, "negative_evidence_valid", prefix="coverage.", violations=violations
            )
            for sub in getattr(cov, "sub_partitions", None) or ():
                _validate_bool_field(
                    sub, "is_complete", prefix="coverage.sub_partitions.", violations=violations
                )
            if not isinstance(cov.coverage_id, str) or len(cov.coverage_id.strip()) < 1:
                violations.append("coverage.coverage_id:minLength")
            elif len(cov.coverage_id) > 200 or _COVERAGE_ID_RE.match(cov.coverage_id) is None:
                violations.append("coverage.coverage_id:pattern")
            if not isinstance(cov.dataset_id, str) or len(cov.dataset_id.strip()) < 1:
                violations.append("coverage.dataset_id:minLength")
            if not isinstance(cov.scope_principal_id, str) or len(cov.scope_principal_id.strip()) < 1:
                violations.append("coverage.scope_principal_id:minLength")

            if cov.entity_type is not None:
                if not isinstance(cov.entity_type, str) or cov.entity_type.strip().casefold() != "store":
                    violations.append("coverage.entity_type:scope_mismatch")
            if cov.entity_id is not None:
                if (
                    not isinstance(cov.entity_id, str)
                    or not isinstance(doc.store_id, str)
                    or cov.entity_id.strip() != doc.store_id.strip()
                ):
                    violations.append("coverage.entity_id:store_id_mismatch")
            if cov.business_date is not None:
                if (
                    not isinstance(cov.business_date, str)
                    or _parse_iso_timestamp(cov.business_date, allow_date_only=True) is None
                    or cov.business_date.strip() != str(doc.business_date).strip()
                ):
                    violations.append("coverage.business_date:business_date_mismatch")

            _validate_numeric_bounds(
                cov, _STORE_COVERAGE_BOUNDS, prefix="coverage", violations=violations
            )
            cov_parsed: dict[str, datetime] = {}
            for fname in ("knowledge_as_of", "available_at", "reconciled_at"):
                fval = getattr(cov, fname, None)
                if fval is not None:
                    dt = _parse_iso_timestamp(fval, allow_date_only=True)
                    if dt is None:
                        violations.append(f"coverage.{fname}:format")
                    else:
                        cov_parsed[fname] = dt
            if (
                "available_at" in cov_parsed
                and "knowledge_as_of" in cov_parsed
                and not _compare_ts(cov_parsed["available_at"], cov_parsed["knowledge_as_of"])
            ):
                violations.append("coverage.available_at:after_knowledge_as_of")
            if "knowledge_as_of" in cov_parsed:
                cov_k = cov_parsed["knowledge_as_of"]
                if win_start is not None and not _compare_ts(win_start, cov_k):
                    violations.append("coverage.knowledge_as_of:before_window_start")
                if (
                    cov.is_complete is True
                    and win_end is not None
                    and not _compare_ts(win_end, cov_k)
                ):
                    violations.append("coverage.knowledge_as_of:before_window_end")
            if cov.time_window is not None:
                tw_start = _parse_iso_timestamp(cov.time_window.window_start, allow_date_only=True)
                tw_end = _parse_iso_timestamp(cov.time_window.window_end, allow_date_only=True)
                if tw_start is None:
                    violations.append("coverage.time_window.window_start:format")
                if tw_end is None:
                    violations.append("coverage.time_window.window_end:format")
                if tw_start is not None and tw_end is not None and not _compare_ts(tw_start, tw_end):
                    violations.append("coverage.time_window:inverted")
                tw_eff_from = (
                    _parse_iso_timestamp(cov.time_window.effective_from, allow_date_only=True)
                    if cov.time_window.effective_from is not None
                    else None
                )
                tw_eff_to = (
                    _parse_iso_timestamp(cov.time_window.effective_to, allow_date_only=True)
                    if cov.time_window.effective_to is not None
                    else None
                )
                if cov.time_window.effective_from is not None and tw_eff_from is None:
                    violations.append("coverage.time_window.effective_from:format")
                if cov.time_window.effective_to is not None and tw_eff_to is None:
                    violations.append("coverage.time_window.effective_to:format")
                if tw_eff_from is not None and tw_eff_to is not None and not _compare_ts(
                    tw_eff_from, tw_eff_to
                ):
                    violations.append("coverage.time_window.effective_window:inverted")
            cov_state = getattr(cov.state, "value", cov.state)
            if cov.is_complete is True:
                if cov_state not in _COMPLETE_COVERAGE_STATES:
                    violations.append("coverage.is_complete:state_contradiction")
                if cov.quarantine_reason is not None:
                    violations.append("coverage.is_complete:quarantined")
            raw_cov = (
                raw.get("coverage")
                if isinstance(raw, Mapping) and isinstance(raw.get("coverage"), Mapping)
                else {}
            )
            if (
                cov_state == "complete"
                and "observed_count" in raw_cov
                and isinstance(cov.observed_count, int)
                and not isinstance(cov.observed_count, bool)
                and cov.observed_count == 0
            ):
                violations.append("coverage.observed_count:contradicts_complete_state")
            if cov_state == "empty":
                if (
                    isinstance(cov.observed_count, int)
                    and not isinstance(cov.observed_count, bool)
                    and cov.observed_count > 0
                ):
                    violations.append("coverage.observed_count:contradicts_empty_state")
                if cov.observation_ids:
                    violations.append("coverage.observation_ids:contradicts_empty_state")

        elif isinstance(doc, StoreDailyPerformance):
            _validate_bool_field(doc, "is_complete", prefix="", violations=violations)
            _validate_bool_field(doc, "is_valid_zero", prefix="", violations=violations)
            if not isinstance(doc.store_id, str) or len(doc.store_id.strip()) < 1:
                violations.append("store_id:minLength")
            if (
                not isinstance(doc.business_date, str)
                or _parse_iso_timestamp(doc.business_date, allow_date_only=True) is None
            ):
                violations.append("business_date:format")
            if not isinstance(doc.coverage_id, str) or len(doc.coverage_id.strip()) < 1:
                violations.append("coverage_id:minLength")
            if not isinstance(doc.raw_source_table, str) or doc.raw_source_table != "transactions":
                violations.append("raw_source_table:const")
            if (
                not isinstance(doc.raw_contract_fingerprint, str)
                or len(doc.raw_contract_fingerprint) < 1
            ):
                violations.append("raw_contract_fingerprint:minLength")
            _validate_numeric_bounds(
                doc,
                _STORE_DAILY_PERFORMANCE_BOUNDS,
                prefix="store_daily_performance",
                violations=violations,
            )
            win_start = _parse_iso_timestamp(doc.window_start, allow_date_only=True)
            win_end = _parse_iso_timestamp(doc.window_end, allow_date_only=True)
            if win_start is None:
                violations.append("window_start:format")
            if win_end is None:
                violations.append("window_end:format")
            if win_start is not None and win_end is not None and not _compare_ts(win_start, win_end):
                violations.append("window:inverted")
            _validate_time_contract(doc.time_contract, violations)
            tc_k = (
                _parse_iso_timestamp(doc.time_contract.knowledge_as_of, allow_date_only=True)
                if doc.time_contract is not None and doc.time_contract.knowledge_as_of is not None
                else None
            )
            if tc_k is not None:
                if win_start is not None and not _compare_ts(win_start, tc_k):
                    violations.append("time_contract.knowledge_as_of:before_window_start")
                if (
                    doc.is_complete is True
                    and win_end is not None
                    and not _compare_ts(win_end, tc_k)
                ):
                    violations.append("time_contract.knowledge_as_of:before_window_end")
            cov_state = getattr(doc.coverage_state, "value", doc.coverage_state)
            if doc.is_complete is True and cov_state not in _COMPLETE_COVERAGE_STATES:
                violations.append("is_complete:state_contradiction")
            if (
                cov_state == "complete"
                and isinstance(doc.transaction_count, int)
                and not isinstance(doc.transaction_count, bool)
                and doc.transaction_count == 0
            ):
                violations.append("transaction_count:contradicts_complete_state")
            if cov_state == "empty":
                if (
                    isinstance(doc.transaction_count, int)
                    and not isinstance(doc.transaction_count, bool)
                    and doc.transaction_count > 0
                ):
                    violations.append("transaction_count:contradicts_empty_state")
                for amt_field in ("gross_amount", "paid_amount"):
                    amt_val = _parse_finite_decimal(getattr(doc, amt_field, None))
                    if amt_val is not None and amt_val > 0:
                        violations.append(f"{amt_field}:contradicts_empty_state")

        elif isinstance(doc, OperationalStartObservation):
            _validate_bool_field(doc, "is_left_censored", prefix="", violations=violations)
            if not isinstance(doc.store_id, str) or len(doc.store_id) < 1:
                violations.append("store_id:minLength")
            win_start = _parse_iso_timestamp(
                doc.observation_window_start, allow_date_only=True
            )
            win_end = _parse_iso_timestamp(doc.observation_window_end, allow_date_only=True)
            if win_start is None:
                violations.append("observation_window_start:format")
            if win_end is None:
                violations.append("observation_window_end:format")
            if win_start is not None and win_end is not None and not _compare_ts(win_start, win_end):
                violations.append("observation_window:inverted")
            obs_start_dt = (
                _parse_iso_timestamp(doc.observed_start_at, allow_date_only=True)
                if doc.observed_start_at is not None
                else None
            )
            if doc.observed_start_at is not None and obs_start_dt is None:
                violations.append("observed_start_at:format")
            if doc.is_operator_truth is not False:
                violations.append("is_operator_truth:const")
            _validate_time_contract(doc.time_contract, violations)
            tc_k = (
                _parse_iso_timestamp(doc.time_contract.knowledge_as_of, allow_date_only=True)
                if doc.time_contract is not None and doc.time_contract.knowledge_as_of is not None
                else None
            )
            if tc_k is not None:
                if win_start is not None and not _compare_ts(win_start, tc_k):
                    violations.append(
                        "time_contract.knowledge_as_of:before_observation_window_start"
                    )
                if win_end is not None and not _compare_ts(win_end, tc_k):
                    violations.append(
                        "time_contract.knowledge_as_of:before_observation_window_end"
                    )
                if obs_start_dt is not None and not _compare_ts(obs_start_dt, tc_k):
                    violations.append("observed_start_at:after_knowledge_as_of")

        if violations:
            raise DataPlatformValidationError(
                f"{type(doc).__name__} failed contract integrity validation",
                details={
                    "contract_id": contract_id,
                    "integrity_violations": violations,
                },
            )

    @staticmethod
    def _coverage_cell_place(spatial_grain: str, cell: CoverageCell) -> Any:
        """The place a cell reports on, in the spatial unit its surface declares.

        Other spatial fields are auxiliary and must neither separate nor merge
        cells. Only when the declared unit is not published are cells compared by
        everything that is, so that indistinguishable ones still count as one.
        """
        geometry = cell.query_geometry
        h3_index = coverage_cell_value(cell, "h3_index") or None
        admin_code = coverage_cell_value(cell, "admin_code") or None
        shape: Any = None
        if geometry is not None and geometry.coordinates is not None:
            shape = (
                geometry.geometry_type,
                geometry.srid,
                _hashable_coordinates(geometry.coordinates),
            )
        units = {
            "h3_cell": h3_index and h3_index.lower(),
            "admin_code": admin_code,
            "geometry": shape,
            "entity": cell.entity_id,
            "global": "global",
        }
        place = units.get(spatial_grain)
        if place is not None:
            return (spatial_grain, place)
        published = (units["h3_cell"], admin_code, shape)
        return published if any(unit is not None for unit in published) else None

    @staticmethod
    def _published_period(
        entry: CoverageCell | DataGap, timezone: ZoneInfo
    ) -> tuple[date | None, tuple[datetime, datetime] | None]:
        """The business date and the store-local window an entry says it covers."""
        try:
            day = date.fromisoformat(entry.business_date or "")
        except ValueError:
            day = None
        if entry.time_window is None:
            return day, None
        start = _parse_iso_timestamp(entry.time_window.window_start)
        end = _parse_iso_timestamp(entry.time_window.window_end)
        if start is None or end is None:
            return day, None  # Reported as a format violation.
        return day, (start.astimezone(timezone), end.astimezone(timezone))

    @staticmethod
    def _calendar_span(
        temporal_grain: str, day: date, timezone: ZoneInfo
    ) -> tuple[datetime, datetime]:
        """The day, ISO week or month that ``day`` stands for, in store-local time."""
        first, last = day, day
        if temporal_grain == "week":
            first = day - timedelta(days=day.weekday())
            last = first + timedelta(days=6)
        elif temporal_grain == "month":
            first = day.replace(day=1)
            last = day.replace(day=monthrange(day.year, day.month)[1])
        return (
            datetime.combine(first, time.min, tzinfo=timezone),
            datetime.combine(last + timedelta(days=1), time.min, tzinfo=timezone),
        )

    @staticmethod
    def _spans_overlap(left: tuple[datetime, datetime], right: tuple[datetime, datetime]) -> bool:
        # Local times of one zone compare by the clock on the wall, which shows
        # the same hour twice when it is set back; only instants are ordered.
        left = (left[0].astimezone(UTC), left[1].astimezone(UTC))
        right = (right[0].astimezone(UTC), right[1].astimezone(UTC))
        start, end = max(left[0], right[0]), min(left[1], right[1])
        # An empty span is an instant, which still falls within a period.
        return start < end or (start == end and (left[0] == left[1] or right[0] == right[1]))

    @staticmethod
    def _period_violations(entry: CoverageCell | DataGap, timezone: ZoneInfo) -> list[str]:
        """Check that an entry's business date falls within the window it also names."""
        try:
            day, window = DataPlatformClient._published_period(entry, timezone)
            if day is None:
                return []
            span = DataPlatformClient._calendar_span("day", day, timezone)
            if window is not None and not DataPlatformClient._spans_overlap(span, window):
                return ["time_window:contradicts_business_date"]
        except OverflowError:
            return ["time_window:range"]
        return []

    @staticmethod
    def _window_names_unit(temporal_grain: str, window: tuple[datetime, datetime]) -> bool:
        """Whether a window is short enough to stand for one day, week or month."""
        # Store-local wall time, so a day of 25 hours is still one day.
        length = window[1].replace(tzinfo=None) - window[0].replace(tzinfo=None)
        return length <= timedelta(days={"week": 7, "month": 31}.get(temporal_grain, 1))

    @staticmethod
    def _reported_spans(
        temporal_grain: str, timezone: ZoneInfo, entry: CoverageCell | DataGap
    ) -> list[tuple[datetime, datetime]]:
        """The time an entry speaks for: its window, and the whole unit it reports on.

        Only a surface reporting by window tells parts of one unit apart, so in
        any other grain part of a day stands for that day, dated or not. Where
        no grain is declared the day is the smallest unit a date can name.
        """
        day, window = DataPlatformClient._published_period(entry, timezone)
        spans = [] if window is None else [window]
        if window is not None and temporal_grain == "window":
            return spans
        if (
            day is None
            and window is not None
            and DataPlatformClient._window_names_unit(temporal_grain, window)
        ):
            day = window[0].date()
        if day is not None:
            spans.append(DataPlatformClient._calendar_span(temporal_grain, day, timezone))
        return spans

    @staticmethod
    def _coverage_cell_periods(temporal_grain: str, timezone: ZoneInfo, cell: CoverageCell) -> set[Any]:
        """Every name of the period a cell reports on, in the unit its surface declares.

        Cells sharing any of them report on one period: the date and the window
        of a cell are two spellings of it, and a query may use either.
        """
        if temporal_grain == "none":
            return {None}
        day, window = DataPlatformClient._published_period(cell, timezone)
        if temporal_grain == "window":
            if window is None and day is not None:
                window = DataPlatformClient._calendar_span("day", day, timezone)
            return {window and tuple(bound.astimezone(UTC) for bound in window)}
        periods: set[Any] = set()
        if window is not None:
            names_unit = DataPlatformClient._window_names_unit(temporal_grain, window)
            if names_unit or day is None:
                periods.add(tuple(bound.astimezone(UTC) for bound in window))
            if names_unit and day is None:
                day = window[0].date()
        if day is not None:
            periods.add(
                {"week": tuple(day.isocalendar())[:2], "month": (day.year, day.month)}.get(
                    temporal_grain, day
                )
            )
        return periods or {cell.business_date}

    @staticmethod
    def _coverage_cell_conflicts(surface: CoverageSurface) -> list[str]:
        """Find entries contradicting their own period, and cells contradicting each other.

        ``cell_id`` is the contract's unique key in space and time. A second
        name for the same place, entity and period is a conflict as soon as it
        reports something else, since a filter or page would pick a side.
        """
        violations: list[str] = []
        seen_ids: set[str] = set()
        answers: dict[tuple[Any, ...], tuple[Any, ...]] = {}
        try:
            timezone = ZoneInfo(surface.store_timezone)
        except (KeyError, ValueError, OSError):
            return ["store_timezone:unknown"]
        for gap in surface.blockers:
            violations.extend(
                f"blockers.{name}" for name in DataPlatformClient._period_violations(gap, timezone)
            )
        for cell in surface.cells:
            if cell.cell_id in seen_ids:
                violations.append("cells.cell_id:duplicate")
            seen_ids.add(cell.cell_id)

            violations.extend(
                f"cells.{name}" for name in DataPlatformClient._period_violations(cell, timezone)
            )
            try:
                periods = DataPlatformClient._coverage_cell_periods(
                    surface.temporal_grain, timezone, cell
                )
            except OverflowError:
                violations.append("cells.time_window:range")
                continue
            place = DataPlatformClient._coverage_cell_place(surface.spatial_grain, cell)
            if place is None and cell.entity_id is None:
                continue
            answer = (cell.state, cell.observed_count, cell.readiness, cell.freshness_state)
            for period in periods:
                key = (place, cell.entity_type, cell.entity_id, period)
                if answers.setdefault(key, answer) != answer:
                    violations.append("cells:ambiguous_target")
        return sorted(set(violations))

    @staticmethod
    def _coverage_cell_place_violations(surface: CoverageSurface) -> list[str]:
        """Check each cell's H3 index, wherever published, and that it names one place."""
        violations: list[str] = []
        if surface.h3_resolution is not None or surface.spatial_grain == "h3_cell":
            published = [coverage_cell_value(cell, "h3_index") for cell in surface.cells]
            _validate_h3_cells(
                [index for index in published if index is not None],
                key="cells.h3_index",
                violations=violations,
                resolution=surface.h3_resolution,
            )
        for cell in surface.cells:
            geometry = cell.query_geometry
            if geometry is None:
                continue
            # The query envelope may be wider than the cell, but not elsewhere.
            if cell.h3_index and geometry.h3_index:
                invalid: list[str] = []
                _validate_h3_cells(
                    [cell.h3_index, geometry.h3_index], key="cells.h3_index", violations=invalid
                )
                if not invalid and not _h3_cells_overlap(cell.h3_index, geometry.h3_index):
                    invalid = ["cells.query_geometry.h3_index:mismatch"]
                violations.extend(invalid)
            if (
                cell.admin_code
                and geometry.admin_code
                and not cell.admin_code.startswith(geometry.admin_code)
                and not geometry.admin_code.startswith(cell.admin_code)
            ):
                violations.append("cells.query_geometry.admin_code:mismatch")
        return list(dict.fromkeys(violations))

    @staticmethod
    def _rests_on_named_proof(gap: DataGap, cell: CoverageCell) -> bool | None:
        """Whether a cell rests on evidence a gap names by ID; None when that is left open.

        Any one proof or search in common settles it. Ruling the cell out takes an
        answer on every kind of evidence the gap names: a cell naming other proofs
        but no search has not said that it rests on none of the searches.
        """
        left_open = False
        for field_name in ("coverage_ids", "search_execution_ids"):
            withdrawn = getattr(gap, field_name)
            held = getattr(cell, field_name)
            if not set(withdrawn).isdisjoint(held):
                return True
            left_open = left_open or bool(withdrawn and not held)
        if left_open or not (gap.coverage_ids or gap.search_execution_ids):
            return None
        return False

    @staticmethod
    def _gap_concerns_cell(
        gap: DataGap, cell: CoverageCell, surface: CoverageSurface, timezone: ZoneInfo
    ) -> bool | None:
        """Whether a gap is about a cell: yes, no, or None when the gap leaves it open.

        Naming the cell or its evidence settles it. Otherwise a differing
        entity, place or period rules the cell out, and a matching entity or
        place confirms it; a period alone says when, not which cell.
        """
        by_proof = DataPlatformClient._rests_on_named_proof(gap, cell)
        if gap.cell_id == cell.cell_id or by_proof is True:
            return True
        if gap.cell_id is not None or by_proof is False:
            return False

        verdicts: list[bool] = []
        if gap.entity_type and cell.entity_type and gap.entity_type != cell.entity_type:
            return False
        if gap.entity_id and cell.entity_id:
            verdicts.append(gap.entity_id == cell.entity_id)
        region = gap.query_geometry
        if region is not None:
            h3_index = coverage_cell_value(cell, "h3_index")
            if region.h3_index and h3_index:
                if h3.is_valid_cell(region.h3_index) and h3.is_valid_cell(h3_index):
                    verdicts.append(_h3_cells_overlap(region.h3_index, h3_index))
            admin_code = coverage_cell_value(cell, "admin_code")
            if region.admin_code and admin_code:
                if region.admin_code == admin_code:
                    verdicts.append(True)
                elif not admin_code.startswith(region.admin_code):
                    verdicts.append(False)
            shape = cell.query_geometry
            if region.coordinates is not None and shape is not None and shape.coordinates is not None:
                same = (region.geometry_type, region.srid, region.coordinates) == (
                    shape.geometry_type,
                    shape.srid,
                    shape.coordinates,
                )
                if same or region.geometry_type == shape.geometry_type == "POINT":
                    verdicts.append(same)
        try:
            # A gap withdraws the time it names; the cell speaks for its whole unit.
            withdrawn = DataPlatformClient._reported_spans("window", timezone, gap)
            reported = DataPlatformClient._reported_spans(surface.temporal_grain, timezone, cell)
            if (
                withdrawn
                and reported
                and not any(
                    DataPlatformClient._spans_overlap(left, right)
                    for left in withdrawn
                    for right in reported
                )
            ):
                return False
        except OverflowError:
            pass  # Reported with the entry's own period.
        if not all(verdicts):
            return False
        names_evidence = bool(gap.coverage_ids or gap.search_execution_ids)
        return True if verdicts and not names_evidence else None

    @staticmethod
    def _place_and_time(
        entry: DataGap | CoverageCell, surface: CoverageSurface, timezone: ZoneInfo
    ) -> dict[str, Any]:
        """What an entry names of the things one cell of its surface has only one of.

        The period is the first and the last unit the entry reaches into.
        """
        admin_code = coverage_cell_value(entry, "admin_code")
        named: dict[str, Any] = {
            "cell_id": entry.cell_id,
            "entity_type": entry.entity_type or None,
            "entity_id": entry.entity_id or None,
            "admin_code": None if surface.spatial_grain == "global" else admin_code or None,
        }
        index = coverage_cell_value(entry, "h3_index")
        resolution = surface.h3_resolution
        if (
            index
            and surface.spatial_grain == "h3_cell"
            and resolution is not None
            and h3.is_valid_cell(index)
        ):
            named["h3_index"] = h3.cell_to_parent(index, min(resolution, h3.get_resolution(index)))
        unit: Callable[[date], int] | None = {
            "business_date": date.toordinal,
            "day": date.toordinal,
            "week": lambda day: (day.toordinal() - 1) // 7,
            "month": lambda day: day.year * 12 + day.month,
        }.get(surface.temporal_grain)
        if unit is not None:
            try:
                day, window = DataPlatformClient._published_period(entry, timezone)
                days = [day] if day is not None else []
                if window is not None:
                    last = max(window[0], window[1] - timedelta(microseconds=1))
                    days += [window[0].date(), last.date()]
            except OverflowError:
                days = []  # Reported with the entry's own period.
            if days:
                named["period"] = (unit(min(days)), unit(max(days)))
        return {name: value for name, value in named.items() if value is not None}

    @staticmethod
    def _may_be_one_cell(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
        """Whether one cell can be in both places and times; what is not named is open."""
        for name in left.keys() & right.keys():
            one, other = left[name], right[name]
            if name == "h3_index":
                agree = _h3_cells_overlap(one, other)
            elif name == "admin_code":
                agree = one.startswith(other) or other.startswith(one)
            elif name == "period":
                agree = max(one[0], other[0]) <= min(one[1], other[1])
            else:
                agree = one == other
            if not agree:
                return False
        return True

    @staticmethod
    def _claims_fit_cells(
        claims: Sequence[tuple[str, frozenset[int], Mapping[str, Any]]],
        known: Sequence[Sequence[Mapping[str, Any]]],
        counted: Mapping[str, int],
        unpublished: int,
    ) -> bool:
        """Whether every claim can be given a cell that may bear it, all at once.

        Each claim comes with its fact, the listed cells that may bear it and the
        place and time it names; ``known`` is what is said of each listed cell
        itself, ``counted`` how many unlisted ones the counts ask for. One cell may
        bear many claims, whatever their facts, but is one entity in one place and
        period and has one freshness state. So a claim goes to a listed cell, shares
        an unlisted one, or takes an unlisted one of its own.

        This looks for one arrangement and steps back where it gets stuck. Giving up
        after a bounded number of steps refuses the surface: no arrangement is shown.
        """
        # The most constrained first, each distinct claim once.
        pending = sorted(
            {
                (fact, hosts, tuple(sorted(scope.items()))): (fact, hosts, scope)
                for fact, hosts, scope in claims
            }.values(),
            key=lambda claim: (len(claim[1]), -len(claim[2])),
        )
        borne = [list(said) for said in known]
        unlisted: list[tuple[list[str], list[Mapping[str, Any]]]] = []

        def enough_unlisted() -> bool:
            stale = sum(_STALE in facts for facts, _ in unlisted)
            undated = sum(_UNDATED in facts for facts, _ in unlisted)
            # Cells the counts ask for may also bear what does not say how fresh they are.
            dated = max(stale, counted.get(_STALE, 0)) + max(undated, counted.get(_UNDATED, 0))
            return max(dated, len(unlisted), counted.get(_WITHDRAWN, 0)) <= unpublished

        def places(
            fact: str, hosts: frozenset[int], scope: Mapping[str, Any]
        ) -> Iterator[tuple[list[str], list[Mapping[str, Any]]]]:
            may_be = DataPlatformClient._may_be_one_cell
            for index in sorted(hosts):
                scopes = borne[index]
                if all(may_be(scope, other) for other in scopes):
                    yield [], scopes
            for facts, scopes in list(unlisted):
                if {fact, *facts} >= {_STALE, _UNDATED}:
                    continue
                if all(may_be(scope, other) for other in scopes):
                    yield facts, scopes
            cell: tuple[list[str], list[Mapping[str, Any]]] = ([], [])
            unlisted.append(cell)
            yield cell
            unlisted.pop()

        if not enough_unlisted():
            return False
        steps = 1000 + 10 * len(pending)
        trail = [places(*pending[0])] if pending else []
        placed: list[tuple[list[str], list[Mapping[str, Any]]]] = []
        while trail:
            if len(placed) == len(trail):
                for taken in placed.pop():
                    taken.pop()
            cell = next(trail[-1], None)
            if cell is None:
                trail.pop()
                continue
            steps -= 1
            if steps < 0:
                return False
            fact, _, scope = pending[len(trail) - 1]
            cell[0].append(fact)
            cell[1].append(scope)
            placed.append(cell)
            if not enough_unlisted():
                continue
            if len(trail) == len(pending):
                return True
            trail.append(places(*pending[len(trail)]))
        return not pending

    @staticmethod
    def _coverage_claims(
        surface: CoverageSurface, blockers: Mapping[str, DataGap], timezone: ZoneInfo
    ) -> tuple[list[_CoverageClaim], list[list[dict[str, Any]]]]:
        """Everything a surface states about stale, undated or withdrawn cells.

        This is the one inventory of such statements: labels, ages, counts, gaps
        and reasons. Each only says what it states and which cells it is or may be
        about; what follows is decided for all alike in
        :meth:`_coverage_claim_violations`. Beside them is what is said of
        each cell's place and time, by itself and by gaps naming it by ID.
        """
        cells = surface.cells
        everywhere = frozenset(range(len(cells)))
        freshness = surface.freshness
        evaluated_dt = _parse_iso_timestamp(freshness.evaluated_at)
        sla_seconds = freshness.sla_seconds

        def expired(age: float | None) -> bool:
            return (
                age is not None
                and isinstance(sla_seconds, int)
                and not isinstance(sla_seconds, bool)
                and 0 <= sla_seconds < age
            )

        def stated_age(entry: CoverageCell | DataGap) -> float | None:
            return _oldest_stated_age(entry.age_seconds, entry.knowledge_as_of, evaluated_dt)

        claims: list[_CoverageClaim] = []

        # What a cell says about itself.
        for index, cell in enumerate(cells):
            itself = frozenset({index})
            if expired(stated_age(cell)):
                claims.append(
                    _CoverageClaim(
                        _STALE,
                        "cell",
                        concerned=itself,
                        possible=itself,
                        proven_by_age=True,
                        contradicted="cells.freshness_state:exceeds_sla",
                    )
                )
            for stated, violation in (
                (
                    cell.freshness_state in ("stale", "unknown"),
                    f"cells.freshness_state:{cell.freshness_state}_when_ready",
                ),
                (
                    cell.quarantine_reason is not None,
                    "cells.quarantine_reason:quarantined_when_ready",
                ),
                (
                    cell.state in _INCOMPLETE_COVERAGE_SURFACE_CELL_STATES,
                    "cells.readiness:contradicts_state",
                ),
            ):
                if stated:
                    claims.append(
                        _CoverageClaim(
                            _WITHDRAWN,
                            "cell",
                            concerned=itself,
                            possible=itself,
                            contradicted=violation,
                        )
                    )

        # What the summary says: the verdict, the ages and the counts.
        if surface.readiness in ("blocked", "unknown"):
            # Some cell blocks a blocked surface; an unknown one has none to offer.
            claims.append(
                _CoverageClaim(
                    _WITHDRAWN,
                    "summary",
                    concerned=everywhere if surface.readiness == "unknown" else frozenset(),
                    possible=everywhere,
                    contradicted="cells.readiness:contradicts_surface_readiness",
                    unattributed="cells.readiness:contradicts_surface_readiness",
                )
            )
        oldest_age = _oldest_stated_age(
            freshness.max_age_seconds, freshness.oldest_knowledge_as_of, evaluated_dt
        )
        newest_age = _oldest_stated_age(None, freshness.newest_knowledge_as_of, evaluated_dt)
        cutoff_age = _oldest_stated_age(None, surface.knowledge_as_of, evaluated_dt)
        if expired(newest_age) or expired(cutoff_age):
            # The envelope cutoff bounds every observation, so no cell can be fresh. One
            # that states no age is not dated by it, unless it is on offer.
            observed = frozenset(
                index
                for index, cell in enumerate(cells)
                if cell.freshness_state in ("fresh", "stale") or cell.readiness == "ready"
            )
            claims.append(
                _CoverageClaim(
                    _STALE,
                    "summary",
                    concerned=observed,
                    possible=observed,
                    proven_by_age=True,
                    contradicted="cells.freshness_state:exceeds_sla",
                )
            )
        if expired(oldest_age) or expired(newest_age):
            # Unlike the cutoff, these are ages of cells that were observed. A cell
            # of another age is not the oldest; ages are published in whole seconds.
            claims.append(
                _CoverageClaim(
                    _STALE,
                    "summary",
                    possible=frozenset(
                        index
                        for index, cell in enumerate(cells)
                        if oldest_age is None
                        or (age := stated_age(cell)) is None
                        or abs(age - oldest_age) <= 1
                    ),
                    count=1,
                    proven_by_age=True,
                    unattributed=_UNATTRIBUTED_VIOLATIONS[_STALE_REASON_CODE],
                )
            )
        # With nothing on offer, an undated summary is a gap to show, not a cell to find.
        offered = any(cell.readiness == "ready" for cell in cells)
        for code, count in (
            (_STALE_REASON_CODE, freshness.stale_cell_count),
            (_STALE_REASON_CODE, int(freshness.state == "stale")),
            (_UNKNOWN_FRESHNESS_REASON_CODE, freshness.unknown_cell_count),
            (_UNKNOWN_FRESHNESS_REASON_CODE, int(freshness.state == "unknown" and offered)),
        ):
            if isinstance(count, int) and count > 0:
                claims.append(
                    _CoverageClaim(
                        _FACT_BY_REASON_CODE[code],
                        "summary",
                        possible=everywhere,
                        count=count,
                        unattributed=_UNATTRIBUTED_VIOLATIONS[code],
                    )
                )

        # What gaps and reasons say, followed to the cells they are about.
        by_name: dict[tuple[str, str], set[int]] = {}
        for index, cell in enumerate(cells):
            by_name.setdefault(("cell_id", cell.cell_id), set()).add(index)
            for field_name in ("coverage_ids", "search_execution_ids"):
                for proof in getattr(cell, field_name):
                    by_name.setdefault((field_name, proof), set()).add(index)

        def resting_on(field_name: str, names: Iterable[str]) -> frozenset[int]:
            return frozenset(
                index for name in names for index in by_name.get((field_name, name), ())
            )

        def left_open(
            named: CoverageReason | DataGap, may_concern: Callable[[int], bool]
        ) -> list[frozenset[int]]:
            """Where proofs that no cell holds may belong: the cells silent about theirs."""
            return [
                frozenset(
                    index
                    for index, cell in enumerate(cells)
                    if not getattr(cell, field_name) and may_concern(index)
                )
                for field_name in ("coverage_ids", "search_execution_ids")
                if any(
                    (field_name, proof) not in by_name
                    for proof in getattr(named, field_name, ())
                )
            ]

        silent = frozenset(
            index
            for index, cell in enumerate(cells)
            if not cell.coverage_ids or not cell.search_execution_ids
        )
        # For each gap: the cells it is about, then for each thing it needs a cell for
        # those settled and those possible, and which of the possible are unlikely.
        scopes: dict[str, _GapScope] = {}

        def gap_scope(gap: DataGap) -> _GapScope:
            if gap.gap_id in scopes:
                return scopes[gap.gap_id]
            named = resting_on("coverage_ids", gap.coverage_ids) | resting_on(
                "search_execution_ids", gap.search_execution_ids
            )
            if gap.cell_id is not None:
                named |= resting_on("cell_id", (gap.cell_id,))
                scopes[gap.gap_id] = (named, [(named, named)], frozenset())
                return scopes[gap.gap_id]
            names_evidence = bool(gap.coverage_ids or gap.search_execution_ids)
            # Only a cell silent about some evidence can be in doubt about what is named.
            verdicts = {
                index: DataPlatformClient._gap_concerns_cell(gap, cells[index], surface, timezone)
                for index in (silent - named if names_evidence else everywhere)
            }
            named |= {index for index, verdict in verdicts.items() if verdict is True}
            possible = named | {i for i, verdict in verdicts.items() if verdict is None}
            scopes[gap.gap_id] = (
                named,
                [
                    # Each proof no cell holds, and then the place and time of them all.
                    *(
                        (named if named <= candidates else frozenset(), candidates)
                        for candidates in left_open(gap, possible.__contains__)
                    ),
                    (named, possible),
                ],
                frozenset(
                    index
                    for index in possible - named
                    if any(
                        getattr(gap, field_name) and getattr(cells[index], field_name)
                        for field_name in ("coverage_ids", "search_execution_ids")
                    )
                ),
            )
            return scopes[gap.gap_id]

        gap_facts: dict[str, dict[str, bool]] = {}
        for gap in blockers.values():
            aged = expired(stated_age(gap))  # A gap also dates the evidence it is about.
            facts = {
                _STALE: aged or gap.reason_code == _STALE_REASON_CODE or gap.gap_kind == "stale",
                _UNDATED: gap.reason_code == _UNKNOWN_FRESHNESS_REASON_CODE,
                # A gap that does not block leaves the evidence it describes standing.
                _WITHDRAWN: gap.blocking is True
                or gap.reason_code == _QUARANTINED_REASON_CODE
                or gap.gap_kind == "quarantined",
            }
            # For each fact the gap states, whether its age alone proves it.
            gap_facts[gap.gap_id] = {
                fact: aged and fact == _STALE for fact, stated in facts.items() if stated
            }

        # A reason means the same wherever it is published: one on a cell is about that
        # cell, and about others resting on what it names or making up its count.
        # Whatever the code, a severity that denies it explains "ready" says that some
        # cell cannot be used. An unsettled search only blocks if it says so.
        declared: list[tuple[int | None, CoverageReason, str, bool]] = [
            (
                carrier,
                reason,
                _FACT_BY_REASON_CODE.get(reason.code, _WITHDRAWN),
                reason.severity == "informational"
                if reason.code in _READY_REASON_CODES
                else reason.code in _REASON_CODES_OF_NO_CELL and reason.severity != "blocking",
            )
            for carrier, reason in (
                *((None, reason) for reason in surface.readiness_reasons),
                *((index, reason) for index, cell in enumerate(cells) for reason in cell.reasons),
            )
        ]

        # What is said of each piece of evidence, where, and of which cells silent on it.
        told_of: dict[
            tuple[str, str], list[tuple[str, dict[str, Any], frozenset[int]]]
        ] = {}
        said: list[tuple[str, CoverageReason | DataGap]] = [
            (fact, gap) for gap in blockers.values() for fact in gap_facts[gap.gap_id]
        ]
        for _, reason, fact, about_no_cell in declared:
            if not about_no_cell:
                said.append((fact, reason))
                said.extend((fact, blockers[name]) for name in reason.gap_ids if name in blockers)
        for fact, named_by in said:
            scope: dict[str, Any] = {}
            candidates = everywhere
            if isinstance(named_by, DataGap):
                if named_by.cell_id is not None:
                    continue
                scope = DataPlatformClient._place_and_time(named_by, surface, timezone)
                candidates = gap_scope(named_by)[1][-1][1]
            for field_name in ("coverage_ids", "search_execution_ids"):
                for proof in getattr(named_by, field_name, ()):
                    told_of.setdefault((field_name, proof), []).append(
                        (
                            fact,
                            scope,
                            frozenset(i for i in candidates if not getattr(cells[i], field_name)),
                        )
                    )

        places = [DataPlatformClient._place_and_time(cell, surface, timezone) for cell in cells]
        showing = {
            _STALE: frozenset(i for i in everywhere if cells[i].freshness_state == "stale"),
            _UNDATED: frozenset(i for i in everywhere if cells[i].freshness_state == "unknown"),
            _WITHDRAWN: frozenset(i for i in everywhere if cells[i].readiness != "ready"),
        }
        unsaid_by = {
            field_name: frozenset(i for i in everywhere if not getattr(cells[i], field_name))
            for field_name in ("coverage_ids", "search_execution_ids")
        }
        # The cells silent about each piece that do not show all that is said of it.
        unlike: dict[tuple[str, str], set[int]] = {
            named_proof: {
                index
                for fact, scope, unsaid in told
                for index in unsaid - showing[fact]
                if scope.items() <= places[index].items()
            }
            for named_proof, told in told_of.items()
        }

        def may_rest_on(named: CoverageReason | DataGap) -> frozenset[int]:
            """The silent cells that may rest on some evidence named, given all said of it."""
            return frozenset().union(
                *(
                    unsaid - unlike.get((field_name, proof), set())
                    for field_name, unsaid in unsaid_by.items()
                    for proof in getattr(named, field_name, ())
                )
            )

        doubtful: dict[str, frozenset[int]] = {}
        for gap in blockers.values():
            # The cells a gap leaves in doubt that cannot be relied on to bear it.
            named, abouts, unlikely = gap_scope(gap)
            in_doubt = abouts[-1][1] - named
            likely = in_doubt.intersection(*(showing[fact] for fact in gap_facts[gap.gap_id]))
            if gap.coverage_ids or gap.search_execution_ids:
                likely &= may_rest_on(gap)
            doubtful[gap.gap_id] = unlikely | (in_doubt - likely)

        for gap in blockers.values():
            claims.extend(
                _CoverageClaim(
                    fact,
                    "gap",
                    concerned=about,
                    possible=possible,
                    proven_by_age=proven,
                    contradicted="cells.readiness:contradicts_declared_gap",
                    unattributed="cells.readiness:unattributed_declared_gap",
                    scope=gap,
                    unlikely=doubtful[gap.gap_id],
                )
                for fact, proven in gap_facts[gap.gap_id].items()
                for about, possible in gap_scope(gap)[1]
            )

        for carrier, reason, fact, about_no_cell in declared:
            named = resting_on("coverage_ids", reason.coverage_ids)
            cited = [blockers[gap_id] for gap_id in reason.gap_ids if gap_id in blockers]
            for gap in cited:
                named |= gap_scope(gap)[0]
            if about_no_cell and reason.code in _READY_REASON_CODES:
                if reason.code != _WITHHELD_REASON_CODE:
                    continue
                concerned = named  # The proof it names was withheld, not the cell it is on.
            else:
                concerned = named if carrier is None else named | {carrier}
            count = max(reason.affected_cell_count, 1)
            if about_no_cell or reason.code == "no_coverage_evidence":
                count = 0
            elif reason.code in _REASON_CODES_OF_SOME_CELL | _REASON_CODES_OF_NO_CELL:
                count = 1
            open_to = left_open(reason, lambda index: True)
            if len(cited) < len(reason.gap_ids):
                open_to.append(everywhere)
            # A cell silent about its proofs may rest on one named, even one that another
            # cell holds, if it shows everything else that is said of that proof.
            unsaid = unsaid_by["coverage_ids"] if reason.coverage_ids else frozenset()
            unlikely = unsaid - may_rest_on(reason)
            likely = named | (unsaid - unlikely)
            if len(cited) < len(reason.gap_ids) or not (reason.coverage_ids or reason.gap_ids):
                likely = everywhere
            possible = likely | unsaid
            for gap in cited:
                # A cell is affected through a gap only if it shows what the gap says.
                for _, candidates in gap_scope(gap)[1]:
                    possible |= candidates
                    likely |= candidates - doubtful[gap.gap_id]
            # The cell it is on counts as affected unless it rests on other evidence.
            affected = named if carrier is None else named | (likely & {carrier})
            if about_no_cell:
                possible = concerned
            elif affected and count <= len(affected):
                possible = affected  # The count asks for no other cell.
            claim = _CoverageClaim(
                fact,
                "reason",
                concerned=concerned,
                possible=possible,
                count=count,
                contradicted="cells.readiness:contradicts_declared_reason",
                unattributed=_UNATTRIBUTED_VIOLATIONS.get(
                    reason.code, "cells.readiness:unattributed_declared_reason"
                ),
                unlikely=possible - likely,
            )
            claims.append(claim)
            if about_no_cell:
                continue
            # Each piece of evidence named needs a cell, not just the one that is easiest
            # to find, and so does each place and time of the gaps cited.
            claims.extend(
                replace(
                    claim,
                    concerned=frozenset(),
                    possible=candidates,
                    count=0,
                    unlikely=frozenset() if candidates == everywhere else unlikely,
                )
                for candidates in open_to
                if not (concerned and concerned <= candidates)
            )
            claims.extend(
                replace(
                    claim,
                    concerned=about,
                    possible=candidates,
                    # If no listed cell can be affected, an unlisted one at the gap is.
                    count=int(count > 0 and not possible),
                    scope=gap,
                    unlikely=doubtful[gap.gap_id],
                )
                for gap in cited
                for about, candidates in gap_scope(gap)[1]
            )
        for (field_name, proof), told in told_of.items():
            if (field_name, proof) in by_name:
                continue
            stale = [(scope, unsaid) for fact, scope, unsaid in told if fact == _STALE]
            undated = [(scope, unsaid) for fact, scope, unsaid in told if fact == _UNDATED]
            for (here, left), (there, right) in product(stale, undated):
                if left & right and (here.items() <= there.items() or there.items() <= here.items()):
                    # No cell is both, so whichever may rest on it cannot be on offer.
                    claims.append(
                        _CoverageClaim(
                            _WITHDRAWN,
                            "evidence",
                            concerned=left & right,
                            possible=left & right,
                            contradicted="cells.readiness:contradicts_disputed_evidence",
                        )
                    )
        # What a cell says about itself goes before what a gap naming it by ID says.
        known = [[own] for own in places]
        for gap in blockers.values():
            for index in by_name.get(("cell_id", gap.cell_id), ()) if gap.cell_id else ():
                told_here = DataPlatformClient._place_and_time(gap, surface, timezone)
                own = places[index]
                known[index].append({k: v for k, v in told_here.items() if k not in own})
        return claims, known

    @staticmethod
    def _coverage_claim_violations(surface: CoverageSurface, *, unpublished: int) -> list[str]:
        """Check that each claim of a surface is borne by cells that may bear it.

        One rule for every claim. The cells it is certainly about must bear it. If
        it may be about a cell that does not, another it may be about must: a
        listed one, or one of the ``unpublished`` cells the surface counts but does
        not list. Otherwise the cell on offer is the one meant, and no part of the
        surface can be used. All of them must find their cells at once, see
        :meth:`_claims_fit_cells`.
        """
        try:
            timezone = ZoneInfo(surface.store_timezone)
        except (KeyError, ValueError, OSError):
            return []  # Reported with the cells' periods.
        blockers, ambiguous = index_data_gaps(surface.blockers)
        if ambiguous:
            # What such a gap is about depends on which version is believed.
            return ["blockers:ambiguous_target"]
        surface_ready = surface.readiness == "ready"
        offered = frozenset(
            index
            for index, cell in enumerate(surface.cells)
            if surface_ready or cell.readiness == "ready"
        )
        bearers = {
            _STALE: frozenset(
                i for i, cell in enumerate(surface.cells) if cell.freshness_state == "stale"
            ),
            _UNDATED: frozenset(
                i for i, cell in enumerate(surface.cells) if cell.freshness_state == "unknown"
            ),
            _WITHDRAWN: frozenset(range(len(surface.cells))) - offered,
        }
        violations: list[str] = []
        claims, known = DataPlatformClient._coverage_claims(surface, blockers, timezone)
        counted = dict.fromkeys(bearers, 0)
        scoped: list[tuple[str, frozenset[int], dict[str, Any]]] = []
        in_question = False
        unattributed: list[str] = []
        stale_cells = set(bearers[_STALE])
        stated_stale_count = 0
        for claim in claims:
            possible = claim.possible - (claim.unlikely & bearers[claim.fact])
            bearing = possible & bearers[claim.fact]
            needed = claim.count
            if not (claim.concerned <= bearers[claim.fact]):
                violations.append(claim.contradicted)
            else:
                if claim.scope is not None and (
                    claim.count > 0 or (possible and claim.scope.cell_id is None)
                ):
                    scope = DataPlatformClient._place_and_time(claim.scope, surface, timezone)
                    scoped.append((claim.fact, bearing, scope))
                if bearing != possible:
                    doubted = (possible - bearing) & offered
                    in_question = in_question or (claim.scope is not None and bool(doubted))
                    needed = max(needed, 1)
                elif possible:
                    # No cell on offer is in question; the count alone must add up.
                    bearing = bearers[claim.fact]
                if needed > len(bearing):
                    unattributed.append(claim.unattributed)
                    if claim.scope is None:
                        counted[claim.fact] = max(counted[claim.fact], needed - len(bearing))
            if surface_ready and claim.told_by == "gap":
                violations.append("readiness:contradicts_declared_gap")

            expires_summary = claim.told_by == "summary" and claim.proven_by_age
            if claim.fact != _STALE or not (claim.concerned or needed or expires_summary):
                continue
            # Some cell of this surface is stale, so the summary may not deny it.
            stale_cells |= claim.concerned
            if claim.told_by == "reason":
                stated_stale_count = max(stated_stale_count, claim.count)
            if surface.freshness.state in ("fresh", "not_applicable"):
                violations.append(
                    "freshness.state:exceeds_sla"
                    if claim.proven_by_age
                    else "freshness.state:contradicts_stale_cells"
                )
            if surface_ready:
                violations.append("readiness:exceeds_sla")
            if claim.proven_by_age and claim.concerned & offered:
                violations.append("cells.readiness:exceeds_sla")
        if stale_cells and surface.freshness.state in ("fresh", "not_applicable"):
            violations.append("freshness.state:contradicts_stale_cells")
        if surface.freshness.stale_cell_count < max(len(stale_cells), stated_stale_count):
            violations.append("freshness.stale_cell_count:understates_stale_cells")

        if in_question or unattributed:
            if not in_question:
                # Gaps that no cell on offer can be about only need the cells they lack.
                scoped = [claim for claim in scoped if not claim[1]]
            if not DataPlatformClient._claims_fit_cells(scoped, known, counted, unpublished):
                violations.extend(unattributed or ["cells.readiness:unattributed_declared_gap"])
        return list(dict.fromkeys(violations))

    def validate_coverage_surface(
        self,
        surface: CoverageSurface,
        *,
        requested_surface_id: str | None = None,
    ) -> None:
        """Verify target identity, boolean types, blocker ownership/scope, and temporal cutoffs."""
        violations: list[str] = []

        if requested_surface_id is not None and surface.surface_id != requested_surface_id:
            violations.append("surface_id:query_mismatch")
        _validate_required_string(
            surface, "scope_principal_id", max_len=None, prefix="", violations=violations
        )
        violations.extend(self._coverage_cell_conflicts(surface))
        surface_readiness = getattr(surface.readiness, "value", surface.readiness)
        if not isinstance(surface_readiness, str) or surface_readiness not in _VALID_COVERAGE_SURFACE_READINESS:
            violations.append("readiness:enum")
        if surface_readiness == "ready":
            if any(reason.severity == "blocking" for reason in surface.readiness_reasons):
                violations.append("readiness:contradicts_blocking_reason")
            if any(reason.severity == "degrading" for reason in surface.readiness_reasons):
                violations.append("readiness:contradicts_degrading_reason")
            if any(blocker.blocking is True for blocker in surface.blockers):
                violations.append("readiness:contradicts_blocking_blocker")
            if any(reason.code not in _READY_REASON_CODES for reason in surface.readiness_reasons):
                violations.append("readiness:contradicts_reason_code")
            if any(
                getattr(surface.state_breakdown, name) != 0
                for name in _INCOMPLETE_COVERAGE_SURFACE_CELL_STATES
            ):
                violations.append("readiness:contradicts_state_breakdown")
            if any(
                getattr(surface.search_completeness, name) != 0
                for name in _INCOMPLETE_COVERAGE_SURFACE_CELL_STATES
            ):
                violations.append("readiness:contradicts_search_completeness")
        _validate_numeric_bounds(
            surface,
            {
                "h3_resolution": ("integer", 0.0, 15.0),
                "withheld_coverage_count": ("integer", 0.0, None),
            },
            prefix="surface",
            violations=violations,
            required_fields=("withheld_coverage_count",),
        )

        surface_generated_dt = _parse_iso_timestamp(surface.generated_at)
        if surface_generated_dt is None:
            violations.append("generated_at:format")
        surface_knowledge_dt: datetime | None = None
        if surface.knowledge_as_of is not None:
            surface_knowledge_dt = _parse_iso_timestamp(surface.knowledge_as_of)
            if surface_knowledge_dt is None:
                violations.append("knowledge_as_of:format")

        if surface.time_window is not None:
            tw_start = _parse_iso_timestamp(surface.time_window.window_start)
            tw_end = _parse_iso_timestamp(surface.time_window.window_end)
            if tw_start is None:
                violations.append("time_window.window_start:format")
            if tw_end is None:
                violations.append("time_window.window_end:format")
            if tw_start is not None and tw_end is not None and not _compare_ts(tw_start, tw_end):
                violations.append("time_window:inverted")

        freshness = surface.freshness
        freshness_state = getattr(freshness.state, "value", freshness.state)
        if not isinstance(freshness_state, str) or freshness_state not in _VALID_FRESHNESS_STATES:
            violations.append("freshness.state:enum")
        _validate_numeric_bounds(
            freshness,
            {
                "max_age_seconds": ("integer", 0.0, None),
                "sla_seconds": ("integer", 0.0, None),
                "stale_cell_count": ("integer", 0.0, None),
                "unknown_cell_count": ("integer", 0.0, None),
            },
            prefix="freshness",
            violations=violations,
            required_fields=("stale_cell_count", "unknown_cell_count"),
        )
        evaluated_dt = _parse_iso_timestamp(freshness.evaluated_at)
        if evaluated_dt is None:
            violations.append("freshness.evaluated_at:format")
        elif surface_generated_dt is not None and not _compare_ts(
            evaluated_dt, surface_generated_dt
        ):
            violations.append("freshness.evaluated_at:after_surface_generated_at")
        oldest_dt = (
            _parse_iso_timestamp(freshness.oldest_knowledge_as_of)
            if freshness.oldest_knowledge_as_of is not None
            else None
        )
        newest_dt = (
            _parse_iso_timestamp(freshness.newest_knowledge_as_of)
            if freshness.newest_knowledge_as_of is not None
            else None
        )
        if freshness.oldest_knowledge_as_of is not None and oldest_dt is None:
            violations.append("freshness.oldest_knowledge_as_of:format")
        if freshness.newest_knowledge_as_of is not None and newest_dt is None:
            violations.append("freshness.newest_knowledge_as_of:format")
        if oldest_dt is not None and newest_dt is not None and not _compare_ts(oldest_dt, newest_dt):
            violations.append("freshness.knowledge_window:inverted")
        if oldest_dt is not None:
            if surface_knowledge_dt is not None and not _compare_ts(oldest_dt, surface_knowledge_dt):
                violations.append("freshness.oldest_knowledge_as_of:after_surface_knowledge_as_of")
            if surface_generated_dt is not None and not _compare_ts(oldest_dt, surface_generated_dt):
                violations.append("freshness.oldest_knowledge_as_of:after_surface_generated_at")
            if evaluated_dt is not None and not _compare_ts(oldest_dt, evaluated_dt):
                violations.append("freshness.oldest_knowledge_as_of:after_evaluated_at")
        if newest_dt is not None:
            if surface_knowledge_dt is not None and not _compare_ts(newest_dt, surface_knowledge_dt):
                violations.append("freshness.newest_knowledge_as_of:after_surface_knowledge_as_of")
            if surface_generated_dt is not None and not _compare_ts(newest_dt, surface_generated_dt):
                violations.append("freshness.newest_knowledge_as_of:after_surface_generated_at")
            if evaluated_dt is not None and not _compare_ts(newest_dt, evaluated_dt):
                violations.append("freshness.newest_knowledge_as_of:after_evaluated_at")

        violations.extend(self._coverage_cell_place_violations(surface))

        for cell in surface.cells:
            _validate_bool_field(cell, "is_complete", prefix="cells.", violations=violations)
            _validate_bool_field(
                cell, "negative_evidence_valid", prefix="cells.", violations=violations
            )
            _validate_numeric_bounds(
                cell,
                {
                    "observed_count": ("integer", 0.0, None),
                    "expected_count": ("integer", 0.0, None),
                    "age_seconds": ("integer", 0.0, None),
                },
                prefix="cells",
                violations=violations,
                required_fields=("observed_count",),
            )
            cell_state = getattr(cell.state, "value", cell.state)
            cell_readiness = getattr(cell.readiness, "value", cell.readiness)
            cell_freshness = getattr(cell.freshness_state, "value", cell.freshness_state)
            if not isinstance(cell_state, str) or cell_state not in _VALID_COVERAGE_SURFACE_CELL_STATES:
                violations.append("cells.state:enum")
            if not isinstance(cell_readiness, str) or cell_readiness not in _VALID_COVERAGE_SURFACE_READINESS:
                violations.append("cells.readiness:enum")
            if not isinstance(cell_freshness, str) or cell_freshness not in _VALID_FRESHNESS_STATES:
                violations.append("cells.freshness_state:enum")

            cell_k_dt: datetime | None = None
            if cell.knowledge_as_of is not None:
                cell_k_dt = _parse_iso_timestamp(cell.knowledge_as_of)
                if cell_k_dt is None:
                    violations.append("cells.knowledge_as_of:format")
                else:
                    if surface_knowledge_dt is not None and not _compare_ts(
                        cell_k_dt, surface_knowledge_dt
                    ):
                        violations.append(
                            "cells.knowledge_as_of:after_surface_knowledge_as_of"
                        )
                    if surface_generated_dt is not None and not _compare_ts(
                        cell_k_dt, surface_generated_dt
                    ):
                        violations.append(
                            "cells.knowledge_as_of:after_surface_generated_at"
                        )
                    if evaluated_dt is not None and not _compare_ts(cell_k_dt, evaluated_dt):
                        violations.append("cells.knowledge_as_of:after_evaluated_at")
                    if oldest_dt is not None and not _compare_ts(oldest_dt, cell_k_dt):
                        violations.append(
                            "cells.knowledge_as_of:before_oldest_knowledge_as_of"
                        )
                    if newest_dt is not None and not _compare_ts(cell_k_dt, newest_dt):
                        violations.append(
                            "cells.knowledge_as_of:after_newest_knowledge_as_of"
                        )

            if cell.quarantine_reason is not None and not isinstance(cell.quarantine_reason, str):
                violations.append("cells.quarantine_reason:type")

            if cell_state == "empty":
                if (
                    isinstance(cell.observed_count, int)
                    and not isinstance(cell.observed_count, bool)
                    and cell.observed_count > 0
                ):
                    violations.append("cells.state:empty_with_observations")
                if cell.is_complete is True and cell.negative_evidence_valid is False:
                    violations.append("cells.is_complete:contradicts_negative_evidence")
                if cell.negative_evidence_valid is False and (
                    cell_readiness == "ready" or surface_readiness == "ready"
                ):
                    violations.append("cells.readiness:contradicts_unverified_empty")
            elif cell_state in _INCOMPLETE_COVERAGE_SURFACE_CELL_STATES:
                if cell.is_complete is True:
                    violations.append("cells.is_complete:contradicts_state")
                if cell.negative_evidence_valid is True:
                    violations.append("cells.negative_evidence_valid:contradicts_state")
            elif cell_state == "complete":
                if cell.is_complete is False:
                    violations.append("cells.is_complete:contradicts_state")
            if cell_readiness == "ready" and cell.is_complete is False:
                violations.append("cells.readiness:contradicts_incomplete_cell")
            if surface_readiness == "ready":
                if cell_readiness != "ready":
                    violations.append("readiness:contradicts_cell_readiness")
                if cell.is_complete is False:
                    violations.append("readiness:contradicts_incomplete_cell")

            if cell.time_window is not None:
                c_start = _parse_iso_timestamp(cell.time_window.window_start)
                c_end = _parse_iso_timestamp(cell.time_window.window_end)
                if c_start is None:
                    violations.append("cells.time_window.window_start:format")
                if c_end is None:
                    violations.append("cells.time_window.window_end:format")
                if c_start is not None and c_end is not None and not _compare_ts(c_start, c_end):
                    violations.append("cells.time_window:inverted")

        breakdown = surface.state_breakdown
        unpublished = 0
        for name in _COVERAGE_STATE_COUNT_FIELDS:
            unlisted = getattr(breakdown, name) - sum(cell.state == name for cell in surface.cells)
            if unlisted < 0:
                violations.append(f"state_breakdown.{name}:understates_published_cells")
            unpublished += max(unlisted, 0)
        violations.extend(self._coverage_claim_violations(surface, unpublished=unpublished))
        if surface_readiness == "ready":
            if freshness_state in ("stale", "unknown"):
                violations.append(f"freshness.state:{freshness_state}_when_ready")
            if (
                isinstance(freshness.stale_cell_count, int)
                and not isinstance(freshness.stale_cell_count, bool)
                and freshness.stale_cell_count > 0
            ):
                violations.append("freshness.stale_cell_count:nonzero_when_ready")
            if (
                isinstance(freshness.unknown_cell_count, int)
                and not isinstance(freshness.unknown_cell_count, bool)
                and freshness.unknown_cell_count > 0
            ):
                violations.append("freshness.unknown_cell_count:nonzero_when_ready")

        for blocker in surface.blockers:
            _validate_data_gap_item(
                blocker,
                prefix="blockers.",
                violations=violations,
                doc_generated_dt=surface_generated_dt,
                surface_knowledge_dt=surface_knowledge_dt,
                expected_surface_id=surface.surface_id,
                generated_cutoff_suffix="surface_generated_at",
            )

        if violations:
            raise DataPlatformValidationError(
                "CoverageSurface failed contract integrity validation",
                details={
                    "contract_id": "emgi.coverage-surface.v1",
                    "integrity_violations": violations,
                },
            )

    def validate_data_gap_document(self, doc: DataGapDocument) -> None:
        """Verify DataGapDocument timestamps, surface linkage, and child gap integrity."""
        violations: list[str] = []
        doc_generated_dt = _parse_iso_timestamp(doc.generated_at)
        if doc_generated_dt is None:
            violations.append("generated_at:format")
        expected_surface_id: str | None = None
        if doc.surface_id is not None:
            _validate_required_string(
                doc, "surface_id", max_len=200, prefix="", violations=violations
            )
            if isinstance(doc.surface_id, str) and doc.surface_id.strip():
                expected_surface_id = doc.surface_id.strip()
        for gap in doc.gaps:
            _validate_data_gap_item(
                gap,
                prefix="gaps.",
                violations=violations,
                doc_generated_dt=doc_generated_dt,
                expected_surface_id=expected_surface_id,
                generated_cutoff_suffix="generated_at",
            )
        if violations:
            raise DataPlatformValidationError(
                "DataGapDocument failed contract integrity validation",
                details={
                    "contract_id": "emgi.data-gap.v1",
                    "integrity_violations": violations,
                },
            )

    def validate_data_gap(self, gap: DataGap) -> None:
        """Verify standalone DataGap record timestamps, counts, and required strings."""
        violations: list[str] = []
        _validate_data_gap_item(
            gap,
            prefix="",
            violations=violations,
        )
        if violations:
            raise DataPlatformValidationError(
                "DataGap failed contract integrity validation",
                details={
                    "contract_id": "emgi.data-gap.v1",
                    "integrity_violations": violations,
                },
            )

    def validate_product_version_envelope(
        self,
        contract_id: str,
        raw: Mapping[str, Any],
        *,
        model_name: str | None = None,
        schema_model: str | None = None,
    ) -> None:
        """Validate a fetched product mapping against its pinned version envelope."""
        label = model_name or contract_id
        if not isinstance(raw, Mapping):
            raise DataPlatformValidationError(
                f"Failed to parse {label}",
                details={"contract_id": contract_id},
            )
        violations = self._version_envelope_violations(contract_id, raw, schema_model=schema_model)
        if violations:
            raise DataPlatformValidationError(
                f"{label} version envelope does not satisfy the pinned contract",
                details={
                    "contract_id": contract_id,
                    "version_envelope_violations": violations,
                },
            )

    def validate_declared_fields(self, contract_id: str, raw: Mapping[str, Any]) -> None:
        """Refuse a product document stating anything its pinned contract does not declare."""
        root, defs = self._pinned_product_schema(contract_id)
        violations = _undeclared_field_violations(
            root,
            defs,
            {key: value for key, value in raw.items() if key not in _TENANT_ENVELOPE_KEYS},
            unnamed=_PRODUCT_ITEM_COLLECTIONS.get(contract_id, frozenset()),
        )
        if violations:
            raise DataPlatformValidationError(
                f"{contract_id} failed contract integrity validation",
                details={"contract_id": contract_id, "integrity_violations": violations},
            )

    def _decode_product_document(
        self,
        contract_id: str,
        model: type[_ProductDocumentT],
        raw: Mapping[str, Any],
        *,
        preserve_missing_tenant: bool,
    ) -> _ProductDocumentT:
        """Decode a fetched product document after its version envelope holds."""
        self.validate_product_version_envelope(contract_id, raw, model_name=model.__name__)
        _, contract_defs = self._pinned_product_schema(contract_id)
        _validate_raw_product_structure(contract_id, raw, contract_defs=contract_defs)
        payload = self._preserve_missing_product_tenant(raw) if preserve_missing_tenant else raw
        try:
            doc = model.from_dict(payload)
        except Exception as err:
            raise DataPlatformValidationError(
                f"Failed to parse {model.__name__}",
                details={"contract_id": contract_id},
            ) from err
        _check_raw_tenant_integrity(contract_id, raw, doc)
        self.validate_declared_fields(contract_id, raw)
        self._validate_product_document(contract_id, doc)
        return doc

    @staticmethod
    def _covers_requested_period(
        doc: SiteMarketContextDocument | MarketCellProfileDocument | CatchmentProfileDocument,
        params: Mapping[str, Any],
    ) -> bool:
        """Whether a document is of the period asked for, where one was.

        A transport may ignore filters it does not implement. Decoding has
        already held every item and zone to the period of its document.
        """
        published = {
            "period_grain": str(getattr(doc.period_grain, "value", doc.period_grain)),
            "period_key": doc.period_key,
        }
        return all(params.get(name, value) == value for name, value in published.items())

    def _decode_foundation_document(
        self,
        contract_id: str,
        model: type[_FoundationDocumentT],
        raw: Mapping[str, Any],
    ) -> _FoundationDocumentT:
        """Decode a fetched foundation document after its version envelope holds."""
        if not isinstance(raw, Mapping):
            raise DataPlatformValidationError(
                f"Failed to parse {model.__name__}",
                details={"contract_id": contract_id},
            )
        violations = self._foundation_version_envelope_violations(contract_id, raw)
        if violations:
            raise DataPlatformValidationError(
                f"{model.__name__} version envelope does not satisfy the pinned contract",
                details={
                    "contract_id": contract_id,
                    "version_envelope_violations": violations,
                },
            )
        raw_struct_violations: list[str] = []
        _validate_raw_metadata(raw, prefix="", violations=raw_struct_violations)
        if contract_id == "oday.store-coverage.v1" and isinstance(raw.get("coverage"), Mapping):
            _validate_raw_metadata(
                raw["coverage"], prefix="coverage", violations=raw_struct_violations
            )
        if raw_struct_violations:
            raise DataPlatformValidationError(
                f"{model.__name__} failed contract integrity validation",
                details={
                    "contract_id": contract_id,
                    "integrity_violations": raw_struct_violations,
                },
            )
        try:
            doc = model.from_dict(raw)
        except Exception as err:
            raise DataPlatformValidationError(
                f"Failed to parse {model.__name__}",
                details={"contract_id": contract_id},
            ) from err
        _check_raw_tenant_integrity(contract_id, raw, doc)
        self._validate_foundation_document(contract_id, doc, raw=raw)
        return doc

    @staticmethod
    def _preserve_missing_product_tenant(raw: Mapping[str, Any]) -> dict[str, Any]:
        """Keep an omitted tenant envelope omitted through generated parsing.

        Some released product models use ``"default"`` as the generated
        dataclass default for their optional ``tenant_id`` field. Treating
        that code-generation fallback as a real owner would turn an
        unscoped payload into a cross-tenant decision instead of the required
        fail-closed missing-tenant decision.
        """
        payload = dict(raw)
        payload.setdefault("tenant_id", None)
        return payload

    @property
    def transport(self) -> DataPlatformTransport:
        return self._transport

    # -----------------------------------------------------------------------
    # Version & Diagnostics APIs
    # -----------------------------------------------------------------------

    def get_foundation_version(self) -> FoundationVersion:
        """Return the exact verified foundation release version."""
        try:
            return foundation_version()
        except FoundationClientError as err:
            raise DataPlatformIntegrityError(
                f"Foundation contract release verification failed: {err}"
            ) from err

    def get_product_version(self) -> ProductVersion:
        """Return the exact verified product release version."""
        try:
            return product_version()
        except ProductClientError as err:
            raise DataPlatformIntegrityError(
                f"Product contract release verification failed: {err}"
            ) from err

    def verify_integrity(self) -> dict[str, Any]:
        """Verify release integrity across both foundation and product clients."""
        try:
            foundation_report = verify_foundation_release()
            product_report = verify_product_release()
            return {
                "status": "healthy",
                "foundation": {
                    "compatible": foundation_report.compatible,
                    "release_id": foundation_report.release_id,
                    "semantic_version": foundation_report.semantic_version,
                    "contracts_checked": len(foundation_report.checked_contracts),
                },
                "product": {
                    "compatible": product_report.compatible,
                    "release_id": product_report.release_id,
                    "semantic_version": product_report.semantic_version,
                    "contracts_checked": len(product_report.checked_contracts),
                },
            }
        except Exception as err:
            raise DataPlatformIntegrityError(f"Integrity check failed: {err}") from err

    def get_diagnostics(self) -> dict[str, Any]:
        """Return runtime diagnostics for all pinned data contracts."""
        return {
            "foundation": foundation_diagnostics(),
            "product": product_diagnostics(),
        }

    # -----------------------------------------------------------------------
    # Product Contracts: Site Market Context (emgi.site-market-context.v1)
    # -----------------------------------------------------------------------

    def get_site_market_context_document(
        self,
        document_id: str | None = None,
        *,
        site_id: str | None = None,
        period_grain: PeriodGrain | str | None = None,
        period_key: str | None = None,
        tenant_id: str | None = None,
    ) -> SiteMarketContextDocument:
        """Fetch and parse a complete SiteMarketContextDocument."""
        params: dict[str, Any] = {}
        if site_id:
            params["site_id"] = site_id
        if period_grain is not None:
            params["period_grain"] = str(
                period_grain.value if isinstance(period_grain, PeriodGrain) else period_grain
            )
        if period_key is not None:
            params["period_key"] = period_key
        if tenant_id:
            params["tenant_id"] = tenant_id

        raw = self._transport.fetch_document(
            "emgi.site-market-context.v1",
            document_id=document_id,
            params=params,
        )
        doc = (
            None
            if raw is None
            else self._decode_product_document(
                "emgi.site-market-context.v1", SiteMarketContextDocument, raw, preserve_missing_tenant=True
            )
        )
        if doc is None or not self._covers_requested_period(doc, params):
            raise DataPlatformDocumentNotFoundError(
                f"SiteMarketContextDocument not found (document_id={document_id}, site_id={site_id}, period_grain={period_grain}, period_key={period_key})",
                details={
                    "document_id": document_id,
                    "site_id": site_id,
                    "period_grain": str(period_grain),
                    "period_key": period_key,
                    "tenant_id": tenant_id,
                },
            )
        return doc

    def get_site_market_context(
        self,
        site_id: str,
        *,
        period_grain: PeriodGrain | str = PeriodGrain.MONTHLY,
        period_key: str | None = None,
        tenant_id: str | None = None,
    ) -> SiteMarketContext:
        """Retrieve a specific SiteMarketContext object by site_id, matching period_grain and period_key."""
        normalized_grain = (
            PeriodGrain(period_grain) if isinstance(period_grain, str) else period_grain
        )
        doc = self.get_site_market_context_document(
            site_id=site_id,
            period_grain=normalized_grain,
            period_key=period_key,
            tenant_id=tenant_id,
        )
        ctx = select_matching_site_market_context(
            doc.contexts,
            site_id=site_id,
            period_grain=normalized_grain,
            period_key=period_key,
        )
        if ctx is not None:
            return ctx

        raise DataPlatformDocumentNotFoundError(
            f"SiteMarketContext not found for site_id={site_id}, period_grain={normalized_grain.value}, period_key={period_key}",
            details={
                "site_id": site_id,
                "period_grain": normalized_grain.value,
                "period_key": period_key,
                "tenant_id": tenant_id,
            },
        )

    # -----------------------------------------------------------------------
    # Product Contracts: Market Cell Profile (emgi.market-cell-profile.v1)
    # -----------------------------------------------------------------------

    def get_market_cell_profile_document(
        self,
        document_id: str | None = None,
        *,
        cell_id: str | None = None,
        period_grain: PeriodGrain | str | None = None,
        period_key: str | None = None,
        tenant_id: str | None = None,
    ) -> MarketCellProfileDocument:
        """Fetch and parse a complete MarketCellProfileDocument."""
        params: dict[str, Any] = {}
        if cell_id:
            params["cell_id"] = cell_id
        if period_grain is not None:
            params["period_grain"] = str(
                period_grain.value if isinstance(period_grain, PeriodGrain) else period_grain
            )
        if period_key is not None:
            params["period_key"] = period_key
        if tenant_id:
            params["tenant_id"] = tenant_id

        raw = self._transport.fetch_document(
            "emgi.market-cell-profile.v1",
            document_id=document_id,
            params=params,
        )
        doc = (
            None
            if raw is None
            else self._decode_product_document(
                "emgi.market-cell-profile.v1", MarketCellProfileDocument, raw, preserve_missing_tenant=True
            )
        )
        if doc is None or not self._covers_requested_period(doc, params):
            raise DataPlatformDocumentNotFoundError(
                f"MarketCellProfileDocument not found (document_id={document_id}, cell_id={cell_id}, period_grain={period_grain}, period_key={period_key})",
                details={
                    "document_id": document_id,
                    "cell_id": cell_id,
                    "period_grain": str(period_grain),
                    "period_key": period_key,
                    "tenant_id": tenant_id,
                },
            )
        return doc

    def get_market_cell_profile(
        self,
        cell_id: str,
        *,
        period_grain: PeriodGrain | str = PeriodGrain.MONTHLY,
        period_key: str | None = None,
        tenant_id: str | None = None,
    ) -> MarketCellProfile:
        """Retrieve a specific MarketCellProfile object by cell_id, matching period_grain and period_key."""
        normalized_grain = (
            PeriodGrain(period_grain) if isinstance(period_grain, str) else period_grain
        )
        doc = self.get_market_cell_profile_document(
            cell_id=cell_id,
            period_grain=normalized_grain,
            period_key=period_key,
            tenant_id=tenant_id,
        )
        cell = select_matching_market_cell_profile(
            doc.cells,
            cell_id=cell_id,
            period_grain=normalized_grain,
            period_key=period_key,
        )
        if cell is not None:
            return cell

        raise DataPlatformDocumentNotFoundError(
            f"MarketCellProfile not found for cell_id={cell_id}, period_grain={normalized_grain.value}, period_key={period_key}",
            details={
                "cell_id": cell_id,
                "period_grain": normalized_grain.value,
                "period_key": period_key,
                "tenant_id": tenant_id,
            },
        )

    # -----------------------------------------------------------------------
    # Product Contracts: Catchment Profile (emgi.catchment-profile.v1)
    # -----------------------------------------------------------------------

    def get_catchment_profile_document(
        self,
        document_id: str | None = None,
        *,
        catchment_id: str | None = None,
        period_grain: PeriodGrain | str | None = None,
        period_key: str | None = None,
        tenant_id: str | None = None,
    ) -> CatchmentProfileDocument:
        """Fetch and parse a complete CatchmentProfileDocument."""
        params: dict[str, Any] = {}
        if catchment_id:
            params["catchment_id"] = catchment_id
        if period_grain is not None:
            params["period_grain"] = str(
                period_grain.value if isinstance(period_grain, PeriodGrain) else period_grain
            )
        if period_key is not None:
            params["period_key"] = period_key
        if tenant_id:
            params["tenant_id"] = tenant_id

        raw = self._transport.fetch_document(
            "emgi.catchment-profile.v1",
            document_id=document_id,
            params=params,
        )
        doc = (
            None
            if raw is None
            else self._decode_product_document(
                "emgi.catchment-profile.v1", CatchmentProfileDocument, raw, preserve_missing_tenant=True
            )
        )
        if doc is None or not self._covers_requested_period(doc, params):
            raise DataPlatformDocumentNotFoundError(
                f"CatchmentProfileDocument not found (document_id={document_id}, catchment_id={catchment_id}, period_grain={period_grain}, period_key={period_key})",
                details={
                    "document_id": document_id,
                    "catchment_id": catchment_id,
                    "period_grain": str(period_grain),
                    "period_key": period_key,
                    "tenant_id": tenant_id,
                },
            )
        return doc

    def get_catchment_profile(
        self,
        catchment_id: str,
        *,
        period_grain: PeriodGrain | str = PeriodGrain.MONTHLY,
        period_key: str | None = None,
        tenant_id: str | None = None,
    ) -> CatchmentProfile:
        """Retrieve a specific CatchmentProfile object by catchment_id, matching period_grain and period_key."""
        normalized_grain = (
            PeriodGrain(period_grain) if isinstance(period_grain, str) else period_grain
        )
        doc = self.get_catchment_profile_document(
            catchment_id=catchment_id,
            period_grain=normalized_grain,
            period_key=period_key,
            tenant_id=tenant_id,
        )
        prof = select_matching_catchment_profile(
            doc.profiles,
            catchment_id=catchment_id,
            period_grain=normalized_grain,
            period_key=period_key,
        )
        if prof is not None:
            return prof

        raise DataPlatformDocumentNotFoundError(
            f"CatchmentProfile not found for catchment_id={catchment_id}, period_grain={normalized_grain.value}, period_key={period_key}",
            details={
                "catchment_id": catchment_id,
                "period_grain": normalized_grain.value,
                "period_key": period_key,
                "tenant_id": tenant_id,
            },
        )

    # -----------------------------------------------------------------------
    # Product Contracts: Property Observation (emgi.property-observation.v1)
    # -----------------------------------------------------------------------

    def get_property_observation_document(
        self,
        document_id: str | None = None,
        *,
        property_id: str | None = None,
        listing_id: str | None = None,
        tenant_id: str | None = None,
        document_check: Callable[[PropertyObservationDocument], None] | None = None,
    ) -> PropertyObservationDocument:
        """Read one document with each listing's status settled across related documents.

        ``document_check`` (the caller's authorization hook) receives the document
        itself first, then every related document, before any content is used.
        """
        check = document_check or (lambda _doc: None)
        doc = self._fetch_property_observation_document(
            document_id, property_id=property_id, listing_id=listing_id, tenant_id=tenant_id
        )
        check(doc)
        if listing_id is not None and document_id is None:
            doc, _ = self._select_listing(
                doc, listing_id=listing_id, property_id=property_id, tenant_id=tenant_id, check=check
            )
        elif property_id is not None and document_id is None:
            doc, _ = self._property_document(
                self._related_property_observation_documents(
                    doc, property_id=property_id, tenant_id=tenant_id, document_check=check
                ),
                property_id,
            )
        return self._settle_document_listings(
            doc,
            listing_id=listing_id,
            property_id=property_id,
            tenant_id=tenant_id,
            document_check=check,
        )

    def _settle_document_listings(
        self,
        doc: PropertyObservationDocument,
        *,
        tenant_id: str | None,
        document_check: Callable[[PropertyObservationDocument], None],
        listing_id: str | None = None,
        property_id: str | None = None,
        resolved: PropertyListingObservation | None = None,
    ) -> PropertyObservationDocument:
        """Give each listing in the document its status across related documents.

        A listing the caller asked for by identity is refused when a related
        document withdraws or contradicts it. Any other listing (including all of
        them when reading by ``document_id``) stays readable as history, carrying
        the withdrawn status or a conflict marker that intake refuses. A listing
        the caller already ``resolved`` is used as is.
        """
        settled: list[PropertyListingObservation] = []
        for obs in doc.listing_observations:
            if resolved is not None and obs.listing_obs_id == resolved.listing_obs_id:
                settled.append(resolved)
                continue
            requested = (
                (property_id is not None or listing_id is not None)
                and _names_listing(
                    _listing_identity(obs), listing_id=listing_id, property_id=property_id
                )
            )
            try:
                own_status = resolve_effective_listing_status(
                    obs,
                    select_matching_status_history(
                        doc.status_histories, listing_obs=obs, target_prop_id=obs.property_id
                    ),
                )
                settled_obs = self._listing_evidence(
                    doc, obs, tenant_id=tenant_id, check=document_check
                ).listing_observation
            except DataPlatformTenantConflictError:
                raise
            except DataPlatformValidationError as err:
                if requested:
                    raise
                conflicts = list(
                    err.details.get("integrity_violations") or ["document:related_document_invalid"]
                )
                settled.append(
                    replace(
                        obs, metadata={**obs.metadata, LISTING_EVIDENCE_CONFLICTS_KEY: conflicts}
                    )
                )
                continue
            assert settled_obs is not None
            if (
                requested
                and own_status not in WITHDRAWN_LISTING_STATUSES
                and settled_obs.listing_status in WITHDRAWN_LISTING_STATUSES
            ):
                raise DataPlatformValidationError(
                    "Listing observation is withdrawn by a related document",
                    details={
                        "contract_id": "emgi.property-observation.v1",
                        "listing_obs_id": obs.listing_obs_id,
                        "integrity_violations": ["listing_status:withdrawn_in_related_document"],
                    },
                )
            settled.append(settled_obs)
        return replace(
            doc,
            listing_observations=settled,
            properties=[with_document_tenant(prop, doc) for prop in doc.properties],
        )

    def _fetch_property_observation_document(
        self,
        document_id: str | None = None,
        *,
        property_id: str | None = None,
        listing_id: str | None = None,
        source_listing_id: str | None = None,
        tenant_id: str | None = None,
    ) -> PropertyObservationDocument:
        """Fetch and decode one document exactly as published."""
        params: dict[str, Any] = {}
        if property_id:
            params["property_id"] = property_id
        if listing_id:
            params["listing_id"] = listing_id
        if source_listing_id:
            params["source_listing_id"] = source_listing_id
        if tenant_id:
            params["tenant_id"] = tenant_id

        raw = self._transport.fetch_document(
            "emgi.property-observation.v1",
            document_id=document_id,
            params=params,
        )
        if raw is None:
            raise DataPlatformDocumentNotFoundError(
                f"PropertyObservationDocument not found (document_id={document_id}, property_id={property_id}, listing_id={listing_id}, source_listing_id={source_listing_id})",
                details={
                    "document_id": document_id,
                    "property_id": property_id,
                    "listing_id": listing_id,
                    "source_listing_id": source_listing_id,
                    "tenant_id": tenant_id,
                },
            )
        return self._decode_product_document(
            "emgi.property-observation.v1",
            PropertyObservationDocument,
            raw,
            preserve_missing_tenant=False,
        )

    def get_property_entity(
        self,
        property_id: str,
        *,
        tenant_id: str | None = None,
        document_check: Callable[[PropertyObservationDocument], None] | None = None,
        accept: Callable[..., None] | None = None,
    ) -> PropertyEntity:
        """Retrieve a PropertyEntity on which every document publishing it agrees.

        ``accept`` (the caller's audit hook) receives the documents publishing it.
        """
        check = document_check or (lambda _doc: None)
        seed = self._fetch_property_observation_document(
            property_id=property_id, tenant_id=tenant_id
        )
        check(seed)
        prop, publishers = self._property_entity_documents(
            self._related_property_observation_documents(
                seed, property_id=property_id, tenant_id=tenant_id, document_check=check
            ),
            property_id,
        )
        if prop is None:
            raise self._property_not_found(property_id)
        if accept is not None:
            accept(*publishers)
        return with_document_tenant(prop, publishers[0])

    def get_listing_observation(
        self, listing_id: str, *, tenant_id: str | None = None
    ) -> PropertyListingObservation:
        """Retrieve a specific PropertyListingObservation by listing_obs_id or source_listing_id."""
        evidence = self.resolve_property_listing_evidence(
            listing_id=listing_id, tenant_id=tenant_id
        )
        assert evidence.listing_observation is not None
        return evidence.listing_observation

    def _related_property_observation_documents(
        self,
        anchor: PropertyObservationDocument,
        *,
        tenant_id: str | None,
        document_check: Callable[[PropertyObservationDocument], None],
        listing_id: str | None = None,
        source_listing_id: str | None = None,
        property_id: str | None = None,
    ) -> list[PropertyObservationDocument]:
        """Decode and check every published document naming the identity, ``anchor`` first."""
        contract_id = "emgi.property-observation.v1"
        # Unscoped callers must not combine the anchor with another tenant's documents.
        tenant_id = tenant_id or next(
            iter(sorted(extract_authoritative_envelope_tenants(anchor))), None
        )
        params = {
            key: value
            for key, value in (
                ("listing_id", listing_id),
                ("source_listing_id", source_listing_id),
                ("property_id", property_id),
                ("tenant_id", tenant_id),
            )
            if value is not None
        }
        related: list[PropertyObservationDocument] = []
        anchor_listed = False
        for raw in self._transport.query_records(contract_id, filter_params=params):
            # A transport may ignore filters it does not implement.
            if isinstance(raw, Mapping) and not _property_observation_mentions(raw, params):
                continue
            doc = self._decode_product_document(
                contract_id, PropertyObservationDocument, raw, preserve_missing_tenant=False
            )
            if doc == anchor:
                anchor_listed = True
                continue
            document_check(doc)
            if doc not in related:
                related.append(doc)
        if not anchor_listed:
            # Without a complete listing, a withdrawal could exist unseen.
            raise _property_observation_error(
                "Transport did not enumerate the documents related to this observation",
                ["document:related_documents_unavailable"],
            )
        tenants = set().union(
            *(extract_authoritative_envelope_tenants(doc) for doc in (anchor, *related))
        )
        if len(tenants) > 1:
            raise DataPlatformTenantConflictError(
                "Related property observation documents belong to different tenants",
                details={
                    "contract_id": contract_id,
                    "reason": "conflicting_tenant_envelope",
                    "integrity_violations": ["tenant_id:conflict"],
                },
            )
        return [anchor, *related]

    def resolve_property_listing_evidence(
        self,
        *,
        listing_id: str | None = None,
        source_listing_id: str | None = None,
        property_id: str | None = None,
        tenant_id: str | None = None,
        document_check: Callable[[PropertyObservationDocument], None] | None = None,
    ) -> PropertyListingEvidence:
        """Resolve one listing/property and its status across all related documents.

        Every document read is fully validated and passed to ``document_check``
        (the caller's authorization hook) before its content is used. Ambiguous
        identities, conflicting histories and evidence newer than the selected
        observation are rejected whichever identity the caller supplied.
        """
        check = document_check or (lambda _doc: None)
        evidence = self._resolve_related_listing_evidence(
            listing_id=listing_id,
            source_listing_id=source_listing_id,
            property_id=property_id,
            tenant_id=tenant_id,
            check=check,
        )
        documents = tuple(
            self._settle_document_listings(
                doc,
                tenant_id=tenant_id,
                document_check=check,
                resolved=evidence.listing_observation,
            )
            for doc in evidence.documents
        )
        return replace(evidence, observation_document=documents[0], documents=documents)

    def _select_listing(
        self,
        seed: PropertyObservationDocument,
        *,
        tenant_id: str | None,
        check: Callable[[PropertyObservationDocument], None],
        listing_id: str | None = None,
        source_listing_id: str | None = None,
        property_id: str | None = None,
    ) -> tuple[PropertyObservationDocument, PropertyListingObservation]:
        """Find the one listing meeting every given condition, wherever it is published.

        ``seed`` only proves that the identity exists: which document a transport
        returned first must not decide which listing was meant.
        """
        named = self._related_property_observation_documents(
            seed,
            listing_id=listing_id,
            source_listing_id=source_listing_id if listing_id is None else None,
            tenant_id=tenant_id,
            document_check=check,
        )
        owners = [
            (doc, obs)
            for doc in named
            if (
                obs := select_matching_listing_observation(
                    doc.listing_observations,
                    listing_id=listing_id,
                    source_listing_id=source_listing_id,
                    property_id=property_id,
                )
            )
            is not None
        ]
        if not owners:
            raise DataPlatformDocumentNotFoundError(
                f"PropertyListingObservation not found for listing_id={listing_id or source_listing_id}",
                details={
                    "listing_id": listing_id,
                    "source_listing_id": source_listing_id,
                    "property_id": property_id,
                    "tenant_id": tenant_id,
                },
            )
        if len(owners) > 1:
            raise _property_observation_error(
                "PropertyListingObservation target match is ambiguous",
                ["listing_observations:ambiguous_target"],
            )
        return owners[0]

    def _resolve_related_listing_evidence(
        self,
        *,
        listing_id: str | None,
        source_listing_id: str | None,
        property_id: str | None,
        tenant_id: str | None,
        check: Callable[[PropertyObservationDocument], None],
    ) -> PropertyListingEvidence:
        """Resolve one listing or property; the returned documents are still as published."""
        seed = self._fetch_property_observation_document(
            listing_id=listing_id,
            source_listing_id=source_listing_id,
            property_id=property_id,
            tenant_id=tenant_id,
        )
        check(seed)
        if listing_id is not None or source_listing_id is not None:
            anchor, observation = self._select_listing(
                seed,
                listing_id=listing_id,
                source_listing_id=source_listing_id,
                property_id=property_id,
                tenant_id=tenant_id,
                check=check,
            )
            return self._listing_evidence(anchor, observation, tenant_id=tenant_id, check=check)
        if property_id is not None:
            return self._property_evidence(seed, property_id, tenant_id=tenant_id, check=check)
        lone = select_matching_listing_observation(seed.listing_observations)
        if lone is not None:
            return self._listing_evidence(seed, lone, tenant_id=tenant_id, check=check)
        entity = select_matching_property_entity(seed.properties, allow_singleton_fallback=True)
        return PropertyListingEvidence(
            observation_document=seed,
            documents=(seed,),
            property_entity=entity and with_document_tenant(entity, seed),
            status_history=select_matching_status_history(
                seed.status_histories, listing_obs=None, target_prop_id=None
            ),
        )

    def _property_evidence(
        self,
        seed: PropertyObservationDocument,
        property_id: str,
        *,
        tenant_id: str | None,
        check: Callable[[PropertyObservationDocument], None],
    ) -> PropertyListingEvidence:
        """Resolve a property through its only listing, or on its own if there is no such one.

        Every listing at the property is judged exactly as if it had been asked
        for by name, so a second listing cannot let the first one's conflicts pass.
        """
        at_property = self._related_property_observation_documents(
            seed, property_id=property_id, tenant_id=tenant_id, document_check=check
        )
        owners = [
            (doc, obs)
            for doc in at_property
            for obs in doc.listing_observations
            if obs.property_id == property_id
        ]
        listings = [
            self._listing_evidence(doc, obs, tenant_id=tenant_id, check=check)
            for doc, obs in owners
        ]
        if len(listings) == 1:
            return listings[0]

        # No single listing can be attributed to the property; only the property
        # itself (and a lone history, if any) is evidence.
        anchor, entity = self._property_document(at_property, property_id)
        history = select_matching_status_history(
            [hist for doc in at_property for hist in doc.status_histories],
            listing_obs=None,
            target_prop_id=property_id,
        )
        documents = [anchor]
        if history is not None:
            documents += [
                doc
                for doc in at_property
                if doc is not anchor and history in doc.status_histories
            ]
            violations = self._related_cutoff_violations(
                documents, property_id=property_id, listing_obs_id=history.listing_obs_id
            )
            if violations:
                if all(obs.listing_obs_id != history.listing_obs_id for _, obs in owners):
                    raise _property_observation_error(_CUTOFF_MESSAGE, violations)
                # It is sound for its own, later published listing (judged above),
                # but this document did not know it yet.
                history, documents = None, [anchor]
        return PropertyListingEvidence(
            observation_document=anchor,
            documents=tuple(documents),
            property_entity=with_document_tenant(entity, anchor),
            status_history=history,
            withdrawn_listings=withdrawn_listings(
                (found.listing_observation for found in listings if found.listing_observation),
                (
                    hist
                    for doc in at_property
                    for hist in doc.status_histories
                    if hist.property_id == property_id
                ),
            ),
        )

    @staticmethod
    def _property_not_found(property_id: str) -> DataPlatformDocumentNotFoundError:
        return DataPlatformDocumentNotFoundError(
            f"PropertyEntity not found for property_id={property_id}",
            details={"property_id": property_id},
        )

    def _property_document(
        self, docs: Sequence[PropertyObservationDocument], property_id: str
    ) -> tuple[PropertyObservationDocument, PropertyEntity]:
        """The one document publishing a property, whichever the transport returned first.

        Its timestamps bound everything read with the property, so no order may
        choose between several of them even if they agree on the property.
        """
        entity, publishers = self._property_entity_documents(docs, property_id)
        if entity is None:
            raise self._property_not_found(property_id)
        if len(publishers) > 1:
            raise _property_observation_error(
                "PropertyEntity is published by several documents",
                ["properties:ambiguous_target", "document:ambiguous_target"],
            )
        return publishers[0], entity

    @staticmethod
    def _property_entity_documents(
        docs: Sequence[PropertyObservationDocument], property_id: str
    ) -> tuple[PropertyEntity | None, list[PropertyObservationDocument]]:
        """The property as published in ``docs`` and who publishes it, rejecting two versions."""
        publishers = [
            (doc, entity)
            for doc in docs
            if (entity := select_matching_property_entity(doc.properties, property_id=property_id))
            is not None
        ]
        if any(entity != publishers[0][1] for _, entity in publishers):
            raise _property_observation_error(
                "PropertyEntity target match is ambiguous", ["properties:ambiguous_target"]
            )
        return (publishers[0][1] if publishers else None), [doc for doc, _ in publishers]

    @staticmethod
    def _related_cutoff_violations(
        docs: Sequence[PropertyObservationDocument], *, property_id: str, listing_obs_id: str
    ) -> list[str]:
        """Find evidence in ``docs[1:]`` that ``docs[0]`` could not have known yet.

        Those documents were only validated against their own timestamps; they
        must not bring later knowledge into this observation.
        """
        cutoffs = extract_property_observation_cutoffs(docs[0])
        violations: list[str] = []
        for doc in docs[1:]:
            for prop in doc.properties:
                if prop.property_id == property_id:
                    validate_property_entity_cutoffs(prop, cutoffs=cutoffs, violations=violations)
            for hist in doc.status_histories:
                if hist.listing_obs_id == listing_obs_id:
                    validate_status_history_cutoffs(hist, cutoffs=cutoffs, violations=violations)
            knowledge_dt = _parse_iso_timestamp(doc.knowledge_as_of)
            if knowledge_dt is not None:
                violations.extend(
                    f"knowledge_as_of:after_{label}"
                    for label, cutoff_dt in cutoffs
                    if not _compare_ts(knowledge_dt, cutoff_dt)
                )
        return violations

    def _listing_evidence(
        self,
        anchor: PropertyObservationDocument,
        observation: PropertyListingObservation,
        *,
        tenant_id: str | None,
        check: Callable[[PropertyObservationDocument], None],
    ) -> PropertyListingEvidence:
        """Judge one listing published in ``anchor`` against every related document."""
        target_property = observation.property_id
        related = self._related_property_observation_documents(
            anchor,
            listing_id=observation.listing_obs_id,
            tenant_id=tenant_id,
            document_check=check,
        )
        if (
            sum(
                obs.listing_obs_id == observation.listing_obs_id
                for doc in related
                for obs in doc.listing_observations
            )
            > 1
        ):
            raise _property_observation_error(
                "PropertyListingObservation target match is ambiguous",
                ["listing_observations:ambiguous_target"],
            )

        evidence_docs = [anchor]
        histories = []
        for doc in related:
            matched = [
                hist
                for hist in doc.status_histories
                if hist.listing_obs_id == observation.listing_obs_id
            ]
            if any(hist.property_id != target_property for hist in matched):
                raise _property_observation_error(
                    "ListingStatusHistory names a different property than the observation",
                    ["status_histories.property_id:mismatch"],
                )
            histories.extend(matched)
            if matched and doc is not anchor:
                evidence_docs.append(doc)

        # A property conflict counts wherever it is published, including in
        # documents that say nothing about this listing.
        entity, property_docs = self._property_entity_documents(
            self._related_property_observation_documents(
                anchor, property_id=target_property, tenant_id=tenant_id, document_check=check
            ),
            target_property,
        )
        if property_docs and anchor not in property_docs:
            if len(property_docs) > 1:
                raise _property_observation_error(
                    "PropertyEntity is published by several documents",
                    ["properties:ambiguous_target", "document:ambiguous_target"],
                )
            if property_docs[0] not in evidence_docs:
                evidence_docs.append(property_docs[0])

        violations = self._related_cutoff_violations(
            evidence_docs, property_id=target_property, listing_obs_id=observation.listing_obs_id
        )
        if violations:
            raise _property_observation_error(_CUTOFF_MESSAGE, violations)

        status_history = select_matching_status_history(
            histories, listing_obs=observation, target_prop_id=target_property
        )
        effective_status = resolve_effective_listing_status(observation, status_history)
        if effective_status != observation.listing_status:
            observation = replace(observation, listing_status=effective_status)
        return PropertyListingEvidence(
            observation_document=anchor,
            documents=tuple(evidence_docs),
            listing_observation=with_document_tenant(observation, anchor),
            property_entity=entity and with_document_tenant(entity, property_docs[0]),
            status_history=status_history,
        )

    # -----------------------------------------------------------------------
    # Foundation Contracts: Platform Foundation & Store Reference
    # -----------------------------------------------------------------------

    def get_platform_foundation_config(self) -> EMGIPlatformFoundationConfig:
        """Fetch and parse EMGI Platform Foundation Config."""
        raw = self._transport.fetch_document("emgi.platform-foundation.v1")
        if raw is None:
            raise DataPlatformDocumentNotFoundError(
                "EMGIPlatformFoundationConfig document not found"
            )
        return self._decode_foundation_document(
            "emgi.platform-foundation.v1", EMGIPlatformFoundationConfig, raw
        )

    @staticmethod
    def _verify_store_scope(
        contract_id: str,
        doc: Any,
        *,
        store_id: str,
        date_key: str | None = None,
    ) -> None:
        violations: list[str] = []
        if getattr(doc, "store_id", None) != store_id:
            violations.append("store_id:query_mismatch")
        if date_key is not None and getattr(doc, "business_date", None) != date_key:
            violations.append("business_date:query_mismatch")
        if violations:
            raise DataPlatformValidationError(
                f"{type(doc).__name__} scope does not match requested key",
                details={
                    "contract_id": contract_id,
                    "integrity_violations": violations,
                },
            )

    def get_store_reference(self, store_id: str) -> StoreReference:
        """Retrieve StoreReference for a store_id."""
        raw = self._transport.fetch_document(
            "oday.store-reference.v1", document_id=store_id, params={"store_id": store_id}
        )
        if raw is None:
            raise DataPlatformDocumentNotFoundError(
                f"StoreReference not found for store_id={store_id}",
                details={"store_id": store_id},
            )
        doc = self._decode_foundation_document("oday.store-reference.v1", StoreReference, raw)
        self._verify_store_scope("oday.store-reference.v1", doc, store_id=store_id)
        return doc

    def get_store_day_coverage(self, store_id: str, date_key: str) -> StoreDayCoverage:
        """Retrieve StoreDayCoverage for (store_id, date_key)."""
        doc_id = f"{store_id}:{date_key}"
        raw = self._transport.fetch_document(
            "oday.store-coverage.v1",
            document_id=doc_id,
            params={"store_id": store_id, "date_key": date_key, "business_date": date_key},
        )
        if raw is None:
            raise DataPlatformDocumentNotFoundError(
                f"StoreDayCoverage not found for store_id={store_id}, date={date_key}",
                details={"store_id": store_id, "date_key": date_key},
            )
        doc = self._decode_foundation_document("oday.store-coverage.v1", StoreDayCoverage, raw)
        self._verify_store_scope(
            "oday.store-coverage.v1", doc, store_id=store_id, date_key=date_key
        )
        return doc

    def get_store_daily_performance(self, store_id: str, date_key: str) -> StoreDailyPerformance:
        """Retrieve StoreDailyPerformance for (store_id, date_key)."""
        doc_id = f"{store_id}:{date_key}"
        raw = self._transport.fetch_document(
            "oday.store-daily-performance.v1",
            document_id=doc_id,
            params={"store_id": store_id, "date_key": date_key, "business_date": date_key},
        )
        if raw is None:
            raise DataPlatformDocumentNotFoundError(
                f"StoreDailyPerformance not found for store_id={store_id}, date={date_key}",
                details={"store_id": store_id, "date_key": date_key},
            )
        doc = self._decode_foundation_document(
            "oday.store-daily-performance.v1", StoreDailyPerformance, raw
        )
        self._verify_store_scope(
            "oday.store-daily-performance.v1", doc, store_id=store_id, date_key=date_key
        )
        return doc

    def get_operational_start_observation(self, store_id: str) -> OperationalStartObservation:
        """Retrieve OperationalStartObservation for store_id."""
        doc_id = store_id
        raw = self._transport.fetch_document(
            "oday.operational-start-observation.v1",
            document_id=doc_id,
            params={"store_id": store_id},
        )
        if raw is None:
            raise DataPlatformDocumentNotFoundError(
                f"OperationalStartObservation not found for store_id={store_id}",
                details={"store_id": store_id},
            )
        doc = self._decode_foundation_document(
            "oday.operational-start-observation.v1", OperationalStartObservation, raw
        )
        self._verify_store_scope(
            "oday.operational-start-observation.v1", doc, store_id=store_id
        )
        return doc


__all__ = [
    "DataPlatformClient",
    "DataPlatformClientError",
    "DataPlatformConnectionError",
    "DataPlatformDocumentNotFoundError",
    "DataPlatformIntegrityError",
    "DataPlatformTenantConflictError",
    "DataPlatformTransport",
    "DataPlatformValidationError",
    "InMemoryDataPlatformTransport",
    "LISTING_EVIDENCE_CONFLICTS_KEY",
    "PropertyListingEvidence",
    "WITHDRAWN_LISTING_STATUSES",
    "check_raw_tenant_integrity",
    "extract_authoritative_envelope_tenants",
    "extract_envelope_tenants",
    "index_data_gaps",
    "normalize_domain_key",
    "resolve_effective_listing_status",
    "withdrawn_listings",
    "select_matching_catchment_profile",
    "select_matching_listing_observation",
    "select_matching_market_cell_profile",
    "select_matching_property_entity",
    "select_matching_site_market_context",
    "select_matching_status_history",
]
