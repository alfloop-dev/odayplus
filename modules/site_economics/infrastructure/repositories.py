"""Infrastructure persistence repositories for SiteEconomics documents."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence

from modules.site_economics.domain.contracts import SiteEconomicsDocument
from modules.site_economics.domain.format_conversion import (
    FormatConversionConflictError,
    FormatConversionEvent,
    FormatConversionStoreNotFoundError,
    FormatConversionWriteResult,
    validate_format_conversion_event,
)
from modules.site_economics.domain.formats import (
    DEFAULT_FORMAT_REGISTRY,
    TargetFormatRegistry,
)


class SiteEconomicsRepository(ABC):
    """Abstract repository for saving and querying SiteEconomics documents."""

    @abstractmethod
    def save(self, document: SiteEconomicsDocument) -> None:
        """Save a site economics document."""

    @abstractmethod
    def get_by_document_id(self, document_id: str) -> SiteEconomicsDocument | None:
        """Retrieve by document ID."""

    @abstractmethod
    def get_latest_by_site_id(self, site_id: str) -> SiteEconomicsDocument | None:
        """Retrieve latest document for a site ID."""

    @abstractmethod
    def list_by_site_id(self, site_id: str) -> Sequence[SiteEconomicsDocument]:
        """List all document versions for a site ID."""


class InMemorySiteEconomicsRepository(SiteEconomicsRepository):
    """In-memory store for test and fast evaluation workflows."""

    def __init__(self) -> None:
        self._docs_by_id: dict[str, SiteEconomicsDocument] = {}
        self._docs_by_site: dict[str, list[SiteEconomicsDocument]] = {}

    def save(self, document: SiteEconomicsDocument) -> None:
        self._docs_by_id[document.document_id] = document
        if document.site_id not in self._docs_by_site:
            self._docs_by_site[document.site_id] = []
        self._docs_by_site[document.site_id].append(document)

    def get_by_document_id(self, document_id: str) -> SiteEconomicsDocument | None:
        return self._docs_by_id.get(document_id)

    def get_latest_by_site_id(self, site_id: str) -> SiteEconomicsDocument | None:
        docs = self._docs_by_site.get(site_id, [])
        if not docs:
            return None
        return docs[-1]

    def list_by_site_id(self, site_id: str) -> Sequence[SiteEconomicsDocument]:
        return list(self._docs_by_site.get(site_id, []))


class FormatConversionRepository(ABC):
    """Abstract repository for idempotent brownfield store format conversion events."""

    @abstractmethod
    def record_event(self, event: FormatConversionEvent) -> FormatConversionWriteResult:
        """Persist a conversion event idempotently on event_id and optional non-null idempotency_key."""

    @abstractmethod
    def get_by_event_id(self, event_id: str, *, tenant_id: str) -> FormatConversionEvent | None:
        """Retrieve a conversion event by event_id within the given tenant."""

    @abstractmethod
    def list_by_store(self, store_id: str, *, tenant_id: str) -> Sequence[FormatConversionEvent]:
        """List conversion events for a store within the given tenant in chronological order."""

    @abstractmethod
    def list_by_tenant(self, tenant_id: str) -> Sequence[FormatConversionEvent]:
        """List all conversion events for a tenant in chronological order."""


class InMemoryFormatConversionRepository(FormatConversionRepository):
    """In-memory conversion event store mirroring canonical SQL idempotency rules."""

    def __init__(
        self,
        *,
        format_registry: TargetFormatRegistry | None = None,
        known_stores: dict[str, str] | None = None,
    ) -> None:
        self._format_registry = format_registry or DEFAULT_FORMAT_REGISTRY
        # Optional map of store_id -> tenant_id to enforce FK + tenant boundary when provided.
        self._known_stores: dict[str, str] | None = (
            dict(known_stores) if known_stores is not None else None
        )
        self._by_event_id: dict[str, FormatConversionEvent] = {}
        self._by_tenant_idempotency: dict[tuple[str, str], str] = {}

    def register_store(self, store_id: str, tenant_id: str) -> None:
        if self._known_stores is None:
            self._known_stores = {}
        self._known_stores[store_id] = tenant_id

    def record_event(self, event: FormatConversionEvent) -> FormatConversionWriteResult:
        validate_format_conversion_event(event, format_registry=self._format_registry)
        if self._known_stores is not None:
            owner_tenant = self._known_stores.get(event.store_id)
            if owner_tenant is None or owner_tenant != event.tenant_id:
                raise FormatConversionStoreNotFoundError(
                    f"FORMAT_CONVERSION_STORE_NOT_FOUND: store '{event.store_id}' not found in tenant '{event.tenant_id}'"
                )

        # Rule 1: Primary dedup on event_id (always applied).
        existing = self._by_event_id.get(event.event_id)
        if existing is not None:
            if existing.tenant_id != event.tenant_id:
                raise FormatConversionConflictError(
                    f"FORMAT_CONVERSION_EVENT_ID_CONFLICT: event_id '{event.event_id}' belongs to another tenant"
                )
            if existing.canonical_payload_json() != event.canonical_payload_json():
                raise FormatConversionConflictError(
                    f"FORMAT_CONVERSION_EVENT_ID_CONFLICT: conflicting payload for event_id '{event.event_id}'"
                )
            return FormatConversionWriteResult(
                event=existing, created=False, deduplicated_by="event_id"
            )

        # Rule 2: Secondary dedup on (tenant_id, idempotency_key) ONLY when non-null.
        if event.idempotency_key is not None:
            key = (event.tenant_id, event.idempotency_key)
            existing_id = self._by_tenant_idempotency.get(key)
            if existing_id is not None:
                prior = self._by_event_id[existing_id]
                if prior.secondary_dedup_fingerprint() != event.secondary_dedup_fingerprint():
                    raise FormatConversionConflictError(
                        f"FORMAT_CONVERSION_IDEMPOTENCY_KEY_CONFLICT: conflicting payload for idempotency_key '{event.idempotency_key}'"
                    )
                return FormatConversionWriteResult(
                    event=prior, created=False, deduplicated_by="idempotency_key"
                )
            self._by_tenant_idempotency[key] = event.event_id

        self._by_event_id[event.event_id] = event
        return FormatConversionWriteResult(event=event, created=True, deduplicated_by=None)

    def get_by_event_id(self, event_id: str, *, tenant_id: str) -> FormatConversionEvent | None:
        event = self._by_event_id.get(event_id)
        if event is None or event.tenant_id != tenant_id:
            return None
        return event

    def list_by_store(self, store_id: str, *, tenant_id: str) -> list[FormatConversionEvent]:
        events = [
            ev
            for ev in self._by_event_id.values()
            if ev.tenant_id == tenant_id and ev.store_id == store_id
        ]
        return sorted(events, key=lambda ev: (ev.conversion_start_date, ev.recorded_at, ev.event_id))

    def list_by_tenant(self, tenant_id: str) -> list[FormatConversionEvent]:
        events = [ev for ev in self._by_event_id.values() if ev.tenant_id == tenant_id]
        return sorted(events, key=lambda ev: (ev.conversion_start_date, ev.recorded_at, ev.event_id))
