"""Assisted Listing Platform Bridge.

Contract: `odayplus.assisted-listing-platform-bridge.v2`.
Part of Task: `ODP-LISTING-001`.

This module bridges external platform property observations (from `alfloop-dev/oday-data-platform`
via `emgi.property-observation.v1` and `MarketDataFacade`) with `odayplus`'s human-assisted listing
intake, spreadsheet import, identity resolution, and candidate site promotion.

Architectural Invariants (ODP-LISTING-001):
1. Single Listing Authority: `odayplus` is the sole authoritative master for listing records,
   human review decisions, manual corrections, and candidate promotions. Platform property
   observations are evidentiary inputs, not a competing listing authority.
   Never create a second listing master.
2. Zero Direct Ingestion Leakage: Platform observations are consumed via `MarketDataFacade`
   (`odayplus.market-data-facade.v2`) or versioned client models. No raw sockets or unapproved crawling.
3. Preserve Human Control: Manual corrections to identity fields always override normalized intake
   and raw platform observation values. Field precedence:
   `Manual Correction > Normalized Intake > Platform Observation Raw`.
4. Tenant Isolation & Product Authorization: Forward tenant scope and caller Principal on all facade queries.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from modules.external_data.application.assisted_intake import (
    normalize_address,
)
from modules.external_data.application.market_data_facade import (
    MarketDataAuthorizationError,
    MarketDataFacade,
    MarketDataNotFoundError,
    MarketDataValidationError,
)
from modules.external_data.infrastructure.data_platform_client import (
    LISTING_EVIDENCE_CONFLICTS_KEY,
    WITHDRAWN_LISTING_STATUSES,
    extract_envelope_tenants,
    resolve_effective_listing_status,
    withdrawn_listings,
)
from modules.listing.domain.identity_graph import (
    IdentityGraph,
    SourceIdentity,
    SourceIdentityEdge,
)
from modules.listing.domain.models import CandidateSiteDraft
from packages.oday_data_product_contracts_client.models.property_observation import (
    ListingStatus,
    ListingStatusHistory,
    PropertyEntity,
    PropertyListingObservation,
    PropertyObservationDocument,
    RentBenchmark,
)
from shared.auth import Principal

BRIDGE_CONTRACT = "odayplus.assisted-listing-platform-bridge.v2"
BRIDGE_VERSION = "2.0.0"

_WITHDRAWN_LISTING_STATUSES = WITHDRAWN_LISTING_STATUSES
_resolve_effective_listing_status = resolve_effective_listing_status


@dataclass(frozen=True)
class ObservationEnrichment:
    """Evidentiary context from EMGI platform property observations attached to a listing or intake."""

    property_entity: PropertyEntity | None = None
    listing_observation: PropertyListingObservation | None = None
    rent_benchmark: RentBenchmark | None = None
    status_history: ListingStatusHistory | None = None
    observation_document: PropertyObservationDocument | None = None
    # Listings at the property that any published document withdraws.
    withdrawn_listings: Mapping[str, ListingStatus] = field(default_factory=dict)
    source_url: str | None = None
    is_evidentiary: bool = True
    reconciled_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def property_id(self) -> str | None:
        if self.property_entity:
            return self.property_entity.property_id
        if self.listing_observation:
            return self.listing_observation.property_id
        return None

    @property
    def listing_obs_id(self) -> str | None:
        if self.listing_observation:
            return self.listing_observation.listing_obs_id
        return None

    @property
    def median_rent_per_ping(self) -> float | None:
        if self.rent_benchmark and self.rent_benchmark.median_rent_per_ping is not None:
            return float(self.rent_benchmark.median_rent_per_ping)
        return None

    @property
    def p25_rent_per_ping(self) -> float | None:
        if self.rent_benchmark and self.rent_benchmark.p25_rent_per_ping is not None:
            return float(self.rent_benchmark.p25_rent_per_ping)
        return None

    @property
    def p75_rent_per_ping(self) -> float | None:
        if self.rent_benchmark and self.rent_benchmark.p75_rent_per_ping is not None:
            return float(self.rent_benchmark.p75_rent_per_ping)
        return None

    @property
    def sample_count(self) -> int | None:
        if self.rent_benchmark:
            return self.rent_benchmark.sample_count
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract": BRIDGE_CONTRACT,
            "version": BRIDGE_VERSION,
            "property_id": self.property_id,
            "listing_obs_id": self.listing_obs_id,
            "property_entity": self.property_entity.to_dict() if self.property_entity else None,
            "listing_observation": self.listing_observation.to_dict() if self.listing_observation else None,
            "rent_benchmark": self.rent_benchmark.to_dict() if self.rent_benchmark else None,
            "status_history": self.status_history.to_dict() if self.status_history else None,
            "is_evidentiary": self.is_evidentiary,
            "reconciled_at": self.reconciled_at.isoformat(),
        }


class AssistedListingPlatformBridge:
    """Bridge service connecting EMGI Property Observations to odayplus Listing Domain.

    Contract: `odayplus.assisted-listing-platform-bridge.v2`.
    """

    def __init__(
        self,
        facade: MarketDataFacade | None = None,
        identity_graph: IdentityGraph | None = None,
    ) -> None:
        self._facade = facade
        self._identity_graph = identity_graph or IdentityGraph()

    @property
    def contract(self) -> str:
        return BRIDGE_CONTRACT

    @property
    def version(self) -> str:
        return BRIDGE_VERSION

    @property
    def facade(self) -> MarketDataFacade | None:
        return self._facade

    @property
    def identity_graph(self) -> IdentityGraph:
        return self._identity_graph

    def reconcile_observation_for_listing(
        self,
        *,
        listing_id: str | None = None,
        property_id: str | None = None,
        canonical_url: str | None = None,
        source_listing_id: str | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> ObservationEnrichment | None:
        """Fetch and reconcile platform property observations for a listing or URL.

        If `MarketDataFacade` is not configured, returns None gracefully.
        """
        if self._facade is None:
            return None

        # One resolution shared with the facade's direct reads: identity, status
        # history and time limits are settled across every related document.
        try:
            evidence = self._facade.get_property_listing_evidence(
                listing_id=listing_id,
                source_listing_id=source_listing_id,
                property_id=property_id,
                tenant_id=tenant_id,
                principal=principal,
            )
        except MarketDataNotFoundError:
            return None

        listing_obs = evidence.listing_observation
        return ObservationEnrichment(
            property_entity=evidence.property_entity,
            listing_observation=listing_obs,
            status_history=evidence.status_history,
            observation_document=evidence.observation_document,
            withdrawn_listings=evidence.withdrawn_listings,
            source_url=canonical_url,
            is_evidentiary=(
                listing_obs is None
                or listing_obs.listing_status not in _WITHDRAWN_LISTING_STATUSES
            ),
        )

    def reconcile_and_bind_identity(
        self,
        tenant_id: str,
        listing_id: str,
        property_id: str,
        *,
        source_id: str = "platform.property_observation",
        source_entity_id: str | None = None,
        match_strategy: str = "platform_observation",
        confidence: float = 0.95,
        expected_version: int | None = None,
    ) -> SourceIdentityEdge:
        """Bind an evidentiary platform property observation to an odayplus property identity in IdentityGraph."""
        self._identity_graph.add_property(tenant_id, property_id)
        source = SourceIdentity(
            tenant_id=tenant_id,
            source_id=source_id,
            source_entity_id=source_entity_id or listing_id,
        )
        return self._identity_graph.bind_source(
            source=source,
            property_id=property_id,
            listing_id=listing_id,
            match_strategy=match_strategy,
            confidence=confidence,
            expected_version=expected_version,
        )

    @staticmethod
    def _require_admissible_evidence(
        observation: PropertyListingObservation | None,
        *,
        property_entity: PropertyEntity | None,
        benchmark: RentBenchmark | None,
        status_history: ListingStatusHistory | None,
        tenant_ids: Collection[str],
        document: PropertyObservationDocument | None = None,
        held_listing_id: str | None = None,
        withdrawn: Mapping[str, ListingStatus] | None = None,
    ) -> ListingStatus | None:
        """Hold evidence to one rule wherever it enters an odayplus record.

        Parts may have been read separately, so each must belong to the tenant
        of the record, or to one tenant if the record states none, and be about
        the listing observed; that listing must be neither contradicted nor
        withdrawn, also not by the document it came with. Evidence observing no
        listing is held to the same for the one the record already holds. Returns
        the effective status of the listing observed.
        """
        listing_id = observation.listing_obs_id if observation is not None else held_listing_id
        details: dict[str, Any] = {
            "contract_id": "emgi.property-observation.v1",
            "listing_obs_id": listing_id,
        }
        stated_tenants = extract_envelope_tenants(
            (observation, property_entity, benchmark, status_history, document)
        )
        if stated_tenants and len(stated_tenants.union(tenant_ids)) > 1:
            raise MarketDataAuthorizationError(
                "Evidence belongs to another tenant than the record or evidence it would join",
                code="cross_tenant_access_denied",
                details={**details, "integrity_violations": ["tenant_id:conflict"]},
            )
        if listing_id is None:
            return None

        accounts = [observation] if observation is not None else []
        histories = [status_history] if status_history is not None else []
        if document is not None:
            accounts += [
                obs for obs in document.listing_observations if obs.listing_obs_id == listing_id
            ]
            histories += document.status_histories

        violations: list[str] = []
        if property_entity is not None and any(
            account.property_id != property_entity.property_id for account in accounts
        ):
            violations.append("properties.property_id:mismatch")
        if observation is not None and status_history is not None:
            for name in ("listing_obs_id", "property_id"):
                if getattr(status_history, name) != getattr(observation, name):
                    violations.append(f"status_histories.{name}:mismatch")
        if violations:
            raise MarketDataValidationError(
                "Evidence describes another property or listing than the observation",
                details={**details, "integrity_violations": violations},
            )

        conflicts = [
            conflict
            for account in accounts
            for conflict in (account.metadata or {}).get(LISTING_EVIDENCE_CONFLICTS_KEY) or ()
        ]
        if conflicts:
            raise MarketDataValidationError(
                "Cannot use a listing with conflicting documents as evidence",
                details={**details, "integrity_violations": list(dict.fromkeys(conflicts))},
            )
        status = {**(withdrawn or {}), **withdrawn_listings(accounts, histories)}.get(listing_id)
        if status is not None:
            raise MarketDataValidationError(
                "Cannot use a withdrawn or inactive listing observation as evidence",
                details={
                    **details,
                    "effective_status": status.value,
                    "integrity_violations": ["listing_status:withdrawn_or_inactive"],
                },
            )
        if observation is None:
            return None
        return _resolve_effective_listing_status(observation, status_history)

    def enrich_candidate_site(
        self,
        draft: CandidateSiteDraft,
        enrichment: ObservationEnrichment,
    ) -> CandidateSiteDraft:
        """Enrich a candidate site draft with platform observation metadata and rent benchmarks.

        Evidence may arrive in steps, so it must also fit what the draft holds
        from earlier ones: the same property, the same tenant, and a listing that
        is still offered. The draft is left untouched when the evidence may not be
        used for it.
        """
        held_metadata = getattr(draft, "observation_metadata", None) or {}
        self._require_admissible_evidence(
            enrichment.listing_observation,
            property_entity=enrichment.property_entity,
            benchmark=enrichment.rent_benchmark,
            status_history=enrichment.status_history,
            # A draft that states no tenant contradicts none.
            tenant_ids=extract_envelope_tenants(
                (getattr(draft, "listing", None), getattr(draft, "address", None), held_metadata)
            ),
            document=enrichment.observation_document,
            held_listing_id=draft.listing_observation_id,
            withdrawn=enrichment.withdrawn_listings,
        )
        # A listing held without its property cannot vouch for a property read alone.
        held_property_id = draft.property_entity_id
        unplaced_listing = draft.listing_observation_id and not enrichment.listing_obs_id
        if enrichment.property_id and (
            enrichment.property_id != held_property_id
            if held_property_id
            else unplaced_listing
        ):
            raise MarketDataValidationError(
                "Evidence describes another property than the one the draft is about",
                details={
                    "contract_id": "emgi.property-observation.v1",
                    "listing_obs_id": enrichment.listing_obs_id or draft.listing_observation_id,
                    "integrity_violations": ["properties.property_id:mismatch"],
                },
            )
        if not enrichment.is_evidentiary:
            raise MarketDataValidationError(
                "Cannot enrich candidate site from a non-evidentiary listing observation",
                details={
                    "contract_id": "emgi.property-observation.v1",
                    "listing_obs_id": enrichment.listing_obs_id,
                    "integrity_violations": ["listing_status:withdrawn_or_inactive"],
                },
            )
        if enrichment.property_id:
            draft.property_entity_id = enrichment.property_id
        if enrichment.listing_obs_id:
            draft.listing_observation_id = enrichment.listing_obs_id
        if enrichment.median_rent_per_ping is not None:
            draft.rent_benchmark_median = enrichment.median_rent_per_ping
        if enrichment.p25_rent_per_ping is not None:
            draft.rent_benchmark_p25 = enrichment.p25_rent_per_ping
        if enrichment.p75_rent_per_ping is not None:
            draft.rent_benchmark_p75 = enrichment.p75_rent_per_ping
        if enrichment.sample_count is not None:
            draft.rent_benchmark_sample_count = enrichment.sample_count
        if enrichment.rent_benchmark and enrichment.rent_benchmark.benchmark_id:
            draft.rent_benchmark_id = enrichment.rent_benchmark.benchmark_id

        draft.observation_metadata = {
            "bridge_contract": BRIDGE_CONTRACT,
            "bridge_version": BRIDGE_VERSION,
            "is_evidentiary": enrichment.is_evidentiary,
            "reconciled_at": enrichment.reconciled_at.isoformat(),
        }
        # Whose evidence the draft now holds, so that later evidence is held to it.
        for tenant_id in extract_envelope_tenants((held_metadata, enrichment)):
            draft.observation_metadata["tenant_id"] = tenant_id
        return draft

    def create_evidentiary_intake_payload(
        self,
        observation: PropertyListingObservation,
        *,
        property_entity: PropertyEntity | None = None,
        benchmark: RentBenchmark | None = None,
        status_history: ListingStatusHistory | None = None,
        source_id: str = "platform.property_observation",
        tenant_id: str = "tenant-default",
    ) -> dict[str, Any]:
        """Convert a platform observation into a standard odayplus intake payload.

        Maintains Single Listing Authority: this produces an evidentiary intake record
        subject to normal odayplus intake validation, review, and promotion.
        Evidence stating a tenant can only become an intake record of that tenant,
        and its address and status only come from the property and listing observed.
        """
        violations: list[str] = []
        for req_field in ("listing_obs_id", "property_id", "channel"):
            val = getattr(observation, req_field, None)
            if not isinstance(val, str):
                violations.append(f"listing_observations.{req_field}:type")
            elif not val.strip():
                violations.append(f"listing_observations.{req_field}:minLength")
        for opt_field in (
            "target_floor",
            "source_listing_id",
            "source_entity_id",
            "raw_observation_id",
        ):
            val = getattr(observation, opt_field, None)
            if val is not None and not isinstance(val, str):
                violations.append(f"listing_observations.{opt_field}:type")
        if violations:
            raise MarketDataValidationError(
                "PropertyListingObservation failed intake payload field validation",
                details={
                    "contract_id": "emgi.property-observation.v1",
                    "integrity_violations": violations,
                },
            )

        effective_status = self._require_admissible_evidence(
            observation,
            property_entity=property_entity,
            benchmark=benchmark,
            status_history=status_history,
            tenant_ids=(tenant_id,),
        )
        assert effective_status is not None

        raw_address = (
            property_entity.normalized_address
            if property_entity
            else f"{observation.property_id}"
        )
        rent_amount = (
            float(observation.monthly_rent)
            if observation.monthly_rent is not None
            else 0.0
        )
        area_ping = (
            float(observation.floor_area_ping)
            if observation.floor_area_ping is not None
            else 0.0
        )
        floor = observation.target_floor or "1F"

        payload: dict[str, Any] = {
            "source_listing_id": observation.source_listing_id or observation.listing_obs_id,
            "source_id": source_id,
            "address_raw": raw_address,
            "rent_amount": rent_amount,
            "area_ping": area_ping,
            "floor": floor,
            "listing_status": "active" if effective_status == ListingStatus.ACTIVE else str(effective_status.value).lower(),
            "currency": "TWD",
            "is_evidentiary": True,
            "platform_property_id": observation.property_id,
            "platform_observation_id": observation.listing_obs_id,
            "metadata": {
                "channel": observation.channel,
                "first_seen_at": observation.first_seen_at,
                "last_seen_at": observation.last_seen_at,
                "observed_at": observation.observed_at,
                "tenant_id": tenant_id,
            },
        }

        if benchmark is not None:
            payload["rent_benchmark"] = {
                "benchmark_id": benchmark.benchmark_id,
                "median_rent_per_ping": float(benchmark.median_rent_per_ping) if benchmark.median_rent_per_ping is not None else None,
                "p25_rent_per_ping": float(benchmark.p25_rent_per_ping) if benchmark.p25_rent_per_ping is not None else None,
                "p75_rent_per_ping": float(benchmark.p75_rent_per_ping) if benchmark.p75_rent_per_ping is not None else None,
                "sample_count": benchmark.sample_count,
            }

        return payload

    def match_xlsx_row_with_property_entity(
        self,
        row: Mapping[str, Any],
        property_entity: PropertyEntity,
        *,
        min_confidence: float = 0.85,
    ) -> tuple[bool, float, str]:
        """Check if an XLSX row matches a platform PropertyEntity.

        Requires normalized address similarity or exact match >= min_confidence (0.85).
        """
        row_address = str(row.get("address_raw") or row.get("address") or "").strip()
        if not row_address:
            return False, 0.0, "Empty address"

        norm_row = normalize_address(row_address)
        norm_entity = normalize_address(property_entity.normalized_address)

        if norm_row == norm_entity:
            return True, 1.0, f"Exact normalized address match with {property_entity.property_id}"

        # Substring / partial match
        if norm_row in norm_entity or norm_entity in norm_row:
            similarity = min(len(norm_row), len(norm_entity)) / max(len(norm_row), len(norm_entity))
            if similarity >= min_confidence:
                return True, similarity, f"High confidence ({similarity:.2f}) address match with {property_entity.property_id}"

        return False, 0.0, f"Address mismatch ({norm_row} vs {norm_entity})"


__all__ = [
    "AssistedListingPlatformBridge",
    "BRIDGE_CONTRACT",
    "BRIDGE_VERSION",
    "ObservationEnrichment",
]
