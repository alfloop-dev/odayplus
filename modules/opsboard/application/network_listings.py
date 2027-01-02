"""Network listing intake service for Operator Console R4/R5.

Owns the Listing Radar state used by ``/api/v1/operator/network-listings``:

- R4 HeatZone/listing/candidate identifiers.
- Listing to candidate conversion.
- Duplicate merge while retaining source evidence.
- Hard-rule archive with reason.
- R5 human-assisted URL intake (submit/correct/decide/retry/promote).

Persistence is injected, not assumed. The service composes with two optional
repositories; the durable resolver additionally verifies their SQL engine and
tenant binding before a mutation:

- ``listing_repository`` for Listing Radar rows.
- ``intake_repository`` (:class:`AssistedIntakeRepository`) for assisted intake
  records and their idempotency cache.

When a repository is omitted the service falls back to a process-local
implementation (:class:`InMemoryAssistedIntakeRepository`), which keeps tests
and fixture-only runs self-contained. In the composed application both are
durable — see ``shared.infrastructure.persistence.operator_network_listings``
and the wiring in ``apps/api/app/routes/operator.py`` — so intake records and
replayed writes survive a restart.

Writes are deterministic and idempotent: a replayed ``(action, key)`` returns
the original response from the repository-backed idempotency cache rather than
applying the effect twice.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import re
import sqlite3
import unicodedata
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import wraps
from typing import Any, NamedTuple, Protocol

from modules.external_data.application.assisted_intake import missing_assisted_entry_fields
from modules.listing.application.intake_authorization import (
    LEGAL_HOLD_FIELDS,
    DeferredDenialAudit,
    recorded_legal_hold_state,
    unavailable_flag_denial,
)
from modules.listing.application.listing_photos import (
    ListingPhotoAccessDenied,
    ListingPhotoReadModel,
    PersistedListingRecords,
)
from shared.auth import Action, Principal

# These bindings are recorded by the property/observation pipeline. The
# operator adapter carries them through writes; it never derives new IDs.
_LISTING_LINEAGE_FIELDS = (
    "property_id", "propertyId", "platform_property_id",
    "listing_obs_id", "listingObsId", "platform_observation_id",
)


# Runbook Phase 5: while this flag is active for a tenant/source unit the target
# Intake/Listing is authoritative there and this service must not write it.
_CUT_OVER_FLAG = "assisted_intake_v1_write"

# Stages an Intake job may leave behind when it stops before the case is settled.
_UNFINISHED_JOB_STAGES = frozenset({
    "SUBMITTED", "CHECKING_IDENTITY", "CHECKING_SOURCE_POLICY", "RETRIEVING", "PARSING", "MATCHING",
})

# Bound values per statement when a reader loads many linked jobs together.
_JOB_READ_BATCH = 500

_LOGGER = logging.getLogger(__name__)

# A composition that never mentions a flag owner is not wired to the cutover yet
# and keeps its original behavior. Passing an absent or unusable owner is a
# fault instead, and refuses the write. The two must stay distinguishable.
FLAG_OWNER_NOT_WIRED: Any = object()


def _atomic_intake_submission(method: Callable[..., Any]) -> Callable[..., Any]:
    """Keep the workflow, intake and existing actor-bound replay in one unit of work."""
    @wraps(method)
    def invoke(self: Any, *args: Any, **kwargs: Any) -> Any:
        transaction = getattr(self._intakes, "transaction", None)
        # Only a real repository transaction can roll back the matching writes.
        # Restoring self alone would hide surviving nontransactional writes.
        before = (
            copy.deepcopy((self._state, self._idempotency_cache, self._idempotency_bindings))
            if transaction is not None else None
        )
        try:
            with (transaction(intake_id=kwargs.get("intake_id")) if transaction is not None else nullcontext()):
                self._load_intakes()
                self._load_idempotency_cache()
                if kwargs.get("intake_id"):
                    authorize = kwargs.get("authorize_existing")
                    if authorize is None and not self._seed_fixtures and transaction is not None:
                        raise NetworkListingPolicyError("INTAKE_SCOPE_CONTEXT_REQUIRED")
                    if authorize is not None:
                        current = _copy(self._listing_intake(kwargs["intake_id"]))
                        self._lock_cut_over_policy(current)
                        authorize(current)
                return method(self, *args, **kwargs)
        except BaseException:
            if before is not None:
                self._state, self._idempotency_cache, self._idempotency_bindings = before
            raise
    return invoke


@dataclass(frozen=True)
class IntakeIdempotencyRecord:
    """A replayable write response keyed by ``(action, key)``."""

    action: str
    key: str
    response: dict[str, Any]
    actor_subject_id: str | None = None
    request_sha256: str | None = None


@dataclass(frozen=True)
class OperatorWrite:
    action: str
    key: str | None
    actor_subject_id: str
    request_sha256: str
    replayed_response: dict[str, Any] | None = None


class AssistedIntakeRepository(Protocol):
    """Public persistence contract for assisted listing intake.

    The service depends on this contract only, so a durable implementation can
    be substituted without the application layer reaching into a generic
    document store or any other backing detail.
    """

    def list_intakes(self) -> list[dict[str, Any]]: ...

    def get_intake(self, intake_id: str) -> dict[str, Any] | None: ...

    def save_intake(self, intake: dict[str, Any]) -> None: ...

    def create_intake_if_absent(self, intake: dict[str, Any]) -> tuple[dict[str, Any], bool]: ...

    def list_idempotency_records(self) -> list[IntakeIdempotencyRecord]: ...

    def save_idempotency_record(self, record: IntakeIdempotencyRecord) -> None: ...

    def get_listing_metadata(self, listing_id: str) -> dict[str, Any]: ...

    def listing_metadata_guard(self, listing_id: str) -> AbstractContextManager[None]: ...

    def save_listing_metadata(self, listing_id: str, metadata: dict[str, Any]) -> None: ...

    def get_candidate_metadata(self, candidate_id: str) -> dict[str, Any]: ...

    def candidate_metadata_guard(self, candidate_id: str) -> AbstractContextManager[None]: ...

    def save_candidate_metadata(self, candidate_id: str, metadata: dict[str, Any]) -> None: ...

    def get_promotion(self, promo_id: str) -> dict[str, Any] | None: ...

    def save_promotion(self, promo: dict[str, Any]) -> None: ...

    def list_promotions(self) -> list[dict[str, Any]]: ...

    def clear(self) -> None: ...


@dataclass
class InMemoryAssistedIntakeRepository:
    """Process-local implementation of :class:`AssistedIntakeRepository`.

    Used when the service runs without a durable backend; state is lost on
    restart, which is exactly what the durable implementation exists to fix.
    """

    intakes: dict[str, dict[str, Any]] = field(default_factory=dict)
    idempotency: dict[tuple[str, str], IntakeIdempotencyRecord] = field(default_factory=dict)
    listing_metadata: dict[str, dict[str, Any]] = field(default_factory=dict)
    candidate_metadata: dict[str, dict[str, Any]] = field(default_factory=dict)
    promotions: dict[str, dict[str, Any]] = field(default_factory=dict)

    def list_intakes(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(item) for item in self.intakes.values()]

    def get_intake(self, intake_id: str) -> dict[str, Any] | None:
        item = self.intakes.get(intake_id)
        return copy.deepcopy(item) if item is not None else None

    def save_intake(self, intake: dict[str, Any]) -> None:
        self.intakes[intake["id"]] = copy.deepcopy(intake)

    def create_intake_if_absent(self, intake: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        if intake["id"] in self.intakes:
            return copy.deepcopy(self.intakes[intake["id"]]), False
        self.intakes[intake["id"]] = copy.deepcopy(intake)
        return copy.deepcopy(intake), True

    def list_idempotency_records(self) -> list[IntakeIdempotencyRecord]:
        return list(self.idempotency.values())

    def save_idempotency_record(self, record: IntakeIdempotencyRecord) -> None:
        self.idempotency[(record.action, record.key)] = record

    def get_listing_metadata(self, listing_id: str) -> dict[str, Any]:
        return copy.deepcopy(self.listing_metadata.get(listing_id) or {})

    def listing_metadata_guard(self, listing_id: str) -> AbstractContextManager[None]:
        return nullcontext()  # Explicitly process-local, as for candidate metadata.

    def save_listing_metadata(self, listing_id: str, metadata: dict[str, Any]) -> None:
        self.listing_metadata[listing_id] = copy.deepcopy(metadata)

    def get_candidate_metadata(self, candidate_id: str) -> dict[str, Any]:
        return copy.deepcopy(self.candidate_metadata.get(candidate_id) or {})

    def candidate_metadata_guard(self, candidate_id: str) -> AbstractContextManager[None]:
        # Process-local fixture backend; the durable repository owns the real
        # SQL transaction/advisory guard. No production lock is inferred here.
        return nullcontext()

    def save_candidate_metadata(self, candidate_id: str, metadata: dict[str, Any]) -> None:
        self.candidate_metadata[candidate_id] = copy.deepcopy(metadata)

    def get_promotion(self, promo_id: str) -> dict[str, Any] | None:
        return copy.deepcopy(self.promotions.get(promo_id))

    def save_promotion(self, promo: dict[str, Any]) -> None:
        self.promotions[promo["promotion_decision_id"]] = copy.deepcopy(promo)

    def list_promotions(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(item) for item in self.promotions.values()]

    def clear(self) -> None:
        self.intakes.clear()
        self.idempotency.clear()
        self.listing_metadata.clear()
        self.candidate_metadata.clear()
        self.promotions.clear()


class NetworkListingNotFound(RuntimeError):
    """Raised when a listing/candidate/zone id is unknown."""


class NetworkListingConflict(RuntimeError):
    """Raised when a requested mutation conflicts with current state."""


class RetryState(NamedTuple):
    """What a reader may know about retrying one case; None is "could not be read"."""

    available: bool | None  # Whether ``retry_intake`` would take the case now.
    failed: bool | None  # Whether it failed, by its record, stage or own job, and that job has not succeeded since.


def _recorded_failure(intake: dict[str, Any]) -> bool:
    return intake.get("failure") is not None or intake.get("stage") == "FAILED"


class NetworkListingWriteRetired(NetworkListingConflict):
    """The target owns this tenant/source; the legacy write was not applied."""


class NetworkListingWriteUnavailable(RuntimeError):
    """Whether the legacy writer still owns this source cannot be established.

    ``record`` is the stored row the command was about to write.
    """

    def __init__(self, message: str, record: dict[str, Any]) -> None:
        super().__init__(message)
        self.record = record


class NetworkListingFlagReadFailed(NetworkListingWriteUnavailable):
    """The database rejected the flag read, so the command's transaction is lost.

    An Operator command decides the row's refusal again once that has ended.
    """


@contextmanager
def recorded_flag_refusals(audit: DeferredDenialAudit, principal: Principal, action: Action, *,
                           correlation_id: str | None) -> Iterator[None]:
    """Record the denial of a command refused because its flag owner is unusable.

    Every Intake writer refuses through ``_refuse_cut_over_write``, so this is
    the only place that turns that refusal into an access record. ``audit``
    comes from the ``deferred_denials`` around the outermost transaction: the
    command still holds locks here, and its rollback would take the record away.
    """
    try:
        yield
    except NetworkListingWriteUnavailable as exc:
        audit.record(unavailable_flag_denial(
            principal, action, exc.record, reason=str(exc), correlation_id=correlation_id))
        raise


class NetworkListingPolicyError(RuntimeError):
    """Raised when a mutation violates the network intake policy."""


class NetworkListingPreconditionRequired(NetworkListingPolicyError):
    """A governed write requires the observed version of its own resource."""


class NetworkListingVersionUnavailable(NetworkListingPolicyError):
    """The resource producer has not published an authoritative version."""


class NetworkListingGeocodeUnavailable(RuntimeError):
    """Raised when no approved geocode provider is configured."""


class NetworkListingPhotoUnavailable(RuntimeError):
    """The recorded photo could not be read back as the image it names."""


# A photo is served whole through the API, so its size is bounded up front.
LISTING_PHOTO_MAX_BYTES = 10 * 1024 * 1024


def _image_media_type(content: bytes) -> str | None:
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return None


_UNTRUSTED_GEOCODE_PROVIDERS = frozenset({
    "",
    "unknown",
    "unconfigured",
    "mock",
    "fixture",
    "local",
    "fallback",
    "estimated",
    "unresolved",
})
_GEOCODE_PRECISE_TIERS = frozenset({"rooftop", "street", "interpolated"})
_GEOCODE_SEARCH_ROLES = frozenset({
    "expansionManager",
    "expansion-manager",
    "expansion_user",
    "auditPm",
    "pm-audit",
    "auditor",
    "compliance_officer",
    "siteReviewer",
    "site_reviewer",
    "executive",
    "data_owner",
})
_GEOCODE_ADOPT_ROLES = frozenset({
    "expansionManager",
    "expansion-manager",
    "expansion_user",
    "siteReviewer",
    "site_reviewer",
    "executive",
    "data_owner",
})
_GEOCODE_ADDRESS_PREFIX_RE = re.compile(r"^(?:\d{3,6}|台灣|中華民國|[\s,])+")
_GEOCODE_LOW_CONFIDENCE_THRESHOLD = 0.7
_GEOCODE_MIN_QUERY_LENGTH = 4
_GEOCODE_MIN_REVIEW_REASON_LENGTH = 10


def _normalize_geocode_address(raw: str) -> str:
    from modules.external_data.geo.pipeline import normalize_address

    return normalize_address(raw or "").normalized_address


def _geocode_admin_levels(row: Mapping[str, Any]) -> tuple[str, str]:
    """City and district the provider itself stated for one result.

    Falls back to the provider's own formatted address, never to the address
    that was searched: that would make an unstated level look like a match.
    """
    from modules.external_data.geo.pipeline import normalize_address

    def text(*names: str) -> str:
        value = next((row[n] for n in names if isinstance(row.get(n), str) and row[n].strip()), "")
        return unicodedata.normalize("NFKC", value).replace("臺", "台").strip()

    # Postal code and country are not part of the city name.
    stated = normalize_address(_GEOCODE_ADDRESS_PREFIX_RE.sub("", text("formatted_address")))
    return text("city", "admin_city") or stated.city, text("district", "admin_district") or stated.district


def _geocode_admin_check(address: str, city: str, district: str) -> str:
    """Compare admin levels by the ingestion pipeline's own rule.

    ``unverified`` means no level could be compared. As in the pipeline that is
    not a mismatch, but it is recorded instead of being reported as a match.
    """
    from modules.external_data.geo.pipeline import GeocodeCandidate, GeoPipeline, normalize_address

    searched = normalize_address(address)
    result = GeocodeCandidate(0.0, 0.0, "", 0.0, "", admin_city=city, admin_district=district)
    if not GeoPipeline._admin_matches(searched, result):
        return "mismatch"
    compared = (searched.city and city) or (searched.district and district)
    return "matched" if compared else "unverified"


def _geocode_result_key(
    *, tenant_id: str, address: str, provider: str, provider_request_id: str,
    latitude: float, longitude: float,
) -> str:
    """Identity of one search result issued to one tenant for one address."""
    encoded = json.dumps(
        [tenant_id, _normalize_geocode_address(address), provider, provider_request_id,
         latitude, longitude],
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


def _derive_h3_res_9(latitude: float, longitude: float, fallback: str | None = None) -> str:
    try:
        import h3

        return str(h3.latlng_to_cell(latitude, longitude, 9))
    except Exception:
        if isinstance(fallback, str) and fallback.strip():
            return fallback.strip()
        return ""


def _require_acknowledged_risk(
    *, risk_summary: str | None, risk_acknowledged: bool, action_label: str
) -> str:
    """Validate the caller-supplied risk disclosure for a high-impact write.

    The summary must come from the caller and be acknowledged there: a
    server-invented summary would record consent to text the operator never
    saw, which is exactly what the audit trail is supposed to evidence.
    """
    summary = (risk_summary or "").strip()
    if not summary:
        raise NetworkListingPolicyError(f"risk summary is required to {action_label}")
    if not risk_acknowledged:
        raise NetworkListingPolicyError(
            f"risk acknowledgement is required to {action_label}"
        )
    return summary


def _require_governed_write_context(
    *,
    idempotency_key: str | None,
    correlation_id: str | None,
    action_label: str,
) -> str:
    key = (idempotency_key or "").strip()
    if not key:
        raise NetworkListingPolicyError(f"idempotency key is required to {action_label}")
    if not (correlation_id or "").strip():
        raise NetworkListingPolicyError(f"correlation id is required to {action_label}")
    return key


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    output: list[str] = []
    for value in values:
        if value not in seen:
            output.append(value)
            seen.add(value)
    return output


def _copy(value: Any) -> Any:
    return copy.deepcopy(value)


def _first_present(data: dict[str, Any], *keys: str) -> Any:
    """Return the first key that is present and not None.

    Used by the listing/candidate dict round trip so a legitimate ``0`` or
    ``0.0`` is preserved instead of being swallowed by an ``or`` fallback.
    """

    for key in keys:
        value = data.get(key)
        if value is not None:
            return value
    return None


def _optional_number(value: Any, cast: Any) -> Any:
    """Cast a point-in-time feature, keeping ``None`` as an explicit gap.

    ``None`` must stay ``None`` rather than becoming ``0``: the SiteScore v2
    contract distinguishes "no recorded cell activity" (a data gap that fails
    closed) from a genuine zero.
    """

    if value is None or value == "":
        return None
    return cast(value)


def _optional_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _seed_state(*, tenant_id: str = "tenant-a") -> dict[str, Any]:
    state = {
        "heatZones": [
            {
                "id": "HZ-01",
                "label": "信義松仁生活圈",
                "rank": 1,
                "centroid": [121.5668, 25.0330],
                "demandGap": 0.86,
                "competitionIndex": 0.34,
                "cannibalizationRisk": "medium",
                "rentBand": "NT$52k-88k/month",
                "confidence": 0.93,
                "recommendedLens": "demand",
                "reasons": [
                    "Office-lunch and late-night demand gap remains high.",
                    "Transit and residential POI mix supports ODAY_G2 format.",
                    "L-2024 has clean geocode, floor, area, and source evidence.",
                ],
                "risks": ["Rent negotiation pressure", "Nearby competitor 220m away"],
                "nextStep": "Convert L-2024 into CS-1001 and continue SiteScore evidence review.",
            },
            {
                "id": "HZ-02",
                "label": "板橋府中生活圈",
                "rank": 2,
                "centroid": [121.4575, 25.0100],
                "demandGap": 0.78,
                "competitionIndex": 0.43,
                "cannibalizationRisk": "medium",
                "rentBand": "NT$48k-72k/month",
                "confidence": 0.88,
                "recommendedLens": "fit",
                "reasons": [
                    "Weekend service demand is under-realized.",
                    "L-2025 has duplicate-source coverage after merge.",
                ],
                "risks": ["Duplicate broker postings require evidence merge before review"],
                "nextStep": "Keep L-2025 active after merging L-2029 duplicate source evidence.",
            },
        ],
        "listingSources": [
            {
                "id": "SRC-SYNTHETIC",
                "name": "Synthetic intake fixture",
                "status": "connected",
                "complianceNote": "Non-production fixture for same-source intake and revision scenarios.",
                "lastSyncedAt": "2026-07-14T06:10:00Z",
            },
            {
                "id": "SRC-591",
                "name": "591 licensed broker intake",
                "status": "connected",
                "complianceNote": "R4 proof uses licensed/manual intake fields and preserves source evidence refs.",
                "lastSyncedAt": "2026-07-14T06:10:00Z",
            },
            {
                "id": "SRC-BROKER",
                "name": "Broker confirmation",
                "status": "manualOnly",
                "complianceNote": "Broker notes are retained as source evidence before any merge/archive action.",
                "lastSyncedAt": "2026-07-14T06:12:00Z",
            },
        ],
        "listings": [
            {
                "id": "L-2024",
                "tenantId": "tenant-a",
                "sourceId": "SRC-SYNTHETIC",
                "sourceListingId": "synthetic-2024",
                "heatZoneId": "HZ-01",
                "address": "台北市信義區松仁路 96 號 1F",
                "status": "new",
                "rentPerMonth": 58000,
                "areaPing": 18,
                "floor": "1F 臨路",
                "frontageMeters": 6,
                "geocodeConfidence": 0.94,
                "hardRuleFailures": [],
                "hardRuleSummary": "3/3 pass: area, floor, permitted use",
                "sourceEvidence": [
                    "EV-L-2024-RAW-SYNTHETIC",
                    "EV-L-2024-GEOCODE",
                    "EV-L-2024-BROKER-CALL",
                ],
                "fitScore": 72,
                "firstSeenAt": "2026-07-14T06:10:00Z",
                "sourceUrl": "https://example.invalid/listings/L-2024",
            },
            {
                "id": "L-2025",
                "tenantId": "tenant-a",
                "sourceId": "SRC-BROKER",
                "sourceListingId": "broker-2025",
                "heatZoneId": "HZ-02",
                "address": "新北市板橋區府中路 52 號 1F",
                "status": "watching",
                "rentPerMonth": 53000,
                "areaPing": 22,
                "floor": "1F",
                "frontageMeters": 5,
                "geocodeConfidence": 0.93,
                "hardRuleFailures": [],
                "hardRuleSummary": "3/3 pass: area, floor, permitted use",
                "sourceEvidence": ["EV-L-2025-BROKER", "EV-L-2025-GEOCODE"],
                "fitScore": 70,
                "firstSeenAt": "2026-07-13T09:25:00Z",
                "sourceUrl": "https://example.invalid/listings/L-2025",
            },
            {
                "id": "L-2029",
                "tenantId": "tenant-a",
                "sourceId": "SRC-591",
                "sourceListingId": "s591-2029",
                "heatZoneId": "HZ-02",
                "address": "新北市板橋區府中路 52 號 1F",
                "status": "duplicate",
                "rentPerMonth": 53000,
                "areaPing": 22,
                "floor": "1F",
                "frontageMeters": 5,
                "geocodeConfidence": 0.93,
                "duplicateOfId": "L-2025",
                "hardRuleFailures": [],
                "hardRuleSummary": "3/3 pass, duplicate same-address source",
                "sourceEvidence": [
                    "EV-L-2029-RAW-591",
                    "EV-L-2029-ADDRESS-MATCH",
                    "EV-L-2029-RENT-MATCH",
                ],
                "fitScore": 70,
                "firstSeenAt": "2026-07-14T06:10:00Z",
                "sourceUrl": "https://example.invalid/listings/L-2029",
            },
            {
                "id": "L-2030",
                "tenantId": "tenant-a",
                "sourceId": "SRC-591",
                "sourceListingId": "s591-2030",
                "heatZoneId": "HZ-01",
                "address": "台北市信義區松仁路 110 號 1-2F",
                "status": "hardfail",
                "rentPerMonth": 128000,
                "areaPing": 40,
                "floor": "1-2F",
                "frontageMeters": 8,
                "geocodeConfidence": 0.95,
                "hardRuleFailures": ["area_above_format_maximum", "floor_not_ground_level"],
                "hardRuleSummary": "2/3 blocked: area above 30 ping and second-floor operations required",
                "sourceEvidence": ["EV-L-2030-RAW-591", "EV-L-2030-HARD-RULES"],
                "fitScore": 44,
                "firstSeenAt": "2026-07-14T06:10:00Z",
                "sourceUrl": "https://example.invalid/listings/L-2030",
            },
        ],

        "candidates": [],
        "siteReviews": [],
        "auditEvents": [],
    }
    for listing in state["listings"]:
        listing["tenantId"] = tenant_id
    return state


def _empty_state() -> dict[str, Any]:
    return {
        "heatZones": [],
        "listingSources": [],
        "listings": [],
        "candidates": [],
        "siteReviews": [],
        "assistedIntakes": [],
        "auditEvents": [],
    }


class NetworkListingService:
    """Application service for R4 Listing Radar intake actions."""

    # Methods that write nothing, with the rows each one answers from. A live
    # read loads them all in one database snapshot, next to the tenant aggregate
    # (heat zones, sources, site reviews and the Operator audit events), because
    # other owners write several of them in one transaction:
    #   intakes     Canonical Intake documents with their assignment and SLA,
    #               which V1 commands change together, and legacy Operator rows.
    #   listings    Listing, address and presentation metadata, and for a listing
    #               SQL owns its candidate relation, revision and property.
    #   candidates  Candidate, its metadata, and the recorded decision, approval
    #               and score report its review state is checked against.
    #   native      SQL revisions and applied corrections of the one listing.
    # Which answer would be wrong if they came from different moments:
    #   snapshot              Lists and counts; a decision changes an Intake and
    #                         a listing together.
    #   get_listing, _listing One listing with its address and metadata. The
    #                         commands read and check it again before they write.
    #   listing_history       Photos and versions, from Intakes and audit events or
    #                         from SQL revisions and their corrections.
    #   get_intake, list_intakes, read_intakes
    #                         A case with its assignment and SLA. The retry answer
    #                         of ``read_intakes`` reads jobs and the cutover flag
    #                         later, as it always did; ``retry_intake`` decides again.
    #   admit_geocode_search  Whether any saved row has this address; the record
    #                         command of the lookup checks that again.
    # ``listing_photo_content`` is not one of them: it decides which photo is
    # current and then downloads it. The tenant lock keeps a command of this
    # process from replacing the photo in between; it never covered writers in
    # other processes.
    PLAIN_READS = {
        "snapshot": ("intakes", "listings", "candidates"),
        "get_listing": ("listings",),
        "_listing": ("listings",),
        "listing_history": ("intakes", "listings", "native"),
        "get_intake": ("intakes",),
        "list_intakes": ("intakes",),
        "read_intakes": ("intakes",),
        "admit_geocode_search": ("listings", "candidates"),
    }

    def __init__(
        self,
        listing_repository: Any | None = None,
        intake_repository: AssistedIntakeRepository | None = None,
        *,
        initial_state: dict[str, Any] | None = None,
        seed_fixtures: bool = True,
        plain_read: str | None = None,
        plain_read_listing_id: str | None = None,
        tenant_id: str | None = None,
        high_risk_write_guard: Callable[[str], None] | None = None,
        review_decision_repository: Any | None = None,
        feature_flags: Any = FLAG_OWNER_NOT_WIRED,
        job_queue: Any | None = None,
    ) -> None:
        self._seed_fixtures = seed_fixtures
        # Set when this instance serves one call of a ``PLAIN_READS`` method. It
        # loads that method's rows only, here and once, inside the snapshot its
        # caller opened; the method itself then reads no stored row.
        self._plain_read = plain_read
        self._native_history: Callable[[], dict[str, Any] | None] | None = None
        self._high_risk_write_guard = high_risk_write_guard
        self._review_decision_repository = review_decision_repository
        self._feature_flags = feature_flags
        self._job_queue = job_queue
        self._tenant_id = tenant_id.strip() if tenant_id and tenant_id.strip() else None
        self._listing_repository = listing_repository
        self._intakes: AssistedIntakeRepository = (
            intake_repository if intake_repository is not None else InMemoryAssistedIntakeRepository()
        )
        state = _copy(
            initial_state
            if initial_state is not None
            else _seed_state(tenant_id=self._tenant_id or "tenant-a")
            if seed_fixtures
            else _empty_state()
        )
        self._idempotency_cache = _copy(state.pop("idempotencyCache", {}))
        self._idempotency_bindings: dict[tuple[str, str], tuple[str | None, str | None]] = {}
        self._state = state
        if plain_read is not None:
            rows = self.PLAIN_READS[plain_read]
            # The aggregate's own copy may be older than the rows. Without it a
            # method that reads undeclared rows fails instead of answering.
            for key in ("assistedIntakes", "listings", "candidates"):
                state.pop(key, None)
            if "intakes" in rows:
                self._load_intakes()
            if "listings" in rows:
                self._load_listings(plain_read_listing_id)
            if "candidates" in rows:
                self._load_candidates()
            if "native" in rows:
                self._load_native_history(plain_read_listing_id)
            return
        self._load_intakes()
        self._load_idempotency_cache()
        self._load_listings()
        self._load_candidates()

    def transaction_scope(self, engine: Any, tenant_id: str):
        """Bind canonical records and replay metadata to the aggregate's SQL unit.

        A repository on another engine would commit even when the outer
        aggregate transaction rolls back. Unpartitioned metadata would also
        defeat this tenant boundary. Refuse either composition before writing.
        """
        if self._tenant_id != tenant_id:
            raise ValueError("Listing service must share the transaction tenant")
        for repository in (self._listing_repository, self._intakes):
            store = getattr(repository, "_store", None)
            if (getattr(store, "engine", None) is not engine
                    or getattr(store, "tenant_id", None) != tenant_id):
                raise ValueError("Listing records and metadata must share the tenant SQL engine")
        workflow_store = getattr(self._intakes, "_canonical", None)
        if workflow_store is not None and getattr(workflow_store, "_engine", None) is not engine:
            raise ValueError("Listing intake workflow must share the transaction SQL engine")
        decisions = self._review_decision_repository
        if decisions is not None and (
            getattr(decisions, "engine", None) is not engine
            or getattr(decisions, "tenant_id", None) != tenant_id
        ):
            raise ValueError("Listing review reader must share the tenant SQL engine")
        return nullcontext()

    def _require_actor(self, actor_name: str | None, actor_role_id: str) -> str:
        if not isinstance(actor_name, str) or not actor_name.strip():
            raise NetworkListingPolicyError("AUTHENTICATED_ACTOR_REQUIRED")
        if not self._seed_fixtures:
            try:
                actor_name = str(uuid.UUID(actor_name))
                uuid.UUID(self._tenant_id or "")
            except ValueError as exc:
                raise NetworkListingPolicyError("CANONICAL_ACTOR_TENANT_REQUIRED") from exc
            if actor_role_id not in {"expansion_user", "site_reviewer", "executive", "data_owner", "finance_legal"}:
                raise NetworkListingPolicyError("VERIFIED_PLATFORM_ROLE_REQUIRED")
        return actor_name

    def _require_tenant(self, tenant_id: str | None) -> str:
        value = tenant_id or self._tenant_id
        if not value:
            if self._seed_fixtures:
                return "tenant-a"
            raise NetworkListingPolicyError("TENANT_SCOPE_REQUIRED")
        if self._tenant_id and value != self._tenant_id:
            raise NetworkListingPolicyError("TENANT_SCOPE_DENIED")
        if not self._seed_fixtures:
            try:
                if str(uuid.UUID(value)) != value:
                    raise ValueError("tenant identity is not canonical")
            except ValueError as exc:
                raise NetworkListingPolicyError("CANONICAL_TENANT_REQUIRED") from exc
        return value

    def _lock_cut_over_policy(self, record: dict[str, Any]) -> None:
        """Hold the flag row before this transaction's first access record.

        Flag administration updates its row and then takes the durable audit
        chain. Authorizing inside the transaction takes that same chain, so
        reading the flag only afterwards would deadlock with a flag change.
        Nothing is decided or reported here: the caller's grant comes first,
        and an unusable owner is refused by ``_refuse_cut_over_write``. A read
        the database rejected ends the command, because PostgreSQL accepts no
        further statement in that transaction, not even the access record.
        """
        try:
            self._cut_over(record)
        except NetworkListingFlagReadFailed:
            raise
        except NetworkListingWriteUnavailable:
            pass

    def _refuse_cut_over_write(self, *records: dict[str, Any]) -> None:
        """Refuse a legacy write to any recorded row whose source has moved.

        An active flag means *stop* here, the opposite of
        ``require_operation_feature_flag``. Callers pass the stored rows they
        are about to write, after a completed receipt has been replayed and
        before the first change. The tenant is this service's verified one and
        the source is the row's recorded ``sourceId``, never a request value.
        Inside the caller's transaction ``is_enabled`` holds the flag row until
        commit, so an activation and this write cannot both succeed. A command
        that authorizes in that transaction already holds the row by now; see
        ``_lock_cut_over_policy``.
        """
        if self._cut_over(*records):
            raise NetworkListingWriteRetired(
                "LEGACY_INTAKE_WRITE_RETIRED: use the canonical intake workflow for this source"
            )

    def _cut_over(self, *records: dict[str, Any]) -> bool:
        """Whether any row's source has moved, read from the bound flag owner."""
        if self._feature_flags is FLAG_OWNER_NOT_WIRED:
            return False
        from shared.infrastructure.persistence.feature_flags import (
            FeatureFlagStoreUnavailable,
            require_durable_flag_owner,
        )

        owner = self._feature_flags
        engine = getattr(getattr(self._intakes, "_store", None), "engine", None)
        try:
            if engine is not None:
                owner = require_durable_flag_owner(owner, engine, queue=self._job_queue)
            elif owner is None:
                return False  # A process-local fixture has no durable rollout policy.
            return any(
                owner.is_enabled(_CUT_OVER_FLAG, tenant_id=self._tenant_id, source_id=record.get("sourceId"))
                for record in records
            )
        except FeatureFlagStoreUnavailable as exc:
            # The registry chains the driver's error; every psycopg error has ``sqlstate``.
            rejected = isinstance(exc.__cause__, sqlite3.Error) or hasattr(exc.__cause__, "sqlstate")
            refusal = NetworkListingFlagReadFailed if rejected else NetworkListingWriteUnavailable
            raise refusal("INTAKE_WRITE_POLICY_UNAVAILABLE", _copy(records[0])) from exc

    def refuse_cut_over_intake(self, intake_id: str) -> None:
        """Apply the same check to a stored Intake outside an Operator command."""
        stored = self._intakes.get_intake(intake_id)
        if stored is not None:
            self._refuse_cut_over_write(stored)

    def _prepare_write(self, action: str, key: str | None, actor: str,
                       request_value: dict[str, Any], correlation_id: str | None) -> OperatorWrite:
        if not self._seed_fixtures:
            key = _require_governed_write_context(
                idempotency_key=key, correlation_id=correlation_id, action_label=action,
            )
        try:
            encoded = json.dumps(request_value, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise NetworkListingPolicyError("INVALID_REQUEST_CONTEXT") from exc
        request_sha = hashlib.sha256(encoded.encode()).hexdigest()
        scoped_key = None
        if key:
            scoped_key = hashlib.sha256(actor.encode()).hexdigest() + ":" + key
            pair = (action, scoped_key)
            cached = self._idempotency_cache.get(pair)
            if cached is not None:
                if self._idempotency_bindings.get(pair) != (actor, request_sha):
                    raise NetworkListingConflict("IDEMPOTENCY_CONFLICT")
                return OperatorWrite(action, scoped_key, actor, request_sha, _copy(cached))
            if (action, key) in self._idempotency_cache:
                # Legacy receipts cannot be attributed from a display name. Stop
                # for governed reconciliation instead of replaying or reapplying.
                raise NetworkListingConflict("UNBOUND_LEGACY_REPLAY")
        high_risk = action in {"convert", "merge", "decide_intake", "promote_intake"}
        if action == "correct_intake":
            from modules.external_data.application.assisted_intake import IDENTITY_FIELDS

            high_risk = any(field in IDENTITY_FIELDS for field in request_value["fields"])
        if action == "retry_intake":
            high_risk = self._listing_intake(request_value["intake_id"])["stage"] == "QUARANTINED"
        if high_risk and self._high_risk_write_guard is not None:
            self._high_risk_write_guard(self._require_tenant(None))
        return OperatorWrite(action, scoped_key, actor, request_sha)

    def _save_write(self, write: OperatorWrite, response: dict[str, Any]) -> None:
        if write.key:
            self._save_idempotency(write.action, write.key, response,
                                   actor_subject_id=write.actor_subject_id,
                                   request_sha256=write.request_sha256)

    def export_state(self) -> dict[str, Any]:
        return {
            **_copy(self._state),
            "idempotencyCache": _copy(self._idempotency_cache),
        }

    def _load_listings(self, listing_id: str | None = None) -> None:
        """Load every listing, or only the one a plain read answers from."""
        if self._listing_repository is not None:
            repo_listings = self._listing_repository.list_listings()
            if repo_listings or not self._seed_fixtures:
                self._state["listings"] = []
                for lst in repo_listings:
                    if listing_id is None or lst.listing_id == listing_id:
                        self._state["listings"].append(self._listing_to_dict(lst))
            elif self._seed_fixtures:
                for lst_dict in self._state["listings"]:
                    # Persist the explicit fixture verdict and provenance with
                    # the row, so the next request reads the same evidence.
                    self._sync_listing_to_repo(lst_dict["id"], initialize_scope=True)

    def _load_native_history(self, listing_id: str | None) -> None:
        """Read one listing's SQL history now, for a method that runs later."""
        read = getattr(self._listing_repository, "native_listing_history", None)
        if read is None or listing_id is None:
            return
        try:
            history = read(listing_id)
        except ValueError as exc:
            # Unusable history is refused by the method, once the caller is
            # known to see this listing.
            unusable = exc

            def refuse() -> None:
                raise unusable

            self._native_history = refuse
        else:
            self._native_history = lambda: history

    def _load_candidates(self) -> None:
        if self._listing_repository is not None:
            repo_candidates = self._listing_repository.list_candidates()
            if repo_candidates or not self._seed_fixtures:
                self._state["candidates"] = []
                for cand in repo_candidates:
                    self._state["candidates"].append(self._candidate_to_dict(cand))
            elif self._seed_fixtures:
                for cand_dict in self._state["candidates"]:
                    cand_obj = self._dict_to_candidate(cand_dict)
                    self._listing_repository.save_candidate(cand_obj)

    def _repo_address(self, address_id: str) -> Any:
        """Look up a persisted address, tolerating repositories without it."""

        if self._listing_repository is None or not address_id:
            return None
        get_address = getattr(self._listing_repository, "get_address", None)
        if get_address is None:
            return None
        return get_address(address_id)

    def _get_listing_metadata(self, listing_id: str) -> dict[str, Any]:
        return self._intakes.get_listing_metadata(listing_id)

    def _save_listing_metadata(self, listing_id: str, metadata: dict[str, Any], *,
                               initialize_scope: bool = True) -> None:
        with self._intakes.listing_metadata_guard(listing_id):
            current = self._get_listing_metadata(listing_id)
            # Only the original creation callers supply initial context. A
            # missing key in an existing sidecar is not a new-resource proof:
            # the full-save owner may have deliberately removed that scope.
            projected = {key: value for key, value in metadata.items()
                         if key not in {"tenantId", "heatZoneId"}
                         or (initialize_scope and key not in current)}
            self._intakes.save_listing_metadata(listing_id, {**current, **projected})

    def _get_candidate_metadata(self, candidate_id: str) -> dict[str, Any]:
        return self._intakes.get_candidate_metadata(candidate_id)

    def _save_candidate_metadata(self, candidate_id: str, metadata: dict[str, Any]) -> None:
        # The sole caller owns seven presentation fields. Scope/custody and
        # other producer facts are not in its live projection. Read the latest
        # sidecar under the original metadata owner's fence, then preserve the
        # original full-save/review-CAS hook and its explicit None semantics.
        with self._intakes.candidate_metadata_guard(candidate_id):
            current = self._get_candidate_metadata(candidate_id)
            self._intakes.save_candidate_metadata(candidate_id, {**current, **metadata})

    def _listing_to_dict(self, lst: Any) -> dict[str, Any]:
        res = {
            "id": lst.listing_id,
            "addressId": lst.address_id,
            "sourceId": lst.source_id,
            "sourceListingId": lst.source_listing_id,
            "status": lst.listing_status,
            "rentPerMonth": lst.rent_amount,
            "areaPing": lst.area_ping,
            "floor": lst.floor,
            "frontageMeters": lst.frontage_m,
            "listingConfidence": lst.effective_confidence,
            "listingConfidenceProvenance": lst.effective_confidence_provenance,
            # Not lst.confidence. That is extraction confidence -- how sure the
            # parser is about the rent and area it read -- and a listing whose
            # address never resolved would otherwise report a fully-confident
            # geocode to the promotion gate, which is the same fail-open the V1
            # adapter had. Unknown until the address supplies a real value.
            "geocodeConfidence": None,
            "sourceUrl": lst.snapshot_id,
            "snapshotId": lst.snapshot_id or None,
            "hardRuleFailures": _copy(getattr(lst, "hard_rule_failures", None)),
        }
        for name in _LISTING_LINEAGE_FIELDS:
            value = getattr(lst, name, None)
            if value is not None:
                res[name] = value
        if self._tenant_id is not None:
            res["tenantId"] = self._tenant_id
        # Carry the persisted geocode through the dict layer. Without this the
        # round trip loses latitude/longitude/h3 and _dict_to_listing has to
        # invent them, which is how an ungeocoded listing used to reach the
        # SiteScore v2 model as a scoreable row.
        address = self._repo_address(lst.address_id)
        if address is not None:
            res.update(
                {
                    "address": address.normalized_address or address.raw_address,
                    "latitude": address.latitude,
                    "longitude": address.longitude,
                    "geocodeConfidence": address.geocode_confidence,
                    "h3Index": address.h3_res_9,
                }
            )
        meta = self._get_listing_metadata(lst.listing_id)
        if meta:
            res.update(meta)
            if any(name in res for name in LEGAL_HOLD_FIELDS):
                # Expose the producer's custody state to the existing Radar
                # controls. An older false display flag cannot conceal a hold
                # or replace a revoked/invalid current observation.
                custody_state = recorded_legal_hold_state(res)
                res["hasLegalHold"] = custody_state
                if "legalHold" in res:
                    res["legalHold"] = custody_state
            # Supplemental presentation metadata cannot reopen the listing
            # aggregate's terminal archive, including on a later retry.
            if str(lst.listing_status).upper() == "ARCHIVED":
                res["status"] = lst.listing_status
        elif self._seed_fixtures:
            for item in _seed_state(tenant_id=self._tenant_id or "tenant-a")["listings"]:
                if item["id"] == lst.listing_id:
                    for k, v in item.items():
                        if k not in res:
                            res[k] = v
                    break
        return res

    def _dict_to_listing(self, d: dict[str, Any]) -> tuple[Any, Any, Any]:
        from modules.listing.domain.models import ListingDedupKey
        from shared.domain.models import AddressLocation, Listing
        existing = (
            self._listing_repository.get_listing(d["id"])
            if self._listing_repository is not None else None
        )
        changes = {
            "listing_status": d["status"], "rent_amount": float(d["rentPerMonth"]),
            "area_ping": float(d["areaPing"]), "floor": d["floor"],
        }
        if existing is not None:
            # Operator decisions edit these supplied facts/status only. The
            # presentation omits other canonical measurements and exposes
            # effective confidence, so rebuilding from it would erase source
            # provenance, utilities, currency and recorded extension fields.
            lst = replace(existing, **changes)
            for name, value in vars(existing).items():
                if name not in existing.__dataclass_fields__:
                    object.__setattr__(lst, name, _copy(value))
            address_id = existing.address_id
        else:
            address_id = d.get("addressId") or d.get("address_id") or f"ADDR-{d['id']}"
            lst = Listing(
                listing_id=d["id"], source_listing_id=d["sourceListingId"], source_id=d["sourceId"],
                address_id=address_id, **changes,
                frontage_m=float(d.get("frontageMeters") or 0),
                confidence=_optional_number(d.get("listingConfidence"), float),
                snapshot_id=(d.get("snapshotId") if "snapshotId" in d else d.get("sourceUrl")) or "",
                tenant_id=d.get("tenantId") or self._tenant_id or "",
            )
        for name in _LISTING_LINEAGE_FIELDS:
            value = d.get(name)
            if value is not None and getattr(lst, name, None) is None:
                object.__setattr__(lst, name, value)
        # These commands do not authorize a new geocode or address revision.
        # Retain the complete recorded address, including its raw text,
        # precision, revisions and extension provenance, when already present.
        addr = self._repo_address(address_id)
        if addr is None:
            addr = AddressLocation(
                address_id=address_id, raw_address=d.get("address") or "",
                normalized_address=d.get("address") or "",
                latitude=_optional_number(_first_present(d, "latitude", "lat"), float),
                longitude=_optional_number(_first_present(d, "longitude", "lng"), float),
                geocode_confidence=_optional_number(d.get("geocodeConfidence"), float),
                h3_res_9=d.get("h3Index") or d.get("h3_index") or "",
                tenant_id=d.get("tenantId") or self._tenant_id or "",
            )
        key = ListingDedupKey(
            source_id=lst.source_id, source_listing_id=lst.source_listing_id,
            normalized_address=addr.normalized_address,
            rent_amount=lst.rent_amount, area_ping=lst.area_ping,
        )
        return lst, addr, key

    def validate_review_candidate(self, decision: Any) -> Any:
        candidates = [row for row in self._listing_repository.list_candidates()
                      if row.candidate_site.candidate_site_id == decision.candidate_site_id]
        if len(candidates) != 1 or decision.tenant_id != self._tenant_id:
            raise NetworkListingPolicyError("CANONICAL_REVIEW_CANDIDATE_ASSOCIATION_REQUIRED")
        if candidates[0].review_id and candidates[0].review_id != decision.decision_id:
            raise NetworkListingPolicyError("CANONICAL_REVIEW_CURRENT_CANDIDATE_REQUIRED")
        return candidates[0]

    def record_review_decision(self, decision: Any) -> dict[str, Any]:
        """Persist Operator workflow status without inventing shared site enums."""
        candidate = self.validate_review_candidate(decision)
        action = decision.network_action
        state = {"GO": "approved", "WAIT": "onhold", "RETURN": "needdata", "REJECT": "rejected"}[action]
        # onhold/needdata are Operator workflow states; CandidateSite retains
        # its existing domain enum and physical lifecycle status.
        if action in {"GO", "REJECT"} and candidate.candidate_site.site_status not in {"approved", "opened"}:
            candidate = replace(candidate, candidate_site=replace(candidate.candidate_site, site_status=state))
        if candidate.candidate_site.site_status in {"approved", "opened"}:
            candidate = _copy(candidate)
            candidate.review_id = decision.decision_id
        else:
            candidate = replace(candidate, review_id=decision.decision_id)
        owner_save = getattr(self._listing_repository, "save_review_candidate", None)
        if owner_save is None:
            raise NetworkListingPolicyError("CANONICAL_REVIEW_CANDIDATE_OWNER_REQUIRED")
        original = self.validate_review_candidate(decision)
        owner_save(candidate, expected_review_id=original.review_id,
                   expected_state=original.candidate_site.site_status)
        metadata = self._get_candidate_metadata(decision.candidate_site_id)
        expected_owned = {key: _copy(metadata[key]) for key in ("reviewWorkflow", "reviewSubmission") if key in metadata}
        metadata["reviewWorkflow"] = {
            "decisionId": decision.decision_id, "approvalId": decision.approval_id,
            "reportId": decision.report_id, "reportVersion": decision.report_version,
            "decisionVersion": decision.version, "tenantId": decision.tenant_id,
            "networkAction": action, "status": state,
            "conditions": decision.conditions, "requiredData": list(decision.required_data or ()),
        }
        if getattr(decision, "previous_decision_id", None) is not None:
            metadata["reviewWorkflow"]["previousDecisionId"] = decision.previous_decision_id
        self._intakes.save_review_metadata(decision.candidate_site_id, metadata, expected_owned=expected_owned)
        return _copy(metadata["reviewWorkflow"])

    def _candidate_to_dict(self, cand: Any) -> dict[str, Any]:
        snapshot_time = cand.feature_snapshot_time
        res = {
            "id": cand.candidate_site.candidate_site_id,
            "listingId": cand.listing.listing_id,
            "targetFormatCode": cand.candidate_site.target_format_code,
            "heatZoneId": cand.heat_zone_id,
            "title": f"{cand.listing.listing_id} 候選點",
            "address": cand.address.raw_address,
            "status": cand.candidate_site.site_status,
            "score": cand.score,
            "recommendation": cand.recommendation,
            "modelVersion": cand.model_version,
            "datasetSnapshotId": cand.dataset_snapshot_id,
            "reviewId": cand.review_id,
            "missingData": list(cand.feasibility_flags or ()),
            # SiteScore v2 point-in-time contract. These must survive the dict
            # round trip: _sync_candidate_to_repo() rewrites the persisted
            # draft from this dict, so anything omitted here is wiped from an
            # already-complete candidate on the next operator write.
            "feasibilityFlags": list(cand.feasibility_flags or ()),
            "prior90dCellNetRevenue": cand.prior_90d_cell_net_revenue,
            "prior90dCellTransactionCount": cand.prior_90d_cell_transaction_count,
            "prior90dCellStoreCount": cand.prior_90d_cell_store_count,
            "featureSnapshotTime": (
                snapshot_time.isoformat() if snapshot_time is not None else None
            ),
        }
        meta = self._get_candidate_metadata(cand.candidate_site.candidate_site_id)
        if meta and self._seed_fixtures:
            res.update(meta)
        elif meta:
            # Presentation metadata cannot replace a committed worker result.
            if meta.get("title"):
                res["title"] = meta["title"]
        submitted = meta.get("reviewSubmission") if isinstance(meta, dict) else None
        if isinstance(submitted, dict) and self._review_decision_repository is not None:
            from shared.infrastructure.persistence.repositories import (
                DurableApprovalRepository,
                DurableSiteScoreRepository,
            )
            decision = self._review_decision_repository.get_decision(submitted.get("decisionId", ""))
            approval = DurableApprovalRepository(self._review_decision_repository._store).get(submitted.get("approvalId", ""))
            if (decision is not None and decision.status.value == "PENDING_REVIEW"
                    and decision.tenant_id == self._tenant_id and decision.candidate_site_id == res["id"]
                    and cand.review_id == decision.decision_id and decision.report_id == submitted.get("reportId")
                    and decision.report_version == submitted.get("reportVersion")
                    and decision.version == submitted.get("decisionVersion")
                    and decision.approval_id == submitted.get("approvalId")
                    and decision.submitted_by == submitted.get("submittedBy")
                    and decision.submission_actor_verified is True
                    and decision.submission_summary == submitted.get("submissionSummary")
                    and decision.reviewer_group_id == submitted.get("reviewerGroupId")
                    and getattr(decision, "previous_decision_id", None) == submitted.get("previousDecisionId")
                    and approval is not None and approval.decision_id == decision.decision_id
                    and approval.approval_status == "pending"):
                retained = self._review_decision_repository.get_report(decision.decision_id)
                scores = DurableSiteScoreRepository(self._review_decision_repository._store)
                latest = scores.latest(res["id"])
                if (retained is not None and latest is not None and scores.get_report(decision.report_id) == retained
                        and (retained.report_id, retained.report_version, retained.candidate_site_id) ==
                            (decision.report_id, decision.report_version, res["id"])
                        and decision.created_by == submitted.get("originalCreatorSubjectId")
                        and getattr(decision, "created_by_verified", False) == submitted.get("originalCreatorVerified")):
                    res["reviewSubmission"] = {**_copy(submitted),
                        "latestReportId": latest.report_id, "latestReportVersion": latest.report_version}
        workflow = meta.get("reviewWorkflow") if isinstance(meta, dict) else None
        if isinstance(workflow, dict) and self._review_decision_repository is not None:
            decision = self._review_decision_repository.get_decision(workflow.get("decisionId", ""))
            if (decision is not None and decision.candidate_site_id == res["id"]
                    and getattr(decision, "network_action", None) in {"GO", "WAIT", "RETURN", "REJECT"}
                    and cand.review_id == decision.decision_id
                    and decision.tenant_id == self._tenant_id
                    and getattr(decision, "network_action", None) == workflow.get("networkAction")
                    and decision.report_id == workflow.get("reportId")
                    and decision.report_version == workflow.get("reportVersion")
                    and getattr(decision, "version", None) == workflow.get("decisionVersion")
                    and getattr(decision, "approval_id", None) == workflow.get("approvalId")
                    and getattr(decision, "previous_decision_id", None) == workflow.get("previousDecisionId")
                    and getattr(decision, "conditions", None) == workflow.get("conditions")
                    and list(getattr(decision, "required_data", ()) or ()) == workflow.get("requiredData")
                    and {"GO": "approved", "WAIT": "onhold", "RETURN": "needdata", "REJECT": "rejected"}.get(
                        getattr(decision, "network_action", None)) == workflow.get("status")):
                res["canonicalSiteStatus"] = res["status"]
                if cand.candidate_site.site_status not in {"approved", "opened"}:
                    res["status"] = workflow["status"]
                res["reviewId"] = decision.decision_id
                res["reviewWorkflow"] = _copy(workflow)
                if decision.network_action == "RETURN":
                    res["missingData"] = list(decision.required_data or ())
        elif self._seed_fixtures:
            if res["id"] == "CS-1001":
                res["title"] = "信義松仁候選點"
                res["score"] = 82
                res["recommendation"] = "GO"
                res["reviewId"] = "RV-1001"
        # Coordinates come only from the persisted candidate address, never
        # operator presentation metadata or a HeatZone approximation.
        res.update({
            "latitude": cand.address.latitude,
            "longitude": cand.address.longitude,
            "geocodeConfidence": cand.address.geocode_confidence,
            "geocodePrecision": cand.address.geocode_precision,
            "geocodeVersion": getattr(cand.address, "revision", 1),
            "h3Index": cand.address.h3_res_9 or None,
        })
        provenance = meta.get("geocodeProvenance") if isinstance(meta, dict) else None
        if (
            cand.address.latitude is not None
            and cand.address.longitude is not None
            and isinstance(provenance, dict)
        ):
            res["geocodeProvenance"] = _copy(provenance)
        return res

    def _dict_to_candidate(self, d: dict[str, Any]) -> Any:
        from modules.listing.domain.models import (
            CandidateSiteDraft,
            ListingPipelineStatus,
        )
        from shared.domain.models import CandidateSite
        listing = self._listing(d["listingId"])
        lst_obj, addr_obj, _ = self._dict_to_listing(listing)
        previous = next((candidate for candidate in self._listing_repository.list_candidates()
                         if candidate.candidate_site.candidate_site_id == d["id"]), None) if self._listing_repository else None
        site_status = d.get("canonicalSiteStatus", d["status"])
        cand_site = replace(previous.candidate_site, site_status=site_status) if previous else CandidateSite(
            candidate_site_id=d["id"],
            listing_id=d["listingId"],
            address_id=addr_obj.address_id,
            target_format_code=d.get("targetFormatCode") or "",
            site_status=site_status,
        )
        heat_zone_id = d.get("heatZoneId")
        # A blank heat zone is the same data gap as an absent one: it makes the
        # candidate unjoinable to its H3 cell aggregates, so every later
        # SiteScore v2 lookup would silently score against the wrong cell.
        # Reject missing, null, empty and whitespace-only before persistence
        # rather than storing "" and failing open downstream.
        if not isinstance(heat_zone_id, str) or not heat_zone_id.strip():
            raise ValueError(
                f"candidate {d['id']!r} has no usable heatZoneId "
                f"({heat_zone_id!r}); refusing to persist a candidate site "
                "with an unknown heat zone"
            )
        # Preserve the recorded verdict. Unknown is not an empty passing list.
        flags = d.get("feasibilityFlags")
        if not self._seed_fixtures and (not isinstance(flags, list)
                or not all(isinstance(item, str) for item in flags)):
            raise ValueError("HARD_RULE_EVIDENCE_REQUIRED: candidate verdict is unknown")
        draft = CandidateSiteDraft(
            listing=lst_obj,
            address=addr_obj,
            candidate_site=cand_site,
            feasibility_flags=tuple(flags or ()),
            heat_zone_id=heat_zone_id,
            listing_source=listing.get("sourceId") or "",
            status=ListingPipelineStatus.CANDIDATE,
            score=d.get("score"),
            recommendation=d.get("recommendation"),
            model_version=d.get("modelVersion"),
            dataset_snapshot_id=d.get("datasetSnapshotId"),
            review_id=d.get("reviewId"),
            prior_90d_cell_net_revenue=_optional_number(
                _first_present(
                    d, "prior90dCellNetRevenue", "prior_90d_cell_net_revenue"
                ),
                float,
            ),
            prior_90d_cell_transaction_count=_optional_number(
                _first_present(
                    d,
                    "prior90dCellTransactionCount",
                    "prior_90d_cell_transaction_count",
                ),
                int,
            ),
            prior_90d_cell_store_count=_optional_number(
                _first_present(
                    d, "prior90dCellStoreCount", "prior_90d_cell_store_count"
                ),
                int,
            ),
            feature_snapshot_time=_optional_datetime(
                _first_present(d, "featureSnapshotTime", "feature_snapshot_time")
            ),
        )
        if previous is not None:
            # The operator projection does not carry every canonical lineage
            # field. Preserve those persisted facts during a compatibility write.
            return replace(previous, **{name: getattr(draft, name) for name in (
                "candidate_site", "feasibility_flags", "heat_zone_id",
                "score", "recommendation", "model_version",
                "dataset_snapshot_id", "review_id", "prior_90d_cell_net_revenue",
                "prior_90d_cell_transaction_count", "prior_90d_cell_store_count", "feature_snapshot_time",
            )})
        return draft

    def _sync_listing_to_repo(self, listing_id: str, *, initialize_scope: bool = False) -> None:
        if self._listing_repository is not None:
            listing = self._listing(listing_id)
            lst_obj, addr_obj, key_obj = self._dict_to_listing(listing)
            self._listing_repository.save_listing(lst_obj, addr_obj, key_obj)

            meta = {
                "tenantId": listing.get("tenantId"),
                "status": listing["status"],
                # Listing.frontage_m retains its legacy numeric absent value;
                # preserve explicit unknown in the operator presentation.
                "frontageMeters": listing.get("frontageMeters"),
                "sourceUrl": listing.get("sourceUrl"),
                "heatZoneId": listing.get("heatZoneId"),
                "hardRuleFailures": listing.get("hardRuleFailures"),
                "hardRuleSummary": listing.get("hardRuleSummary"),
                "sourceEvidence": listing.get("sourceEvidence"),
                "fitScore": listing.get("fitScore"),
                "firstSeenAt": listing.get("firstSeenAt"),
                # The domain Listing carries only `status`, which cannot tell an
                # already-merged duplicate from a merge-eligible one. Without
                # these, a restart drops the terminal marker and merge_listing
                # would accept a second request for the same source.
                "duplicateOfId": listing.get("duplicateOfId"),
                "mergedIntoId": listing.get("mergedIntoId"),
                "mergedAt": listing.get("mergedAt"),
                "mergeReason": listing.get("mergeReason"),
                "mergedSourceListingIds": listing.get("mergedSourceListingIds"),
                # Candidate linkage and archive provenance live only on the
                # dict layer; without them a rebuild from the repository turns
                # a converted listing back into an unlinked row and drops the
                # governed archive reason.
                "candidateId": listing.get("candidateId"),
                "convertedAt": listing.get("convertedAt"),
                "archivedReason": listing.get("archivedReason"),
                "archivedAt": listing.get("archivedAt"),
                # SiteScore v2 point-in-time cell aggregates. The domain Listing
                # has no field for them, so without this a restart (or any
                # listing write) drops the contract and every candidate later
                # converted from this listing fails closed.
                "prior90dCellNetRevenue": _first_present(
                    listing, "prior90dCellNetRevenue", "prior_90d_cell_net_revenue"
                ),
                "prior90dCellTransactionCount": _first_present(
                    listing,
                    "prior90dCellTransactionCount",
                    "prior_90d_cell_transaction_count",
                ),
                "prior90dCellStoreCount": _first_present(
                    listing, "prior90dCellStoreCount", "prior_90d_cell_store_count"
                ),
                "featureSnapshotTime": _first_present(
                    listing, "featureSnapshotTime", "feature_snapshot_time"
                ),
            }
            self._save_listing_metadata(listing_id, meta, initialize_scope=initialize_scope)

    def _sync_candidate_to_repo(self, candidate_id: str) -> None:
        if self._listing_repository is not None:
            candidate = None
            for cand in self._state["candidates"]:
                if cand["id"] == candidate_id:
                    candidate = cand
                    break
            if candidate:
                cand_obj = self._dict_to_candidate(candidate)
                self._listing_repository.save_candidate(cand_obj)

                meta = {
                    "title": candidate.get("title"),
                    "score": candidate.get("score"),
                    "recommendation": candidate.get("recommendation"),
                    "modelVersion": candidate.get("modelVersion"),
                    "datasetSnapshotId": candidate.get("datasetSnapshotId"),
                    "missingData": candidate.get("missingData"),
                    "reviewId": candidate.get("reviewId"),
                }
                if isinstance(candidate.get("geocodeProvenance"), dict):
                    meta["geocodeProvenance"] = _copy(candidate["geocodeProvenance"])
                self._save_candidate_metadata(candidate_id, meta)

    def _load_intakes(self) -> None:
        self._state["assistedIntakes"] = self._intakes.list_intakes()

    def _load_idempotency_cache(self) -> None:
        records = self._intakes.list_idempotency_records()
        self._idempotency_cache = {
            (record.action, record.key): record.response
            for record in records
        }
        self._idempotency_bindings = {
            (record.action, record.key): (getattr(record, "actor_subject_id", None),
                                         getattr(record, "request_sha256", None))
            for record in records
        }

    def _save_idempotency(self, action: str, key: str, response: dict[str, Any], *,
                          actor_subject_id: str | None = None, request_sha256: str | None = None) -> None:
        self._idempotency_cache[(action, key)] = _copy(response)
        self._idempotency_bindings[(action, key)] = (actor_subject_id, request_sha256)
        self._intakes.save_idempotency_record(
            IntakeIdempotencyRecord(action=action, key=key, response=_copy(response),
                                    actor_subject_id=actor_subject_id, request_sha256=request_sha256)
        )

    def _save_intake_to_state(self, intake: dict[str, Any]) -> None:
        self._state.setdefault("assistedIntakes", [])
        for idx, item in enumerate(self._state["assistedIntakes"]):
            if item["id"] == intake["id"]:
                self._state["assistedIntakes"][idx] = intake
                return
        self._state["assistedIntakes"].append(intake)

    def _save_intake(self, intake: dict[str, Any]) -> None:
        intake["updatedAt"] = _now()
        self._save_intake_to_state(intake)
        self._intakes.save_intake(intake)

    def _create_intake_if_absent(self, intake: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        if hasattr(self._intakes, "create_intake_if_absent"):
            stored, created = self._intakes.create_intake_if_absent(intake)
        else:
            existing = self._intakes.get_intake(intake["id"])
            if existing is not None:
                stored, created = existing, False
            else:
                self._intakes.save_intake(intake)
                stored, created = intake, True
        self._save_intake_to_state(stored)
        return stored, created

    def reset(self) -> dict[str, Any]:
        self._state = (
            _seed_state(tenant_id=self._tenant_id or "tenant-a")
            if self._seed_fixtures
            else _empty_state()
        )
        self._idempotency_cache = {}
        self._idempotency_bindings = {}
        self._intakes.clear()
        self._state["assistedIntakes"] = []

        if self._listing_repository is not None and self._seed_fixtures:
            self._listing_repository.clear()
            for lst_dict in self._state["listings"]:
                self._sync_listing_to_repo(lst_dict["id"], initialize_scope=True)

        return self.snapshot()

    def snapshot(
        self,
        *,
        selected_heat_zone_id: str | None = None,
        lens: str | None = None,
        correlation_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        selected_id = selected_heat_zone_id or (
            self._state["heatZones"][0]["id"]
            if self._state["heatZones"]
            else None
        )
        active_lens = lens or "demand"
        self._state.setdefault("assistedIntakes", [])
        visible_tenant = tenant_id.strip() if tenant_id and tenant_id.strip() else self._tenant_id
        listings = _copy(self._state["listings"])
        if visible_tenant is not None:
            listings = [item for item in listings if item.get("tenantId") == visible_tenant]
        listing_ids = {item.get("id") for item in listings}
        candidates = _copy(self._state["candidates"])
        if visible_tenant is not None:
            candidates = [
                item
                for item in candidates
                if item.get("tenantId") == visible_tenant
                or item.get("listingId") in listing_ids
            ]
        assisted_intakes = _copy(self._state["assistedIntakes"])
        if visible_tenant is not None:
            assisted_intakes = [
                item for item in assisted_intakes if item.get("tenantId") == visible_tenant
            ]
        return {
            "source": "api",
            "heatZones": _copy(self._state["heatZones"]),
            "listingSources": _copy(self._state["listingSources"]),
            "listings": listings,
            "candidates": candidates,
            "siteReviews": _copy(self._state["siteReviews"]),
            "assistedIntakes": assisted_intakes,
            "expansionSteps": self._expansion_steps(selected_id=selected_id),
            "selectedHeatZoneId": selected_id,
            "selectedLens": active_lens,
            "auditEvents": _copy(self._state["auditEvents"]),
            "correlationId": correlation_id,
            "counts": {
                "heatZones": len(self._state["heatZones"]),
                "listings": len(listings),
                "candidates": len(candidates),
                "siteReviews": len(self._state["siteReviews"]),
                "assistedIntakes": len(assisted_intakes),
            },
        }

    @_atomic_intake_submission
    def convert_listing(
        self,
        *,
        listing_id: str,
        actor_role_id: str,
        actor_name: str | None,
        idempotency_key: str | None,
        correlation_id: str | None,
    ) -> dict[str, Any]:
        # Server-side role check
        actor_name = self._require_actor(actor_name, actor_role_id)
        allowed_roles = {"expansionManager", "expansion-manager", "siteReviewer", "site_reviewer", "executive", "data_owner"}
        if actor_role_id not in allowed_roles:
            raise NetworkListingPolicyError(f"role {actor_role_id!r} is not allowed to convert listing")

        write = self._prepare_write("convert", idempotency_key, actor_name,
                                    {"listing_id": listing_id}, correlation_id)
        if write.replayed_response is not None:
            return write.replayed_response

        if not self._seed_fixtures:
            self._load_listings()
            self._load_candidates()
        listing = self._listing(listing_id)
        self._refuse_cut_over_write(listing)
        failures = listing.get("hardRuleFailures")
        if not isinstance(failures, list) or not all(isinstance(item, str) for item in failures):
            raise NetworkListingPolicyError("HARD_RULE_EVIDENCE_REQUIRED: recorded hard-rule verdict is required")
        if failures:
            raise NetworkListingPolicyError(
                f"{listing_id} cannot convert until hard-rule failures are resolved"
            )
        if listing.get("status") in {"duplicate", "archived", "expired"}:
            raise NetworkListingConflict(f"{listing_id} is {listing.get('status')} and cannot convert")

        existing = self._candidate_for_listing(listing_id)
        if not self._seed_fixtures:
            # This compatibility writer may resync an independently approved
            # candidate, but it cannot create one or establish approval itself.
            target = existing.get("targetFormatCode") if existing else None
            approved = any(
                promotion.get("tenant_id") == self._tenant_id
                and promotion.get("listing_id") == listing_id
                and promotion.get("candidate_site_id") == (existing or {}).get("id")
                and promotion.get("decision_type") == "STANDARD"
                and promotion.get("status") in {"SCORE_QUEUED", "COMPLETED"}
                and promotion.get("target_format_code") == target
                and bool(promotion.get("reviewed_at"))
                and bool(promotion.get("proposer_subject_id") or promotion.get("proposer"))
                and bool(promotion.get("reviewer_subject_id") or promotion.get("reviewer"))
                and (promotion.get("proposer_subject_id") or promotion.get("proposer"))
                    != (promotion.get("reviewer_subject_id") or promotion.get("reviewer"))
                for promotion in self._intakes.list_promotions()
            )
            if existing is None or not isinstance(target, str) or not 1 <= len(target) <= 64 or not approved:
                raise NetworkListingPolicyError(
                    "PROMOTION_APPROVAL_REQUIRED: use the canonical intake promotion request and independent review"
                )
        created = existing is None
        if existing is None:
            candidate_id = "CS-1001" if listing_id == "L-2024" else f"CS-{1000 + len(self._state['candidates']) + 1}"
            existing = {
                "id": candidate_id,
                "listingId": listing_id,
                "heatZoneId": listing["heatZoneId"],
                "title": "信義松仁候選點" if candidate_id == "CS-1001" else f"{listing_id} 候選點",
                "address": listing["address"],
                "status": "ready" if self._seed_fixtures else "new",
                "score": (82 if candidate_id == "CS-1001" else 68) if self._seed_fixtures else None,
                "recommendation": ("GO" if candidate_id == "CS-1001" else "WAIT") if self._seed_fixtures else None,
                "modelVersion": "SiteScore v2.3" if self._seed_fixtures else None,
                "datasetSnapshotId": "FS-20260704-0600" if self._seed_fixtures else listing.get("snapshotId"),
                "missingData": [],
                "reviewId": "RV-1001" if self._seed_fixtures and candidate_id == "CS-1001" else None,
                # Propagate the SiteScore v2 point-in-time contract from the
                # listing. The prior_90d_cell_* aggregates originate in the
                # model-ready views (product_ops/modeling/sql/model_ready_views.sql);
                # this workflow carries whatever the listing recorded and
                # leaves the value None when it was never resolved, so scoring
                # fails closed instead of scoring a fabricated zero.
                "feasibilityFlags": list(listing.get("hardRuleFailures") or ()),
                "prior90dCellNetRevenue": _first_present(
                    listing, "prior90dCellNetRevenue", "prior_90d_cell_net_revenue"
                ),
                "prior90dCellTransactionCount": _first_present(
                    listing,
                    "prior90dCellTransactionCount",
                    "prior_90d_cell_transaction_count",
                ),
                "prior90dCellStoreCount": _first_present(
                    listing, "prior90dCellStoreCount", "prior_90d_cell_store_count"
                ),
                "featureSnapshotTime": _first_present(
                    listing, "featureSnapshotTime", "feature_snapshot_time"
                ),
            }
            self._state["candidates"].append(existing)
            if existing.get("reviewId"):
                self._state["siteReviews"].append(
                    {
                        "id": existing["reviewId"],
                        "candidateId": existing["id"],
                        "status": "pending",
                        "requestedByRoleId": "expansionManager",
                        "reviewerRoleIds": ["opsLead", "auditPm"],
                        "requestedAt": "2026-07-14T06:30:00Z",
                        "reasonRequired": True,
                    }
                )

        listing["status"] = "candidate"
        listing["candidateId"] = existing["id"]
        listing["convertedAt"] = listing.get("convertedAt") or _now()
        self._sync_listing_to_repo(listing_id)
        self._sync_candidate_to_repo(existing["id"])

        audit = self._audit(
            action="listing.convert",
            target_id=listing_id,
            actor_role_id=actor_role_id,
            actor_name=actor_name,
            correlation_id=correlation_id,
            metadata={"candidateId": existing["id"], "created": created},
        )
        result = {
            "listing": _copy(listing),
            "candidate": _copy(existing),
            "created": created,
            "auditEvent": audit,
            "candidateCount": len(
                [item for item in self._state["candidates"] if item.get("listingId") == listing_id]
            ),
            "correlationId": correlation_id,
            "expansionSteps": self._expansion_steps(selected_id=listing["heatZoneId"]),
        }
        self._save_write(write, result)
        return result

    def _saved_geocoded_address_record(self, normalized_address: str) -> str | None:
        """Return the canonical record that already saves this address's coordinates."""
        if not self._seed_fixtures and self._plain_read is None:
            self._load_listings()
            self._load_candidates()
        visible_tenant = self._tenant_id or "tenant-a"
        for kind in ("candidates", "listings"):
            for row in self._state[kind]:
                if row.get("tenantId", visible_tenant) != visible_tenant:
                    continue
                lat, lng = row.get("latitude"), row.get("longitude")
                if not all(
                    isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                    for v in (lat, lng)
                ):
                    continue
                provenance = row.get("geocodeProvenance")
                saved = [row.get("address")]
                if isinstance(provenance, dict):
                    saved.append(provenance.get("addressRaw"))
                if any(
                    isinstance(value, str)
                    and value.strip()
                    and _normalize_geocode_address(value) == normalized_address
                    for value in saved
                ):
                    return str(row.get("id") or kind)
        return None

    def _geocode_search_actor(self, actor_role_id: str, actor_name: str | None) -> str:
        if actor_role_id not in _GEOCODE_SEARCH_ROLES:
            raise PermissionError(f"role {actor_role_id!r} is not allowed to search addresses")
        if not isinstance(actor_name, str) or not actor_name.strip():
            raise NetworkListingPolicyError("AUTHENTICATED_ACTOR_REQUIRED")
        if not self._seed_fixtures:
            try:
                actor_name = str(uuid.UUID(actor_name))
                uuid.UUID(self._tenant_id or "")
            except ValueError as exc:
                raise NetworkListingPolicyError("CANONICAL_ACTOR_TENANT_REQUIRED") from exc
        return actor_name

    def admit_geocode_search(
        self, *, address: str, actor_role_id: str, actor_name: str | None
    ) -> dict[str, Any]:
        """Decide, without writing, whether this address may buy a lookup."""
        self._geocode_search_actor(actor_role_id, actor_name)
        trimmed = (address or "").strip()
        if len(trimmed) < _GEOCODE_MIN_QUERY_LENGTH:
            raise NetworkListingPolicyError(
                f"GEOCODE_QUERY_INVALID: address must be at least {_GEOCODE_MIN_QUERY_LENGTH} characters"
            )
        # #1418: a billable lookup is only for an address the tenant has not
        # already saved. Decide that from canonical state, never from a change
        # kind or previous address the caller sends.
        return {
            "address": trimmed,
            "savedRecordId": self._saved_geocoded_address_record(_normalize_geocode_address(trimmed)),
        }

    @_atomic_intake_submission
    def record_geocode_search_rejection(
        self,
        *,
        address: str,
        reason: str,
        actor_role_id: str,
        actor_name: str | None,
        correlation_id: str,
    ) -> dict[str, Any]:
        """Record a search that was refused or failed and so issued nothing."""
        return self._audit(
            action="geocode.search_rejected",
            target_id=correlation_id,
            actor_role_id=actor_role_id,
            actor_name=self._geocode_search_actor(actor_role_id, actor_name),
            correlation_id=correlation_id,
            metadata={"addressRaw": address, "reason": reason, "tenantId": self._tenant_id},
        )

    @_atomic_intake_submission
    def record_geocode_search(
        self,
        *,
        address: str,
        raw_payload: dict[str, Any],
        actor_role_id: str,
        actor_name: str | None,
        correlation_id: str,
    ) -> dict[str, Any]:
        """Issue the admissible rows of one completed lookup and audit it."""
        actor_name = self._geocode_search_actor(actor_role_id, actor_name)
        trimmed = address
        corr_id = correlation_id
        raw_rows: list[Any]
        if isinstance(raw_payload.get("results"), list):
            raw_rows = raw_payload["results"]
        elif isinstance(raw_payload.get("result"), dict):
            raw_rows = [raw_payload["result"]]
        else:
            raw_rows = []

        fallback_request_id = str(raw_payload.get("request_id") or corr_id).strip()
        fallback_observed_at = str(raw_payload.get("observed_at") or _now()).strip()
        fallback_provider = str(raw_payload.get("upstream") or "").strip()

        valid_rows: list[dict[str, Any]] = []
        rejected_count = 0
        for row in raw_rows:
            if not isinstance(row, dict):
                rejected_count += 1
                continue
            lat = row.get("latitude") if "latitude" in row else row.get("lat")
            lng = row.get("longitude") if "longitude" in row else (row.get("lng") if "lng" in row else row.get("lon"))
            if (
                not isinstance(lat, (int, float))
                or isinstance(lat, bool)
                or not isinstance(lng, (int, float))
                or isinstance(lng, bool)
                or not math.isfinite(lat)
                or not math.isfinite(lng)
                or not (-90.0 <= float(lat) <= 90.0)
                or not (-180.0 <= float(lng) <= 180.0)
            ):
                rejected_count += 1
                continue
            provider_id = str(row.get("provider_id") or row.get("provider") or fallback_provider).strip()
            if provider_id.lower() in _UNTRUSTED_GEOCODE_PROVIDERS:
                rejected_count += 1
                continue
            row_copy = _copy(row)
            row_copy["latitude"] = float(lat)
            row_copy["longitude"] = float(lng)
            row_copy["provider_id"] = provider_id
            row_copy["provider_request_id"] = str(
                row.get("provider_request_id") or row.get("request_id") or fallback_request_id
            ).strip()
            row_copy["observed_at"] = str(row.get("observed_at") or fallback_observed_at).strip()
            # The console assesses the same admin levels adoption will check.
            admin_city, admin_district = _geocode_admin_levels(row)
            row_copy["admin_city"], row_copy["admin_district"] = admin_city, admin_district
            valid_rows.append(row_copy)
            # Adoption only accepts results this service issued, and reads their
            # quality facts from here instead of trusting the browser's copy.
            row_confidence = row.get("confidence")
            issued_key = _geocode_result_key(
                tenant_id=self._tenant_id or "tenant-a",
                address=trimmed,
                provider=provider_id,
                provider_request_id=row_copy["provider_request_id"],
                latitude=row_copy["latitude"],
                longitude=row_copy["longitude"],
            )
            self._save_idempotency(
                "geocode_search_result",
                issued_key,
                {
                    "precision": str(row.get("precision") or row.get("geocode_precision") or "").strip(),
                    "confidence": (
                        float(row_confidence)
                        if isinstance(row_confidence, (int, float))
                        and not isinstance(row_confidence, bool)
                        and math.isfinite(row_confidence)
                        else None
                    ),
                    "observedAt": row_copy["observed_at"],
                    "adminCity": admin_city,
                    "adminDistrict": admin_district,
                    "formattedAddress": str(row.get("formatted_address") or "").strip(),
                    "searchCorrelationId": corr_id,
                },
                actor_subject_id=actor_name,
                request_sha256=issued_key,
            )

        self._audit(
            action="geocode.search",
            target_id=corr_id,
            actor_role_id=actor_role_id,
            actor_name=actor_name,
            correlation_id=corr_id,
            metadata={
                "addressRaw": trimmed,
                "billingGuard": "address_not_saved",
                "resultCount": len(valid_rows),
                "rejectedRowCount": rejected_count,
                "tenantId": self._tenant_id,
            },
        )
        return {
            "results": valid_rows,
            "rejectedRowCount": rejected_count,
            "request_id": fallback_request_id,
            "observed_at": fallback_observed_at,
            "correlationId": corr_id,
        }

    @_atomic_intake_submission
    def adopt_geocode(
        self,
        *,
        action: str,
        address_raw: str,
        heat_zone_id: str | None = None,
        candidate_id: str | None = None,
        selected: dict[str, Any] | None = None,
        flags: list[str] | None = None,
        requirement: str = "auto_selectable",
        review_reason: str | None = None,
        review_acknowledged: bool = False,
        risk_summary: str = "",
        actor_role_id: str,
        actor_name: str | None,
        idempotency_key: str | None,
        correlation_id: str | None,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        if actor_role_id not in _GEOCODE_ADOPT_ROLES:
            raise PermissionError(f"role {actor_role_id!r} is not allowed to adopt geocode coordinates")
        actor_name = self._require_actor(actor_name, actor_role_id)

        if action not in {"candidate_selected", "low_confidence_override", "search_rejected"}:
            raise NetworkListingPolicyError(f"INVALID_GEOCODE_ACTION: {action!r}")

        trimmed_address = (address_raw or "").strip()
        if not trimmed_address:
            raise NetworkListingPolicyError("GEOCODE_ADDRESS_REQUIRED")

        norm_flags = [str(f).strip() for f in (flags or []) if str(f).strip()]
        trimmed_reason = (review_reason or "").strip()
        trimmed_risk = (risk_summary or "").strip()
        trimmed_zone = (heat_zone_id or "").strip() or None
        trimmed_candidate_id = (candidate_id or "").strip() or None

        # The fingerprint names the adoption, not the attempt: a browser retry
        # rebuilds its audit timestamps, and the service never stores the
        # caller's observedAt (it reads the issued search result instead).
        fingerprint = {
            "action": action,
            "addressRaw": trimmed_address,
            "heatZoneId": trimmed_zone,
            "candidateId": trimmed_candidate_id,
            "selected": (
                {key: value for key, value in selected.items() if key != "observedAt"}
                if isinstance(selected, dict)
                else selected
            ),
            "flags": norm_flags,
            "requirement": requirement,
            "reviewReason": trimmed_reason or None,
            "reviewAcknowledged": bool(review_acknowledged),
            "riskSummary": trimmed_risk,
            "expectedVersion": expected_version,
        }
        write = self._prepare_write(
            "adopt_geocode", idempotency_key, actor_name, fingerprint, correlation_id
        )
        if write.replayed_response is not None:
            return {**write.replayed_response, "replayed": True}

        occurred_at = _now()
        corr_id = (correlation_id or "").strip() or f"corr-geocode-{uuid.uuid4().hex[:12]}"

        if action == "search_rejected":
            if selected is not None:
                raise NetworkListingPolicyError("GEOCODE_REJECTION_CANNOT_CARRY_COORDINATES")
            if len(trimmed_reason) < _GEOCODE_MIN_REVIEW_REASON_LENGTH:
                raise NetworkListingPolicyError(
                    f"GEOCODE_REVIEW_REQUIRED: rejection reason must be at least {_GEOCODE_MIN_REVIEW_REASON_LENGTH} characters"
                )
            receipt = {
                "action": "search_rejected",
                "addressRaw": trimmed_address,
                "formattedAddress": "",
                "provider": "",
                "providerRequestId": "",
                "precision": "",
                "confidence": None,
                "observedAt": occurred_at,
                "adoptedAt": occurred_at,
                "adoptedBy": actor_name,
                "actorRoleId": actor_role_id,
                "flags": norm_flags,
                "requirement": "explicit_review_required",
                "reviewReason": trimmed_reason,
                "reviewAcknowledged": True,
                "riskSummary": trimmed_risk,
                "correlationId": corr_id,
                "version": 0,
                "manualOverride": False,
            }
            audit = self._audit(
                action="geocode.search_rejected",
                target_id=trimmed_candidate_id or trimmed_zone or corr_id,
                actor_role_id=actor_role_id,
                actor_name=actor_name,
                correlation_id=corr_id,
                metadata={"addressRaw": trimmed_address, "reason": trimmed_reason},
            )
            result = {
                "status": "rejected",
                "created": False,
                "candidate": None,
                "listing": None,
                "geocodeReceipt": receipt,
                "version": 0,
                "auditEvent": audit,
                "correlationId": corr_id,
                "replayed": False,
            }
            self._save_write(write, result)
            return result

        # Validate selected candidate source & coordinates (fail closed).
        if not isinstance(selected, dict):
            raise NetworkListingPolicyError("GEOCODE_SOURCE_REQUIRED: selected candidate payload is required")
        lat = selected.get("latitude")
        lng = selected.get("longitude")
        if (
            not isinstance(lat, (int, float))
            or isinstance(lat, bool)
            or not isinstance(lng, (int, float))
            or isinstance(lng, bool)
            or not math.isfinite(lat)
            or not math.isfinite(lng)
            or not (-90.0 <= float(lat) <= 90.0)
            or not (-180.0 <= float(lng) <= 180.0)
        ):
            raise NetworkListingPolicyError("GEOCODE_SOURCE_REQUIRED: finite latitude and longitude are required")
        latitude = float(lat)
        longitude = float(lng)

        provider = str(selected.get("provider") or "").strip()
        provider_request_id = str(selected.get("providerRequestId") or "").strip()
        if not provider or provider.lower() in _UNTRUSTED_GEOCODE_PROVIDERS:
            raise NetworkListingPolicyError("GEOCODE_SOURCE_REQUIRED: trusted geocode provider is required")
        if not provider_request_id:
            raise NetworkListingPolicyError("GEOCODE_SOURCE_REQUIRED: providerRequestId is required")
        issued = self._idempotency_cache.get((
            "geocode_search_result",
            _geocode_result_key(
                tenant_id=self._tenant_id or "tenant-a",
                address=trimmed_address,
                provider=provider,
                provider_request_id=provider_request_id,
                latitude=latitude,
                longitude=longitude,
            ),
        ))
        if issued is None:
            raise NetworkListingPolicyError(
                "GEOCODE_SOURCE_REQUIRED: coordinates were not issued by a geocode search for this address"
            )
        precision = issued["precision"]
        confidence: float | None = issued["confidence"]
        if not precision:
            raise NetworkListingPolicyError("GEOCODE_SOURCE_REQUIRED: geocode precision is required")

        from modules.external_data.geo.pipeline import coordinates_in_market, normalize_address

        # Results issued before admin levels were kept have none to compare.
        admin_city = str(issued.get("adminCity") or "")
        admin_district = str(issued.get("adminDistrict") or "")
        admin_check = _geocode_admin_check(trimmed_address, admin_city, admin_district)
        if admin_check == "mismatch" and "admin_mismatch" not in norm_flags:
            norm_flags = [*norm_flags, "admin_mismatch"]
        searched_admin = normalize_address(trimmed_address)

        needs_review = (
            action == "low_confidence_override"
            or requirement == "explicit_review_required"
            or bool(norm_flags)
            or confidence is None
            or confidence < _GEOCODE_LOW_CONFIDENCE_THRESHOLD
            or precision.lower() not in _GEOCODE_PRECISE_TIERS
            or not coordinates_in_market(latitude, longitude)
        )
        if needs_review:
            if not review_acknowledged or len(trimmed_reason) < _GEOCODE_MIN_REVIEW_REASON_LENGTH or not trimmed_risk:
                raise NetworkListingPolicyError(
                    "GEOCODE_REVIEW_REQUIRED: explicit acknowledgement, risk summary, and review reason (>=10 chars) are required"
                )

        if not self._seed_fixtures:
            self._load_listings()
            self._load_candidates()

        visible_tenant = self._tenant_id or "tenant-a"
        # The provider's own text from the issued result, not the browser's copy.
        formatted_address = str(issued.get("formattedAddress") or trimmed_address).strip()
        observed_at = issued["observedAt"]
        h3_res_9 = _derive_h3_res_9(latitude, longitude, selected.get("h3Index"))
        manual_override = action == "low_confidence_override" or needs_review

        from modules.listing.domain.models import (
            CandidateSiteDraft,
            ListingDedupKey,
            ListingPipelineStatus,
        )
        from shared.domain.models import AddressLocation, CandidateSite, Listing

        existing_candidate: dict[str, Any] | None = None
        if trimmed_candidate_id is not None:
            for item in self._state["candidates"]:
                if item.get("id") == trimmed_candidate_id and (
                    self._tenant_id is None
                    or item.get("tenantId") == visible_tenant
                    or any(
                        lst.get("id") == item.get("listingId") and lst.get("tenantId") == visible_tenant
                        for lst in self._state["listings"]
                    )
                ):
                    existing_candidate = item
                    break
            if existing_candidate is None:
                raise NetworkListingNotFound(f"candidate {trimmed_candidate_id} not found")
            current_version = int(existing_candidate.get("geocodeVersion") or 1)
            if expected_version is not None and current_version != expected_version:
                raise NetworkListingConflict(
                    f"GEOCODE_VERSION_CONFLICT: expected version {expected_version}, got {current_version}"
                )
            next_version = current_version + 1
            created = False
            target_candidate_id = trimmed_candidate_id
            target_listing_id = str(existing_candidate.get("listingId") or "")
            target_zone_id = trimmed_zone or str(existing_candidate.get("heatZoneId") or "")
            existing_listing = self._listing(target_listing_id)
            self._refuse_cut_over_write(existing_listing)
            address_id = str(existing_listing.get("addressId") or f"ADDR-{target_listing_id}")
            prev_addr = self._repo_address(address_id)
            normalized_addr = _normalize_geocode_address(formatted_address)
            addr_obj = AddressLocation(
                address_id=address_id,
                raw_address=trimmed_address,
                normalized_address=normalized_addr,
                city=admin_city or searched_admin.city,
                district=admin_district or searched_admin.district,
                village=getattr(prev_addr, "village", "") if prev_addr else "",
                road=getattr(prev_addr, "road", "") if prev_addr else "",
                latitude=latitude,
                longitude=longitude,
                geocode_precision=precision,
                geocode_confidence=confidence,
                h3_res_8=getattr(prev_addr, "h3_res_8", "") if prev_addr else "",
                h3_res_9=h3_res_9,
                h3_res_10=getattr(prev_addr, "h3_res_10", "") if prev_addr else "",
                manual_override_flag=manual_override,
                tenant_id=visible_tenant,
                revision=next_version,
            )
            listing_dict = {
                **existing_listing,
                "address": formatted_address,
                "latitude": latitude,
                "longitude": longitude,
                "geocodeConfidence": confidence,
                "geocodePrecision": precision,
                "h3Index": h3_res_9 or None,
                "tenantId": visible_tenant,
            }
            provenance = {
                "action": action,
                "addressRaw": trimmed_address,
                "formattedAddress": formatted_address,
                "adminCity": admin_city,
                "adminDistrict": admin_district,
                "adminCheck": admin_check,
                "provider": provider,
                "providerRequestId": provider_request_id,
                "precision": precision,
                "confidence": confidence,
                "observedAt": observed_at,
                "adoptedAt": occurred_at,
                "adoptedBy": actor_name,
                "actorRoleId": actor_role_id,
                "flags": norm_flags,
                "requirement": "explicit_review_required" if needs_review else "auto_selectable",
                "reviewReason": trimmed_reason if needs_review else None,
                "reviewAcknowledged": bool(review_acknowledged),
                "riskSummary": trimmed_risk,
                "correlationId": corr_id,
                "version": next_version,
                "manualOverride": manual_override,
            }
            candidate_dict = {
                **existing_candidate,
                "address": formatted_address,
                "heatZoneId": target_zone_id,
                "latitude": latitude,
                "longitude": longitude,
                "geocodeConfidence": confidence,
                "geocodePrecision": precision,
                "geocodeVersion": next_version,
                "h3Index": h3_res_9 or None,
                "geocodeProvenance": provenance,
            }
            if self._listing_repository is not None:
                lst_obj, _, key_obj = self._dict_to_listing(listing_dict)
                key_obj = ListingDedupKey(
                    source_id=lst_obj.source_id,
                    source_listing_id=lst_obj.source_listing_id,
                    normalized_address=addr_obj.normalized_address,
                    rent_amount=lst_obj.rent_amount,
                    area_ping=lst_obj.area_ping,
                )
                self._listing_repository.save_listing(lst_obj, addr_obj, key_obj)
                previous = self._listing_repository.get_candidate(target_candidate_id)
                if previous is not None:
                    cand_obj = replace(previous, address=addr_obj, heat_zone_id=target_zone_id)
                else:
                    cand_obj = replace(self._dict_to_candidate(candidate_dict), address=addr_obj)
                self._listing_repository.save_candidate(cand_obj)
                self._save_listing_metadata(target_listing_id, {"tenantId": visible_tenant, "heatZoneId": target_zone_id})
                self._save_candidate_metadata(target_candidate_id, {"geocodeProvenance": provenance})
            for idx, row in enumerate(self._state["listings"]):
                if row.get("id") == target_listing_id:
                    self._state["listings"][idx] = listing_dict
                    break
            for idx, row in enumerate(self._state["candidates"]):
                if row.get("id") == target_candidate_id:
                    self._state["candidates"][idx] = candidate_dict
                    break
        else:
            if not trimmed_zone:
                raise NetworkListingPolicyError("GEOCODE_HEAT_ZONE_REQUIRED: heatZoneId is required to create a candidate")
            created = True
            next_version = 1
            suffix = uuid.uuid4().hex[:10]
            target_listing_id = f"L-GEO-{suffix}"
            target_candidate_id = f"CS-GEO-{suffix}"
            address_id = f"ADDR-GEO-{suffix}"
            target_zone_id = trimmed_zone
            normalized_addr = _normalize_geocode_address(formatted_address)
            addr_obj = AddressLocation(
                address_id=address_id,
                raw_address=trimmed_address,
                normalized_address=normalized_addr,
                city=admin_city or searched_admin.city,
                district=admin_district or searched_admin.district,
                latitude=latitude,
                longitude=longitude,
                geocode_precision=precision,
                geocode_confidence=confidence,
                h3_res_9=h3_res_9,
                manual_override_flag=manual_override,
                tenant_id=visible_tenant,
                revision=next_version,
            )
            listing_dict = {
                "id": target_listing_id,
                "addressId": address_id,
                "tenantId": visible_tenant,
                "sourceId": provider,
                "sourceListingId": provider_request_id,
                "heatZoneId": target_zone_id,
                "address": formatted_address,
                "status": "candidate",
                "rentPerMonth": 0.0,
                "areaPing": 0.0,
                "floor": "",
                "frontageMeters": None,
                "listingConfidence": None,
                "listingConfidenceProvenance": None,
                "geocodeConfidence": confidence,
                "geocodePrecision": precision,
                "latitude": latitude,
                "longitude": longitude,
                "h3Index": h3_res_9 or None,
                "hardRuleFailures": None,
                "candidateId": target_candidate_id,
                "convertedAt": occurred_at,
                "sourceEvidence": [f"EV-{target_listing_id}-geocode"],
                "firstSeenAt": observed_at,
            }
            provenance = {
                "action": action,
                "addressRaw": trimmed_address,
                "formattedAddress": formatted_address,
                "adminCity": admin_city,
                "adminDistrict": admin_district,
                "adminCheck": admin_check,
                "provider": provider,
                "providerRequestId": provider_request_id,
                "precision": precision,
                "confidence": confidence,
                "observedAt": observed_at,
                "adoptedAt": occurred_at,
                "adoptedBy": actor_name,
                "actorRoleId": actor_role_id,
                "flags": norm_flags,
                "requirement": "explicit_review_required" if needs_review else "auto_selectable",
                "reviewReason": trimmed_reason if needs_review else None,
                "reviewAcknowledged": bool(review_acknowledged),
                "riskSummary": trimmed_risk,
                "correlationId": corr_id,
                "version": next_version,
                "manualOverride": manual_override,
            }
            unmeasured_flags = ["HARD_RULE_UNMEASURED", "RENT_UNMEASURED", "AREA_UNMEASURED"]
            candidate_dict = {
                "id": target_candidate_id,
                "tenantId": visible_tenant,
                "listingId": target_listing_id,
                "heatZoneId": target_zone_id,
                "title": formatted_address,
                "address": formatted_address,
                "status": "missingdata",
                "score": None,
                "recommendation": None,
                "modelVersion": None,
                "datasetSnapshotId": None,
                "reviewId": None,
                "missingData": list(unmeasured_flags),
                "feasibilityFlags": list(unmeasured_flags),
                "latitude": latitude,
                "longitude": longitude,
                "geocodeConfidence": confidence,
                "geocodePrecision": precision,
                "geocodeVersion": next_version,
                "h3Index": h3_res_9 or None,
                "geocodeProvenance": provenance,
            }
            if self._listing_repository is not None:
                lst_obj = Listing(
                    listing_id=target_listing_id,
                    source_listing_id=provider_request_id,
                    source_id=provider,
                    address_id=address_id,
                    listing_status="candidate",
                    rent_amount=0.0,
                    area_ping=0.0,
                    floor="",
                    frontage_m=0.0,
                    confidence=None,
                    snapshot_id="",
                    tenant_id=visible_tenant,
                )
                key_obj = ListingDedupKey(
                    source_id=provider,
                    source_listing_id=provider_request_id,
                    normalized_address=normalized_addr,
                    rent_amount=0.0,
                    area_ping=0.0,
                )
                self._listing_repository.save_listing(lst_obj, addr_obj, key_obj)
                cand_site = CandidateSite(
                    candidate_site_id=target_candidate_id,
                    listing_id=target_listing_id,
                    address_id=address_id,
                    target_format_code="",
                    site_status="missingdata",
                )
                cand_obj = CandidateSiteDraft(
                    listing=lst_obj,
                    address=addr_obj,
                    candidate_site=cand_site,
                    feasibility_flags=tuple(unmeasured_flags),
                    heat_zone_id=target_zone_id,
                    listing_source=provider,
                    status=ListingPipelineStatus.CANDIDATE,
                    score=None,
                    recommendation=None,
                    model_version=None,
                    dataset_snapshot_id=None,
                    review_id=None,
                )
                self._listing_repository.save_candidate(cand_obj)
                self._save_listing_metadata(
                    target_listing_id,
                    {
                        "tenantId": visible_tenant,
                        "status": "candidate",
                        "heatZoneId": target_zone_id,
                        "frontageMeters": None,
                        "hardRuleFailures": None,
                        "candidateId": target_candidate_id,
                        "convertedAt": occurred_at,
                        "sourceEvidence": [f"EV-{target_listing_id}-geocode"],
                        "firstSeenAt": observed_at,
                    },
                    initialize_scope=True,
                )
                self._save_candidate_metadata(
                    target_candidate_id,
                    {
                        "title": formatted_address,
                        "score": None,
                        "recommendation": None,
                        "modelVersion": None,
                        "datasetSnapshotId": None,
                        "missingData": list(unmeasured_flags),
                        "reviewId": None,
                        "geocodeProvenance": provenance,
                    },
                )
            self._state["listings"].append(listing_dict)
            self._state["candidates"].append(candidate_dict)

        audit = self._audit(
            action="geocode.adopt",
            target_id=target_candidate_id,
            actor_role_id=actor_role_id,
            actor_name=actor_name,
            correlation_id=corr_id,
            metadata={
                "listingId": target_listing_id,
                "heatZoneId": target_zone_id,
                "provider": provider,
                "providerRequestId": provider_request_id,
                "precision": precision,
                "confidence": confidence,
                "version": next_version,
                "created": created,
                "manualOverride": manual_override,
            },
        )
        result = {
            "status": "adopted",
            "created": created,
            "candidate": _copy(candidate_dict),
            "listing": _copy(listing_dict),
            "geocodeReceipt": _copy(provenance),
            "version": next_version,
            "auditEvent": audit,
            "correlationId": corr_id,
            "replayed": False,
        }
        self._save_write(write, result)
        return result

    def _action_listing(self, listing_id: str) -> dict[str, Any]:
        records = self._state.get("listings")
        if not isinstance(records, list) or any(not isinstance(row, dict) for row in records):
            raise NetworkListingPolicyError("LISTING_COLLECTION_UNAVAILABLE")
        matches = [row for row in records if row.get("id") == listing_id]
        if not matches:
            raise NetworkListingNotFound(listing_id)
        if len(matches) != 1:
            raise NetworkListingConflict("AMBIGUOUS_LISTING_ID")
        record = matches[0]
        if self._tenant_id is not None and record.get("tenantId") not in (None, self._tenant_id):
            raise PermissionError("TENANT_SCOPE_DENIED")
        return record

    def _authorize_listing_write(
        self, records: list[dict[str, Any]], authorize_existing: Callable[[dict[str, Any]], None] | None,
    ) -> None:
        if authorize_existing is None and not self._seed_fixtures:
            raise NetworkListingPolicyError("LISTING_SCOPE_CONTEXT_REQUIRED")
        if authorize_existing is not None:
            self._lock_cut_over_policy(records[0])
            for record in records:
                authorize_existing(_copy(record))

    def _listing_write_records(
        self, action: str, key: str | None, actor: str, ids: list[str], *,
        authorize_intake: Callable[[dict[str, Any]], None] | None = None,
    ) -> list[dict[str, Any]]:
        lookup_key = key.strip() if key and (action == "merge" or not self._seed_fixtures) else key
        cached = self._idempotency_cache.get((action, hashlib.sha256(actor.encode()).hexdigest() + ":" + lookup_key)) if lookup_key else None
        if cached is not None:
            # Authorize the durable receipt's actual resources before exposing
            # it or rejecting a changed fingerprint. Never choose new body IDs
            # as the authority for an existing logical operation.
            if action == "decide_intake":
                if not isinstance(cached, dict) or not isinstance(cached.get("id"), str) or not cached["id"]:
                    raise NetworkListingPolicyError("REPLAY_RECEIPT_UNAVAILABLE")
                if authorize_intake is None and not self._seed_fixtures:
                    raise NetworkListingPolicyError("INTAKE_SCOPE_CONTEXT_REQUIRED")
                current_intake = self._listing_intake(cached["id"])
                if authorize_intake is not None:
                    authorize_intake(_copy(current_intake))
                events = cached.get("auditEvents")
                event = events[-1] if isinstance(events, list) and events else None
                metadata = event.get("metadata") if isinstance(event, dict) else None
                decision = metadata.get("decision") if isinstance(metadata, dict) else None
                if (not isinstance(decision, str)
                        or decision not in {"create", "revise", "duplicate", "quarantine", "reject"}
                        or event.get("action") != f"intake.decide.{decision}"
                        or event.get("targetId") != cached["id"]):
                    raise NetworkListingPolicyError("REPLAY_RECEIPT_UNAVAILABLE")
                ids = []
                if decision in {"create", "revise", "duplicate"}:
                    target_id = metadata.get("targetListingId")
                    match = cached.get("matchResult")
                    if (not isinstance(target_id, str) or not target_id
                            or not isinstance(match, dict) or match.get("targetListingId") != target_id):
                        raise NetworkListingPolicyError("REPLAY_RECEIPT_UNAVAILABLE")
                    ids = [target_id]
            else:
                fields = ("source", "target") if action == "merge" else ("listing",)
                if any(not isinstance(cached.get(name), dict) or not isinstance(cached[name].get("id"), str) for name in fields):
                    raise NetworkListingPolicyError("REPLAY_RECEIPT_UNAVAILABLE")
                ids = [cached[name]["id"] for name in fields]
        if action == "decide_intake" and ids:
            self._load_listings()
        return [self._action_listing(listing_id) for listing_id in ids]

    def _check_listing_revision(self, record: dict[str, Any], if_match: str | None) -> None:
        # Fixture compatibility is explicit. An absent canonical revision is
        # unavailable, never an invented version 1 or a successful SQL CAS.
        revision = record.get("version")
        if self._seed_fixtures and revision is None and if_match is None:
            return
        if if_match is None:
            raise NetworkListingPreconditionRequired("PRECONDITION_REQUIRED")
        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
            raise NetworkListingVersionUnavailable("LISTING_VERSION_UNAVAILABLE")
        if if_match != f'W/"{revision}"':
            raise NetworkListingConflict("VERSION_CONFLICT")

    def _guard_listing_hold(self, record: dict[str, Any]) -> None:
        for hold_field in LEGAL_HOLD_FIELDS:
            value = record.get(hold_field)
            if hold_field in record and not isinstance(value, bool):
                raise NetworkListingPolicyError("LEGAL_HOLD_STATE_UNAVAILABLE")
            if value is True:
                raise NetworkListingConflict("LEGAL_HOLD_CONFLICT")
        if not self._seed_fixtures and not any(isinstance(record.get(name), bool) for name in LEGAL_HOLD_FIELDS):
            raise NetworkListingPolicyError("LEGAL_HOLD_STATE_UNAVAILABLE")

    def _guard_listing_retention(self, record: dict[str, Any]) -> None:
        if str(record.get("status", "")).upper() == "ARCHIVED" or record.get("mergedIntoId"):
            raise NetworkListingConflict("LISTING_TERMINAL")
        self._guard_listing_hold(record)
        candidates = self._state.get("candidates")
        if not isinstance(candidates, list) or any(
            not isinstance(candidate, dict) or not isinstance(candidate.get("id"), str)
            or not candidate["id"] or not isinstance(candidate.get("listingId"), str)
            or not candidate["listingId"] for candidate in candidates
        ):
            raise NetworkListingPolicyError("CANDIDATE_DEPENDENCIES_UNAVAILABLE")
        direct_id = record.get("candidateId")
        if direct_id is not None and (not isinstance(direct_id, str) or not direct_id):
            raise NetworkListingPolicyError("CANDIDATE_DEPENDENCIES_UNAVAILABLE")
        if direct_id or any(candidate["listingId"] == record["id"] for candidate in candidates):
            # The identity executor's candidate-disposition plan is not owned
            # by this legacy evidence-marker action. Do not silently reassign.
            raise NetworkListingConflict("CANDIDATE_DISPOSITION_REQUIRED")

    def merge_listing(
        self,
        *,
        source_listing_id: str,
        target_listing_id: str,
        reason: str,
        risk_summary: str | None = None,
        risk_acknowledged: bool = False,
        actor_role_id: str,
        actor_name: str | None,
        idempotency_key: str | None,
        correlation_id: str | None,
        if_match: str | None = None,
        target_if_match: str | None = None,
        authorize_existing: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        # Server-side role check
        actor_name = self._require_actor(actor_name, actor_role_id)
        if not self._seed_fixtures:
            self._load_listings()
            self._load_candidates()
            self._load_idempotency_cache()
        source, target = self._listing_write_records("merge", idempotency_key, actor_name,
                                                    [source_listing_id, target_listing_id])
        self._authorize_listing_write([source, target], authorize_existing)
        allowed_roles = {"expansionManager", "expansion-manager", "siteReviewer", "site_reviewer", "executive", "data_owner"}
        if actor_role_id not in allowed_roles:
            raise NetworkListingPolicyError(f"role {actor_role_id!r} is not allowed to merge listing")
        self._guard_listing_hold(source)
        self._guard_listing_hold(target)

        governed_key = _require_governed_write_context(
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            action_label="merge listing",
        )

        reason = reason.strip()
        if not reason:
            raise NetworkListingPolicyError("merge reason is required")

        risk_summary_text = _require_acknowledged_risk(
            risk_summary=risk_summary,
            risk_acknowledged=risk_acknowledged,
            action_label="merge listing",
        )

        write = self._prepare_write("merge", governed_key, actor_name,
                                    {"source_listing_id": source_listing_id, "target_listing_id": target_listing_id, "reason": reason, "risk_summary": risk_summary, "risk_acknowledged": risk_acknowledged, "if_match": if_match, "target_if_match": target_if_match}, correlation_id)
        if write.replayed_response is not None:
            return write.replayed_response

        self._refuse_cut_over_write(source, target)

        # Same-key replay has already returned its receipt; a new request
        # preserves the established terminal explanation without another write.
        merged_into = source.get("mergedIntoId")
        if merged_into:
            raise NetworkListingConflict(
                f"{source_listing_id} is already merged into {merged_into} and cannot be merged again"
            )
        self._check_listing_revision(source, if_match)
        self._check_listing_revision(target, target_if_match)
        self._guard_listing_retention(source)
        self._guard_listing_retention(target)
        if source_listing_id == target_listing_id:
            raise NetworkListingConflict("source and target listing must be different")
        if source.get("duplicateOfId") != target_listing_id or target.get("duplicateOfId"):
            raise NetworkListingConflict("EXACT_DUPLICATE_TARGET_REQUIRED")
        for record in (source, target):
            for evidence_field in ("sourceEvidence", "mergedSourceListingIds"):
                values = record.get(evidence_field, [])
                if not isinstance(values, list) or any(not isinstance(value, str) or not value for value in values):
                    raise NetworkListingPolicyError("LISTING_EVIDENCE_UNAVAILABLE")
        source_before_status = source.get("status")
        source_before_version = source.get("version")
        target_before_version = target.get("version")
        target_before_evidence = list(target.get("sourceEvidence", []))

        source_evidence = list(source.get("sourceEvidence", []))
        target["sourceEvidence"] = _dedupe(list(target.get("sourceEvidence", [])) + source_evidence)
        target["mergedSourceListingIds"] = _dedupe(
            list(target.get("mergedSourceListingIds", [])) + [source_listing_id]
        )
        target["mergeReason"] = reason
        target["mergedAt"] = target.get("mergedAt") or _now()
        source["status"] = "duplicate"
        source["duplicateOfId"] = target_listing_id
        source["mergedIntoId"] = target_listing_id
        source["mergedAt"] = source.get("mergedAt") or _now()
        source["mergeReason"] = reason
        self._sync_listing_to_repo(source_listing_id)
        self._sync_listing_to_repo(target_listing_id)

        audit = self._audit(
            action="listing.merge",
            target_id=target_listing_id,
            actor_role_id=actor_role_id,
            actor_name=actor_name,
            correlation_id=correlation_id,
            metadata={
                "sourceListingId": source_listing_id,
                "targetListingId": target_listing_id,
                # The operator's own words, recorded alongside the disclosure
                # they acknowledged; archive does the same.
                "reason": reason,
                "sourceEvidenceRetained": len(source_evidence),
                "targetEvidenceCount": len(target["sourceEvidence"]),
                "before": {
                    "sourceStatus": source_before_status,
                    "targetEvidenceCount": len(target_before_evidence),
                    "sourceVersion": source_before_version,
                    "targetVersion": target_before_version,
                },
                "after": {
                    "sourceStatus": "duplicate",
                    "targetEvidenceCount": len(target["sourceEvidence"]),
                    "sourceVersion": source.get("version"),
                    "targetVersion": target.get("version"),
                },
                "riskSummary": risk_summary_text,
                "riskAcknowledged": True,
                "effectSummary": (
                    f"Merge source {source_listing_id} into target {target_listing_id}."
                ),
            },
        )
        result = {
            "source": _copy(source),
            "target": _copy(target),
            "actorSubjectId": actor_name,
            "actorRoleId": actor_role_id,
            "idempotencyKey": governed_key,
            "sourceEvidenceRetained": _copy(source_evidence),
            "auditEvent": audit,
            "correlationId": correlation_id,
            "expansionSteps": self._expansion_steps(selected_id=target["heatZoneId"]),
        }
        self._save_write(write, result)
        return result

    def archive_listing(
        self,
        *,
        listing_id: str,
        reason: str,
        actor_role_id: str,
        actor_name: str | None,
        idempotency_key: str | None,
        correlation_id: str | None,
        if_match: str | None = None,
        authorize_existing: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        # Server-side role check
        actor_name = self._require_actor(actor_name, actor_role_id)
        if not self._seed_fixtures:
            self._load_listings()
            self._load_candidates()
            self._load_idempotency_cache()
        listing, = self._listing_write_records("archive", idempotency_key, actor_name, [listing_id])
        self._authorize_listing_write([listing], authorize_existing)
        allowed_roles = {"expansionManager", "expansion-manager", "siteReviewer", "site_reviewer", "executive", "data_owner"}
        if actor_role_id not in allowed_roles:
            raise NetworkListingPolicyError(f"role {actor_role_id!r} is not allowed to archive listing")
        self._guard_listing_hold(listing)

        reason = reason.strip()
        if not reason:
            raise NetworkListingPolicyError("archive reason is required")

        write = self._prepare_write("archive", idempotency_key, actor_name,
                                    {"listing_id": listing_id, "reason": reason, "if_match": if_match}, correlation_id)
        if write.replayed_response is not None:
            return write.replayed_response

        self._refuse_cut_over_write(listing)
        self._check_listing_revision(listing, if_match)
        self._guard_listing_retention(listing)
        before_status = listing.get("status")
        before_version = listing.get("version")

        listing["status"] = "archived"
        listing["archivedReason"] = reason
        listing["archivedAt"] = listing.get("archivedAt") or _now()
        self._sync_listing_to_repo(listing_id)

        audit = self._audit(
            action="listing.archive",
            target_id=listing_id,
            actor_role_id=actor_role_id,
            actor_name=actor_name,
            correlation_id=correlation_id,
            metadata={
                "reason": reason,
                "hardRuleFailures": _copy(listing.get("hardRuleFailures")),
                "sourceEvidenceCount": (len(listing["sourceEvidence"])
                                        if isinstance(listing.get("sourceEvidence"), list) else None),
                "before": {
                    "status": before_status,
                    "version": before_version,
                },
                "after": {
                    "status": "archived",
                    "version": listing.get("version"),
                },
                "effectSummary": f"Archive listing {listing_id}. Reason: {reason}",
            },
        )
        result = {
            "listing": _copy(listing),
            "actorSubjectId": actor_name,
            "actorRoleId": actor_role_id,
            "idempotencyKey": write.key.split(":", 1)[1] if write.key else None,
            "auditEvent": audit,
            "correlationId": correlation_id,
            "expansionSteps": self._expansion_steps(selected_id=listing["heatZoneId"]),
        }
        self._save_write(write, result)
        return result

    @_atomic_intake_submission
    def submit_intake(
        self,
        *,
        url: str,
        heat_zone_id: str | None,
        actor_role_id: str,
        actor_name: str | None,
        idempotency_key: str | None,
        correlation_id: str | None,
        job_queue: Any | None = None,
        async_intake: bool = False,
        tenant_id: str | None = None,
        authorize_existing: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        actor_name = self._require_actor(actor_name, actor_role_id)
        tenant_id = self._require_tenant(tenant_id)
        write = self._prepare_write("submit_intake", idempotency_key, actor_name,
                                    {"url": url.strip(), "heat_zone_id": heat_zone_id, "async_intake": async_intake}, correlation_id)
        if write.replayed_response is not None:
            current = self._listing_intake(write.replayed_response["id"])
            if authorize_existing is not None:
                authorize_existing(_copy(current))
            elif not self._seed_fixtures:
                raise NetworkListingPolicyError("INTAKE_SCOPE_CONTEXT_REQUIRED")
            return write.replayed_response

        # Only an exact actor-bound historical receipt can return above. A
        # new key, even for the same URL, is not a replay and must not create
        # another Intake/workflow/job or reserve a new legacy receipt.
        raise NetworkListingPolicyError(
            "LEGACY_URL_CREATE_RETIRED: use POST /api/v1/canonical-intakes "
            "with an explicit reason and scope"
        )

    def list_intakes(
        self,
        selected_heat_zone_id: str | None = None,
        *,
        tenant_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if self._plain_read is None:
            self._load_intakes()
        self._state.setdefault("assistedIntakes", [])
        intakes = self._state["assistedIntakes"]
        visible_tenant = tenant_id.strip() if tenant_id and tenant_id.strip() else self._tenant_id
        if visible_tenant is not None:
            intakes = [item for item in intakes if item.get("tenantId") == visible_tenant]
        if selected_heat_zone_id is not None:
            intakes = [item for item in intakes if item.get("heatZoneId") == selected_heat_zone_id]
        return _copy(intakes)

    def get_intake(self, intake_id: str) -> dict[str, Any]:
        if self._plain_read is None:
            self._load_intakes()
        self._state.setdefault("assistedIntakes", [])
        for intake in self._state["assistedIntakes"]:
            if intake["id"] == intake_id:
                return _copy(intake)
        raise NetworkListingNotFound(f"assisted intake record {intake_id} not found")

    def read_intakes(self, intake_id: str | None = None, *, selected_heat_zone_id: str | None = None,
                     tenant_id: str | None = None) -> tuple[list[dict[str, Any]], Callable[..., dict[str, RetryState]]]:
        """One case or the list, with ``retry_availability`` of the same read.

        The live composition loads the whole tenant for every call to this
        service. A reader that needs both would otherwise load it twice.
        """
        rows = ([self.get_intake(intake_id)] if intake_id is not None
                else self.list_intakes(selected_heat_zone_id, tenant_id=tenant_id))
        return rows, self.retry_availability

    @staticmethod
    def _linked_job(intake: dict[str, Any], tenant_id: str, read_job: Callable[[str], Any]) -> Any:
        """The recorded job of a case, refused unless the job names the same case and tenant."""
        job = read_job(intake["jobId"])
        if (job is None or job.payload.get("tenant_id") != tenant_id
                or job.payload.get("intake_id") != intake["id"]):
            raise NetworkListingPolicyError("INTAKE_JOB_BINDING_REQUIRED")
        return job

    def _retryable_job(self, intake: dict[str, Any], tenant_id: str, job_queue: Any,
                       read_job: Callable[[str], Any] | None = None) -> Any | None:
        """The one rule for which case ``retry_intake`` takes; every refusal is raised.

        Returns the job to replay, or None for a case that has none and is
        processed again in place. It writes nothing and takes no lock, so
        ``retry_availability`` asks the same question for the readers, with
        ``read_job`` answering from the jobs it has already read together.
        """
        prepare_async = getattr(self._intakes, "prepare_async_submission", None)
        intake_id = intake["id"]
        # A worker stopped by the cutover leaves the case in its last stage. Only
        # its durable job, checked below, can then tell a dead case from a running one.
        unfinished = (prepare_async is not None and bool(intake.get("jobId"))
                      and intake["stage"] in _UNFINISHED_JOB_STAGES)
        if not unfinished and intake["stage"] not in {"FAILED", "READY", "NEEDS_REVIEW", "AWAITING_ASSISTED_ENTRY"}:
            raise NetworkListingConflict(f"intake {intake_id} is in stage {intake['stage']} and cannot be retried")

        if prepare_async is None:
            if job_queue is None or not intake.get("idempotencyKey"):
                return None
            return job_queue.get_by_idempotency_key(intake["idempotencyKey"])
        if intake.get("jobId"):
            from shared.jobs.queue import JobStatus

            prepare_async(job_queue)
            job = self._linked_job(intake, tenant_id, read_job or job_queue.get)
            if job.status != JobStatus.FAILED and (unfinished or job.status != JobStatus.PARTIAL):
                raise NetworkListingConflict("INTAKE_JOB_NOT_RETRYABLE")
            if (intake.get("failure") or {}).get("retryable") is False:
                raise NetworkListingConflict("INTAKE_FAILURE_NOT_RETRYABLE")
            return job

        from modules.external_data.application.assisted_intake import resolve_source_policy

        if resolve_source_policy(intake["originalUrl"]).policy == "APPROVED_RETRIEVAL":
            from modules.listing.application.intake_workflow_bootstrap import (
                IntakeWorkflowUnavailable,
            )

            raise IntakeWorkflowUnavailable("Canonical retry requires its linked durable retrieval job")
        return None

    def _read_linked_jobs(self, intakes: list[dict[str, Any]], job_queue: Any) -> Callable[[str], Any]:
        """Read every linked job together; the returned reader decodes one, or raises what stopped the read."""
        self._intakes.prepare_async_submission(job_queue)
        job_ids = sorted({intake["jobId"] for intake in intakes if intake.get("jobId")})
        rows: dict[str, Any] = {}
        for start in range(0, len(job_ids), _JOB_READ_BATCH):
            batch = job_ids[start:start + _JOB_READ_BATCH]
            marks = ", ".join("?" * len(batch))  # Only placeholders; every value is bound.
            rows.update((row["job_id"], row) for row in job_queue._engine.query(
                f"SELECT * FROM durable_jobs WHERE job_id IN ({marks})", tuple(batch)))  # nosec B608
        return lambda job_id: job_queue._row_to_record(rows[job_id]) if job_id in rows else None

    def retry_availability(self, intakes: list[dict[str, Any]], *, tenant_id: str,
                           job_queue: Any | None = None) -> dict[str, RetryState]:
        """Say for each given case whether ``retry_intake`` would take it now.

        The rows are those of ``read_intakes``, as stored and not masked. The
        answer joins the job rule and the source's cutover, the two refusals
        that depend on the case. A case without a durable job is never offered,
        and None means its job or the cutover flag could not be read. All jobs
        are read together and each source is decided once, so the number of
        reads does not follow the number of cases. Outside a transaction the
        flag is read without a lock: this never waits for a flag change, and
        the command decides again under the lock.
        """
        from modules.listing.application.intake_workflow_bootstrap import IntakeWorkflowUnavailable
        from shared.jobs.queue import JobStatus

        if getattr(self._intakes, "prepare_async_submission", None) is None:
            return {intake["id"]: RetryState(False, _recorded_failure(intake)) for intake in intakes}
        try:
            read_job = self._read_linked_jobs(intakes, job_queue)
        except Exception as exc:
            unread = exc

            def read_job(_: str) -> Any:
                raise unread
        stopped: dict[Any, bool | None] = {}

        def source_stopped(source_id: Any) -> bool | None:
            if source_id not in stopped:
                try:
                    stopped[source_id] = self._cut_over({"sourceId": source_id})
                except NetworkListingWriteUnavailable:
                    _LOGGER.exception("retry availability is unknown: the cutover flag could not be read")
                    stopped[source_id] = None
            return stopped[source_id]

        states: dict[str, RetryState] = {}
        for intake in intakes:
            available: bool | None
            failed: bool | None = _recorded_failure(intake)
            try:
                if intake.get("jobId"):
                    # Rows settled before ``accept_parsed_fields`` may still hold the earlier failure.
                    status = self._linked_job(intake, tenant_id, read_job).status
                    failed = status == JobStatus.FAILED or (failed and status != JobStatus.SUCCEEDED)
            except NetworkListingPolicyError:
                pass  # Another case's job says nothing about this one.
            except Exception:
                failed = None
            try:
                available = self._retryable_job(intake, tenant_id, job_queue, read_job) is not None
            except (NetworkListingConflict, NetworkListingPolicyError, IntakeWorkflowUnavailable):
                available = False
            except Exception:
                _LOGGER.exception("retry availability is unknown (intake_id=%s)", intake["id"])
                available = None
            if available:
                moved = source_stopped(intake.get("sourceId"))
                available = None if moved is None else not moved
            states[intake["id"]] = RetryState(available, failed)
        return states

    @_atomic_intake_submission
    def correct_intake(
        self,
        *,
        intake_id: str,
        fields: dict[str, Any],
        reason: str | None,
        risk_summary: str | None = None,
        risk_acknowledged: bool = False,
        actor_role_id: str,
        actor_name: str | None,
        idempotency_key: str | None,
        correlation_id: str | None,
        authorize_existing: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        # Server-side role check
        actor_name = self._require_actor(actor_name, actor_role_id)
        allowed_roles = {"expansionStaff", "expansion_user", "expansionManager", "expansion-manager", "dataSteward", "data_owner", "site_reviewer", "executive"}
        if actor_role_id not in allowed_roles:
            raise NetworkListingPolicyError(f"role {actor_role_id!r} is not allowed to correct intake")

        governed_key = _require_governed_write_context(
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            action_label="correct intake",
        )
        write = self._prepare_write("correct_intake", governed_key, actor_name,
                                    {"intake_id": intake_id, "fields": fields, "reason": reason, "risk_summary": risk_summary, "risk_acknowledged": risk_acknowledged}, correlation_id)
        if write.replayed_response is not None:
            return write.replayed_response

        risk_summary_text = _require_acknowledged_risk(
            risk_summary=risk_summary,
            risk_acknowledged=risk_acknowledged,
            action_label="correct intake",
        )

        intake = self._listing_intake(intake_id)
        self._refuse_cut_over_write(intake)

        from modules.external_data.application.assisted_intake import (
            IDENTITY_FIELDS,
            content_fingerprint,
            effective_fields,
            match_listing,
        )

        requires_reason = False
        for key in fields:
            if key in IDENTITY_FIELDS:
                requires_reason = True
                break
        if requires_reason and (not reason or not reason.strip()):
            raise NetworkListingPolicyError("reason is required for modifying identity-affecting fields")

        corrections_made = []
        before_after_changes = []
        for key, val in fields.items():
            if key not in intake["parsedFields"]:
                intake["parsedFields"][key] = {
                    "key": key,
                    "label": key,
                    "sourceValue": None,
                    "normalizedValue": None,
                    "correctedValue": None,
                    "correctionReason": None,
                    "identity": key in IDENTITY_FIELDS,
                    "lowConfidence": False,
                }

            before_val = intake["parsedFields"][key].get("correctedValue") or intake["parsedFields"][key].get("normalizedValue")
            intake["parsedFields"][key]["correctedValue"] = val
            intake["parsedFields"][key]["correctionReason"] = reason
            after_val = val
            corrections_made.append(f"'{key}' corrected from '{before_val}' to '{after_val}'")
            before_after_changes.append({
                "field": key,
                "before": before_val,
                "after": val,
            })

        effective_vals = effective_fields(intake["parsedFields"])

        if not missing_assisted_entry_fields(effective_vals):
            fingerprint = content_fingerprint(effective_vals)
            match_res = match_listing(
                values=effective_vals,
                canonical_url=intake["canonicalUrl"],
                source_id=intake["sourceId"],
                fingerprint=fingerprint,
                listings=self._get_match_listings(),
            )
            intake["matchResult"] = match_res.to_dict()
            intake["stage"] = match_res.intake_stage
        else:
            intake["stage"] = "AWAITING_ASSISTED_ENTRY"

        audit_evt = {
            "id": f"AUD-INTAKE-{uuid.uuid4().hex[:8]}",
            "occurredAt": _now(),
            "actorRoleId": actor_role_id,
            "actorName": actor_name,
            "action": "intake.correct",
            "targetId": intake_id,
            "message": f"Fields corrected: {'; '.join(corrections_made)}. Reason: {reason}",
            "correlationId": correlation_id,
            "metadata": {
                "fields": list(fields.keys()),
                "reason": reason,
                "stage": intake["stage"],
                "matchOutcome": intake["matchResult"]["outcome"] if intake["matchResult"] else None,
                "beforeAfter": before_after_changes,
                "riskSummary": risk_summary_text,
                "riskAcknowledged": True,
            }
        }
        intake["auditEvents"].append(audit_evt)
        intake["version"] = intake.get("version", 0) + 1
        self._save_intake(intake)
        self._save_write(write, intake)
        return _copy(intake)

    # A batch import row carries operator-supplied values, so it enters the
    # pipeline through the assisted-entry field table rather than through
    # retrieval. Each entry maps one assisted-entry field to the column names a
    # batch row may use for it.
    BATCH_ROW_FIELD_COLUMNS: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("address", ("address_raw", "addressRaw", "address")),
        ("rent", ("rent_per_month", "rentPerMonth", "rent")),
        ("areaPing", ("area_ping", "areaPing", "area")),
        ("floor", ("floor",)),
        ("listingType", ("listing_type", "listingType")),
        ("providerListingId", ("provider_listing_id", "providerListingId")),
    )

    def record_batch_assisted_entry(
        self,
        *,
        intake_id: str,
        tenant_id: str,
        row: dict[str, Any],
        source_id: str,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        actor_name: str | None = None,
        require_absent: bool = False,
    ) -> dict[str, Any]:
        """Land one batch-import row as an assisted-entry intake record.

        The caller owns ``intake_id`` and must derive it from the tenant and the
        batch member rather than from anything the submitter supplies -- see
        :func:`apps.worker.oday_worker.handlers.batch_listing_intake_id`. That is
        what makes this write durably idempotent: replaying a row after a crash
        addresses the record the interrupted attempt wrote instead of creating a
        second one, and one tenant cannot address another tenant's record.

        Stage comes from the row's own data under the same rules
        :meth:`correct_intake` applies -- a row missing a mandatory
        assisted-entry field stops at ``AWAITING_ASSISTED_ENTRY`` instead of
        being reported as a complete listing. Nothing is retrieved from a
        source: a batch row has no URL and no snapshot, and those fields stay
        ``None`` rather than being filled with a placeholder.
        """

        from modules.external_data.application.assisted_intake import (
            IDENTITY_FIELDS,
            content_fingerprint,
            effective_fields,
            match_listing,
        )

        tenant_id = str(tenant_id or "").strip()
        if not tenant_id:
            raise NetworkListingPolicyError(
                "batch assisted entry requires an authenticated tenant scope"
            )

        self._load_intakes()
        try:
            existing = self._listing_intake(intake_id)
        except NetworkListingNotFound:
            existing = None
        if existing is None and hasattr(self._intakes, "get_intake"):
            existing = self._intakes.get_intake(intake_id)

        if existing is not None and str(existing.get("tenantId") or "") != tenant_id:
            # Defence in depth: the id is already tenant-derived, so reaching
            # here means the id scheme was bypassed. Refuse rather than
            # overwrite another tenant's record.
            raise NetworkListingPolicyError(
                f"assisted intake record {intake_id} belongs to another tenant"
            )

        if existing is not None:
            if require_absent:
                raise NetworkListingConflict(
                    f"assisted intake record {intake_id} already exists; refusing to overwrite or silently reuse"
                )
            # Crash replay / idempotency: reuse the existing intake without destructive
            # upsert, preserving any operator corrections and current stage.
            return _copy(existing)

        # A new row has no stored record yet; the server-owned caller names its source.
        self._refuse_cut_over_write({"sourceId": source_id})

        def _resolve_scope(camel_key: str, snake_key: str) -> Any:
            has_camel = camel_key in row and row[camel_key] is not None
            has_snake = snake_key in row and row[snake_key] is not None
            val_camel = (
                str(row[camel_key]).strip()
                if has_camel and str(row[camel_key]).strip()
                else None
            )
            val_snake = (
                str(row[snake_key]).strip()
                if has_snake and str(row[snake_key]).strip()
                else None
            )
            if val_camel is not None and val_snake is not None and val_camel != val_snake:
                raise NetworkListingPolicyError(
                    f"Conflicting scope aliases in batch row for {camel_key} ('{val_camel}') and {snake_key} ('{val_snake}')"
                )
            return val_camel if val_camel is not None else val_snake

        heat_zone_id = _resolve_scope("heatZoneId", "heat_zone_id")
        region_id = _resolve_scope("regionId", "region_id")
        brand_id = _resolve_scope("brandId", "brand_id")
        assigned_area_id = _resolve_scope("assignedAreaId", "assigned_area_id")

        now = _now()
        intake: dict[str, Any] = {
            "id": intake_id,
            "tenantId": tenant_id,
            "originalUrl": None,
            "canonicalUrl": None,
            "submitter": actor_name or "批次匯入",
            # The legacy worker actor_name can be a display label; it does not
            # establish a verified subject identity.
            "submittedBy": None,
            "submittedAt": now,
            "updatedAt": now,
            "lastObservedAt": None,
            "owner": actor_name or "批次匯入",
            "heatZoneId": heat_zone_id,
            "regionId": region_id,
            "brandId": brand_id,
            "assignedAreaId": assigned_area_id,
            "intakeMethod": "BATCH_ASSISTED_ENTRY",
            "stage": "SUBMITTED",
            "sourceId": source_id,
            "policy": "ASSISTED_ENTRY_ONLY",
            "policyLabel": "僅限人工協助輸入",
            "policyReason": "批次匯入的既有房源由營運方提供，未經來源檢索。",
            "rawSnapshot": None,
            "snapshotId": None,
            "capturedAt": None,
            "parserVersion": None,
            "correlationId": correlation_id,
            "parsedFields": {},
            "matchResult": None,
            "auditEvents": [],
            "idempotencyKey": idempotency_key,
            "createdAt": now,
            "version": 1,
        }

        parsed_fields: dict[str, Any] = dict(intake.get("parsedFields") or {})
        for field_name, columns in self.BATCH_ROW_FIELD_COLUMNS:
            raw_value = _first_present(row, *columns)
            if raw_value is None or (isinstance(raw_value, str) and not raw_value.strip()):
                continue
            normalized = raw_value.strip() if isinstance(raw_value, str) else raw_value
            parsed_fields[field_name] = {
                "key": field_name,
                "label": field_name,
                "sourceValue": raw_value,
                "normalizedValue": normalized,
                "correctedValue": None,
                "correctionReason": None,
                "identity": field_name in IDENTITY_FIELDS,
                "lowConfidence": False,
            }
        intake["parsedFields"] = parsed_fields
        intake["updatedAt"] = now

        effective_vals = effective_fields(parsed_fields)
        missing = missing_assisted_entry_fields(effective_vals)
        if missing:
            intake["stage"] = "AWAITING_ASSISTED_ENTRY"
            intake["matchResult"] = None
            intake["contentFingerprint"] = None
            intake["missingRequiredFields"] = missing
        else:
            intake.pop("missingRequiredFields", None)
            fingerprint = content_fingerprint(effective_vals)
            match_res = match_listing(
                values=effective_vals,
                canonical_url="",
                source_id=source_id,
                fingerprint=fingerprint,
                listings=self._get_match_listings(),
            )
            intake["contentFingerprint"] = fingerprint
            intake["matchResult"] = match_res.to_dict()
            intake["stage"] = match_res.intake_stage

        # A deterministic audit id keeps a replay from growing a second entry
        # for the same batch member.
        audit_evt = {
            "id": f"AUD-INTAKE-BATCH-{intake_id}",
            "occurredAt": now,
            "actorRoleId": "system",
            "actorName": actor_name or "批次匯入",
            "action": "intake.batch_assisted_entry",
            "targetId": intake_id,
            "message": f"批次匯入建立協助輸入待辦，階段 {intake['stage']}。",
            "correlationId": correlation_id,
            "metadata": {
                "fields": sorted(parsed_fields),
                "stage": intake["stage"],
                "missingRequiredFields": missing,
                "matchOutcome": (
                    intake["matchResult"]["outcome"] if intake["matchResult"] else None
                ),
                "idempotencyKey": idempotency_key,
            },
        }
        intake["auditEvents"] = [
            evt for evt in intake.get("auditEvents", []) if evt.get("id") != audit_evt["id"]
        ]
        intake["auditEvents"].append(audit_evt)

        stored_intake, created = self._create_intake_if_absent(intake)
        if require_absent and not created:
            raise NetworkListingConflict(
                f"assisted intake record {intake_id} already exists; refusing to overwrite or silently reuse"
            )
        return _copy(stored_intake)

    @_atomic_intake_submission
    def decide_intake(
        self,
        *,
        intake_id: str,
        action: str,
        reason: str | None,
        risk_summary: str | None = None,
        risk_acknowledged: bool = False,
        actor_role_id: str,
        actor_name: str | None,
        idempotency_key: str | None,
        correlation_id: str | None,
        authorize_existing: Callable[[dict[str, Any]], None] | None = None,
        target_listing_id: str | None = None,
        if_match: str | None = None,
    ) -> dict[str, Any]:
        # Server-side role check
        actor_name = self._require_actor(actor_name, actor_role_id)
        allowed_roles = {"expansionManager", "expansion-manager", "siteReviewer", "site_reviewer", "dataSteward", "data_owner", "executive"}
        if actor_role_id not in allowed_roles:
            raise NetworkListingPolicyError(f"role {actor_role_id!r} is not allowed to decide intake")

        governed_key = _require_governed_write_context(
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            action_label="decide intake",
        )
        intake = self._listing_intake(intake_id)
        normalized_action = action.strip().lower()
        match_result = intake.get("matchResult")
        target_id = None
        if normalized_action in {"revise", "duplicate"}:
            target_id = (target_listing_id if normalized_action == "revise" else None) or (
                match_result.get("targetListingId") if isinstance(match_result, dict) else None
            )
        targets = self._listing_write_records(
            "decide_intake", governed_key, actor_name, [target_id] if target_id else [],
            authorize_intake=authorize_existing,
        )
        if targets:
            self._authorize_listing_write(targets, authorize_existing)

        request_value = {"intake_id": intake_id, "action": action, "target_listing_id": target_listing_id,
                         "reason": reason, "risk_summary": risk_summary,
                         "risk_acknowledged": risk_acknowledged}
        # Preserve the fingerprint of historical tokenless receipts. They may
        # still be reauthorized/replayed, but cannot authorize a fresh write.
        if if_match is not None:
            request_value["if_match"] = if_match
        write = self._prepare_write("decide_intake", governed_key, actor_name,
                                    request_value, correlation_id)
        if write.replayed_response is not None:
            return write.replayed_response
        # A revise/duplicate decision also writes its target Listing.
        self._refuse_cut_over_write(intake, *targets)
        if not (self._seed_fixtures and if_match is None):
            if if_match is None:
                raise NetworkListingPreconditionRequired("PRECONDITION_REQUIRED")
            revision = intake.get("version")
            if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
                raise NetworkListingVersionUnavailable("INTAKE_VERSION_UNAVAILABLE")
            if if_match != f'W/"{revision}"':
                raise NetworkListingConflict("VERSION_CONFLICT")
        if match_result is not None and not isinstance(match_result, dict):
            raise NetworkListingPolicyError("MATCH_RESULT_UNAVAILABLE")

        reason_text = (reason or "").strip()
        if not reason_text:
            raise NetworkListingPolicyError("decision reason is required")

        risk_summary_text = _require_acknowledged_risk(
            risk_summary=risk_summary,
            risk_acknowledged=risk_acknowledged,
            action_label="decide intake",
        )

        intake = self._listing_intake(intake_id)
        action = action.strip().lower()

        if action not in {"create", "revise", "duplicate", "quarantine", "reject"}:
            raise NetworkListingPolicyError(f"invalid action: {action}")

        from modules.external_data.application.assisted_intake import effective_fields
        effective_vals = effective_fields(intake["parsedFields"])

        before_stage = intake["stage"]
        before_after = {"stage": {"before": before_stage},
                        "matchResult": {"before": _copy(intake.get("matchResult"))}}
        effect_summary = f"Manual decision '{action}' recorded for intake {intake_id}."

        if action == "create":
            missing = missing_assisted_entry_fields(effective_vals)
            address = effective_vals.get("address")
            if not isinstance(address, str) or not address.strip():
                missing.append("address")
            for numeric_field in ("rent", "areaPing"):
                value = effective_vals.get(numeric_field)
                try:
                    if isinstance(value, bool) or not math.isfinite(float(value)):
                        missing.append(numeric_field)
                except (TypeError, ValueError):
                    missing.append(numeric_field)
            if missing:
                raise NetworkListingPolicyError(
                    "required assisted-entry fields are missing or invalid: "
                    + ", ".join(_dedupe(missing))
                )

            new_id = (
                f"L-{2031 + len(self._state['listings'])}"
                if self._seed_fixtures else str(uuid.uuid4())
            )
            snapshot_id = intake.get("snapshotId")
            new_listing = {
                "id": new_id,
                "addressId": f"ADDR-{new_id}" if self._seed_fixtures else str(uuid.uuid4()),
                "tenantId": intake["tenantId"],
                "sourceId": intake["sourceId"],
                "sourceListingId": effective_vals.get("providerListingId") or "",
                "heatZoneId": intake.get("heatZoneId"),
                "address": address,
                "status": "new",
                "rentPerMonth": float(effective_vals["rent"]),
                "areaPing": float(effective_vals["areaPing"]),
                "floor": effective_vals.get("floor") or "",
                # Assisted-entry corrections are source facts, not geocoder
                # receipts, feasibility verdicts, or scoring measurements.
                # None of those may be invented by a manual create decision.
                "frontageMeters": None,
                "geocodeConfidence": None,
                "latitude": None,
                "longitude": None,
                "h3Index": None,
                "hardRuleFailures": ["missing_geocode_evidence"],
                "hardRuleSummary": "尚未檢核；缺少地理編碼證據",
                "sourceEvidence": [snapshot_id] if snapshot_id else [],
                "snapshotId": snapshot_id,
                "fitScore": None,
                "firstSeenAt": _now(),
                "sourceUrl": intake["originalUrl"],
            }
            self._state["listings"].append(new_listing)
            self._sync_listing_to_repo(new_id, initialize_scope=True)
            intake["stage"] = "READY"
            if not intake.get("matchResult"):
                intake["matchResult"] = {
                    "outcome": "NEW",
                    "outcomeLabel": "新物件",
                    "confidence": None,
                    "targetListingId": new_id,
                    "agreeingSignals": [],
                    "contradictingSignals": [],
                    "summary": f"已手動建立為新物件 {new_id}。"
                }
            else:
                intake["matchResult"].update(
                    targetListingId=new_id, confidence=None,
                    agreeingSignals=[], contradictingSignals=[],
                )
                intake["matchResult"]["outcome"] = "NEW"
                intake["matchResult"]["outcomeLabel"] = "新物件"
                intake["matchResult"]["summary"] = f"已手動建立為新物件 {new_id}。"

            before_after["stage"]["after"] = "READY"
            before_after["listings_count"] = {"before": len(self._state["listings"]) - 1, "after": len(self._state["listings"])}
            effect_summary = f"Created new listing {new_id} from intake {intake_id}."

        elif action == "revise":
            # Only an operator-named target or the recorded match may be revised;
            # an unmatched intake must not overwrite whichever listing is first.
            if not target_id:
                raise NetworkListingConflict("no target listing found for revision")
            target = targets[0]
            before_rent = target["rentPerMonth"]
            before_area = target["areaPing"]
            before_floor = target["floor"]

            target["rentPerMonth"] = effective_vals.get("rent", target["rentPerMonth"])
            target["areaPing"] = effective_vals.get("areaPing", target["areaPing"])
            target["floor"] = effective_vals.get("floor", target["floor"])
            snapshot_id = intake.get("snapshotId")
            target["sourceEvidence"] = _dedupe(
                list(target.get("sourceEvidence") or ())
                + ([snapshot_id] if snapshot_id else [])
            )
            target["status"] = "watching"
            self._sync_listing_to_repo(target_id)
            intake["stage"] = "READY"
            if not intake.get("matchResult"):
                intake["matchResult"] = {"targetListingId": target_id, "confidence": None}
            elif intake["matchResult"].get("targetListingId") != target_id:
                # A measurement about another match cannot be reassigned to a
                # human-selected target. The original remains in this audit.
                intake["matchResult"].update(
                    targetListingId=target_id, confidence=None,
                    agreeingSignals=[], contradictingSignals=[],
                )
            intake["matchResult"]["summary"] = f"已手動將版本更新至既有物件 {target_id}。"

            before_after["stage"]["after"] = "READY"
            before_after["target_rent"] = {"before": before_rent, "after": target["rentPerMonth"]}
            before_after["target_area"] = {"before": before_area, "after": target["areaPing"]}
            before_after["target_floor"] = {"before": before_floor, "after": target["floor"]}
            effect_summary = f"Revised listing {target_id} from intake {intake_id}."

        elif action == "duplicate":
            if not target_id:
                raise NetworkListingConflict("no target listing found for duplicate merge")
            target = targets[0]
            before_evidence_count = len(target.get("sourceEvidence") or ())

            snapshot_id = intake.get("snapshotId")
            target["sourceEvidence"] = _dedupe(
                list(target.get("sourceEvidence") or ())
                + ([snapshot_id] if snapshot_id else [])
            )
            target["status"] = "watching"
            self._sync_listing_to_repo(target_id)
            intake["stage"] = "READY"
            intake["matchResult"]["summary"] = f"已手動標記為重複並合併至 {target_id}。"

            before_after["stage"]["after"] = "READY"
            before_after["target_evidence_count"] = {"before": before_evidence_count, "after": len(target["sourceEvidence"])}
            effect_summary = f"Merged duplicate intake {intake_id} into listing {target_id}."

        elif action == "quarantine":
            intake["stage"] = "QUARANTINED"
            if not intake.get("matchResult"):
                intake["matchResult"] = {
                    "outcome": "QUARANTINED",
                    "outcomeLabel": "已隔離",
                    "confidence": 0.0,
                    "targetListingId": None,
                    "agreeingSignals": [],
                    "contradictingSignals": [],
                    "summary": f"已手動送交隔離。原因：{reason_text}"
                }
            else:
                intake["matchResult"]["outcome"] = "QUARANTINED"
                intake["matchResult"]["summary"] = f"已手動送交隔離。原因：{reason_text}"

            before_after["stage"]["after"] = "QUARANTINED"
            effect_summary = f"Quarantined intake {intake_id}."

        elif action == "reject":
            intake["stage"] = "FAILED"
            if not intake.get("matchResult"):
                intake["matchResult"] = {
                    "outcome": "QUARANTINED",
                    "outcomeLabel": "已隔離",
                    "confidence": 0.0,
                    "targetListingId": None,
                    "agreeingSignals": [],
                    "contradictingSignals": [],
                    "summary": f"已拒絕此送件。原因：{reason_text}"
                }
            else:
                intake["matchResult"]["summary"] = f"已拒絕此送件。原因：{reason_text}"

            before_after["stage"]["after"] = "FAILED"
            effect_summary = f"Rejected intake {intake_id}."

        before_after["matchResult"]["after"] = _copy(intake.get("matchResult"))
        audit_evt = {
            "id": f"AUD-INTAKE-{uuid.uuid4().hex[:8]}",
            "occurredAt": _now(),
            "actorRoleId": actor_role_id,
            "actorName": actor_name,
            "action": f"intake.decide.{action}",
            "targetId": intake_id,
            "message": f"Intake decision '{action}' recorded. Reason: {reason_text}",
            "correlationId": correlation_id,
            "metadata": {
                "decision": action,
                "reason": reason_text,
                "stage": intake["stage"],
                "targetListingId": intake["matchResult"].get("targetListingId"),
                "beforeAfter": before_after,
                "riskSummary": risk_summary_text,
                "riskAcknowledged": True,
                "effectSummary": effect_summary,
            }
        }
        intake["auditEvents"].append(audit_evt)
        intake["version"] = intake.get("version", 0) + 1
        self._save_intake(intake)
        self._save_write(write, intake)
        return _copy(intake)

    @staticmethod
    def accept_parsed_fields(intake: dict[str, Any], parsed: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """Take a new parse of the source into a case and return the values to check and match.

        The synchronous retry and the durable worker both apply this rule. A
        person's correction and its reason outlast the new parse, also for a
        field the source no longer has. The recorded failure was a retrieval
        that has now succeeded, so it goes too. Nothing is saved here: a caller
        whose matching fails keeps the stored failure.
        """
        from modules.external_data.application.assisted_intake import effective_fields

        fields = dict(parsed)
        for key, cell in (intake.get("parsedFields") or {}).items():
            if cell.get("correctedValue") is not None:
                source = parsed.get(key) or {**cell, "sourceValue": None, "normalizedValue": None}
                fields[key] = {**source, "correctedValue": cell["correctedValue"],
                               "correctionReason": cell.get("correctionReason")}
        intake["parsedFields"] = fields
        intake.pop("failure", None)
        return effective_fields(fields)

    @_atomic_intake_submission
    def retry_intake(
        self,
        *,
        intake_id: str,
        actor_role_id: str,
        actor_name: str | None,
        correlation_id: str | None,
        job_queue: Any | None = None,
        tenant_id: str | None = None,
        idempotency_key: str | None = None,
        authorize_existing: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        actor_name = self._require_actor(actor_name, actor_role_id)
        tenant_id = self._require_tenant(tenant_id)
        write = self._prepare_write("retry_intake", idempotency_key, actor_name,
                                    {"intake_id": intake_id}, correlation_id)
        if write.replayed_response is not None:
            return write.replayed_response
        intake = self._listing_intake(intake_id)
        self._refuse_cut_over_write(intake)
        job = self._retryable_job(intake, tenant_id, job_queue)
        if job is not None:
            intake["stage"] = "SUBMITTED"
            if getattr(self._intakes, "prepare_async_submission", None) is not None:
                job_queue.replay(job.job_id, expected_version=job.version, fence_token=job.fence_token)
            else:
                job_queue.replay(job.job_id)
            audit_evt = {
                "id": f"AUD-INTAKE-{uuid.uuid4().hex[:8]}",
                "occurredAt": _now(),
                "actorRoleId": actor_role_id,
                "actorName": actor_name,
                "action": "intake.retry",
                "targetId": intake_id,
                "message": f"Replayed async intake job for {intake['originalUrl']}.",
                "correlationId": correlation_id,
                "metadata": {
                    "job_id": job.job_id,
                    "stage": intake["stage"],
                }
            }
            intake["auditEvents"].append(audit_evt)
            intake["version"] = intake.get("version", 0) + 1
            self._save_intake(intake)
            self._save_write(write, intake)
            return _copy(intake)


        from modules.external_data.application.assisted_intake import (
            RetrievalFailure,
            content_fingerprint,
            match_listing,
            parse_snapshot,
            resolve_source_policy,
        )
        from modules.external_data.security import redact_sensitive_snapshot

        policy = resolve_source_policy(intake["originalUrl"])
        if policy.quarantines or policy.policy in {"POLICY_UNKNOWN", "SOURCE_BLOCKED"}:
            intake["stage"] = "QUARANTINED"
            intake["matchResult"] = {
                "outcome": "QUARANTINED",
                "outcomeLabel": "已隔離",
                "confidence": 0.0,
                "targetListingId": None,
                "agreeingSignals": [],
                "contradictingSignals": [],
                "summary": f"依來源政策 {policy.policy} 予以隔離：{policy.policy_reason}",
            }
            retrieval = None
        elif policy.policy in {"ASSISTED_ENTRY_ONLY", "AUTH_REQUIRED"}:
            intake["stage"] = "AWAITING_ASSISTED_ENTRY"
            retrieval = None
        else:
            intake["stage"] = "RETRIEVING"
            import json
            snapshot_service = self._get_snapshot_service()
            gate = self._get_security_gate(snapshot_service)
            
            resolved_tenant_id = self._require_tenant(tenant_id)
            retrieval_res = gate.fetch(
                intake["canonicalUrl"],
                tenant_id=resolved_tenant_id,
                retrieval_method="fixture_replay",
            )
            
            if retrieval_res.ok:
                raw_dict = json.loads(retrieval_res.body.decode("utf-8"))
                redacted_raw = redact_sensitive_snapshot(raw_dict)
                redacted_data = json.dumps(redacted_raw).encode("utf-8")
                
                observed_at = datetime.now(UTC)
                snapshot_id = snapshot_service.create_snapshot(
                    tenant_id=resolved_tenant_id,
                    intake_id=intake_id,
                    source_id=policy.source_id,
                    raw_data=retrieval_res.body,
                    original_url=intake["originalUrl"],
                    canonical_url=intake["canonicalUrl"],
                    media_type="application/json",
                    capture_method="SERVER_RETRIEVAL",
                    retention_class="STANDARD",
                    encryption_key_ref="kms://default-key",
                    observed_at=observed_at,
                    captured_at=datetime.now(UTC),
                    bucket="taiwan-snapshots",
                    redacted_data=redacted_data,
                )
                
                intake["lastObservedAt"] = observed_at.isoformat().replace("+00:00", "Z")
                from modules.external_data.application.assisted_intake import RetrievalResult
                retrieval = RetrievalResult(
                    snapshot_id=snapshot_id,
                    captured_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    raw=redacted_raw,
                )
            else:
                from modules.external_data.application.assisted_intake import (
                    RetrievalFailure,
                    RetrievalResult,
                )
                retrieval = RetrievalResult(
                    snapshot_id="FAILED",
                    captured_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    failure=RetrievalFailure(
                        code=retrieval_res.failure.code if retrieval_res.failure else "FAILED",
                        summary=retrieval_res.failure.summary if retrieval_res.failure else "retrieval failed",
                        next_action=retrieval_res.failure.next_action if retrieval_res.failure else "governance review",
                        retryable=retrieval_res.failure.retryable if retrieval_res.failure else False,
                    )
                )

        if retrieval is None:
            audit_evt = {
                "id": f"AUD-INTAKE-{uuid.uuid4().hex[:8]}",
                "occurredAt": _now(),
                "actorRoleId": actor_role_id,
                "actorName": actor_name,
                "action": "intake.retry",
                "targetId": intake_id,
                "message": f"Retried URL retrieval for {intake['originalUrl']}.",
                "correlationId": correlation_id,
                "metadata": {
                    "policy": policy.policy,
                    "stage": intake["stage"],
                    "matchOutcome": intake["matchResult"]["outcome"] if intake["matchResult"] else None,
                }
            }
            intake["auditEvents"].append(audit_evt)
            intake["version"] = intake.get("version", 0) + 1
            self._save_intake(intake)
            self._save_write(write, intake)
            return _copy(intake)

        intake["stage"] = "RETRIEVING"

        if retrieval.ok:
            intake["stage"] = "PARSING"
            intake["rawSnapshot"] = retrieval.raw
            intake["snapshotId"] = retrieval.snapshot_id
            intake["capturedAt"] = retrieval.captured_at

            effective_vals = self.accept_parsed_fields(intake, parse_snapshot(retrieval))

            if not missing_assisted_entry_fields(effective_vals):
                intake["stage"] = "MATCHING"
                fingerprint = content_fingerprint(effective_vals)

                match_res = match_listing(
                    values=effective_vals,
                    canonical_url=intake["canonicalUrl"],
                    source_id=policy.source_id,
                    fingerprint=fingerprint,
                    listings=self._get_match_listings(),
                )
                intake["matchResult"] = match_res.to_dict()
                intake["stage"] = match_res.intake_stage
            else:
                intake["stage"] = "AWAITING_ASSISTED_ENTRY"
        else:
            intake["stage"] = "FAILED"
            failure_obj = RetrievalFailure(
                code=retrieval.failure.code if retrieval.failure else "FAILED",
                summary=retrieval.failure.summary if retrieval.failure else "retrieval failed",
                next_action=retrieval.failure.next_action if retrieval.failure else "governance review",
                retryable=retrieval.failure.retryable if retrieval.failure else False,
            )
            intake["failure"] = failure_obj.to_dict()


        audit_evt = {
            "id": f"AUD-INTAKE-{uuid.uuid4().hex[:8]}",
            "occurredAt": _now(),
            "actorRoleId": actor_role_id,
            "actorName": actor_name,
            "action": "intake.retry",
            "targetId": intake_id,
            "message": f"Retried URL retrieval for {intake['originalUrl']}.",
            "correlationId": correlation_id,
            "metadata": {
                "stage": intake["stage"],
                "matchOutcome": intake["matchResult"]["outcome"] if intake["matchResult"] else None,
            }
        }
        intake["auditEvents"].append(audit_evt)
        intake["version"] = intake.get("version", 0) + 1
        self._save_intake(intake)
        self._save_write(write, intake)
        return _copy(intake)

    # Adapter methods for PromotionService
    def get_listing(self, listing_id: str) -> dict[str, Any] | None:
        try:
            return self._listing(listing_id)
        except NetworkListingNotFound:
            return None

    def save_listing(self, listing: dict[str, Any], address: Any = None, key: Any = None) -> None:
        for i, lst in enumerate(self._state["listings"]):
            if lst["id"] == listing["id"]:
                self._state["listings"][i] = listing
                break
        self._sync_listing_to_repo(listing["id"])

    def list_candidates(self) -> list[dict[str, Any]]:
        cands = list(self._state["candidates"])
        if hasattr(self, "_listing_repository") and self._listing_repository:
            for draft in self._listing_repository.list_candidates():
                # Handle draft being either a CandidateSiteDraft or a dictionary
                if hasattr(draft, "candidate_site"):
                    listing_id = draft.candidate_site.listing_id
                    c_id = draft.candidate_site.candidate_site_id
                    status = draft.candidate_site.site_status
                else:
                    listing_id = draft.get("listingId") or draft.get("listing_id")
                    c_id = draft.get("candidateSiteId") or draft.get("id")
                    status = draft.get("status")
                if not any(c.get("listingId") == listing_id or c.get("listing_id") == listing_id for c in cands):
                    cands.append({
                        "id": c_id,
                        "listingId": listing_id,
                        "status": status,
                    })
        return cands

    def get_candidate(self, candidate_id: str) -> dict[str, Any] | None:
        for cand in self._state["candidates"]:
            if cand["id"] == candidate_id:
                return cand
        return None

    def save_candidate(self, candidate: dict[str, Any]) -> None:
        for i, cand in enumerate(self._state["candidates"]):
            if cand["id"] == candidate["id"]:
                self._state["candidates"][i] = candidate
                self._sync_candidate_to_repo(candidate["id"])
                return
        self._state["candidates"].append(candidate)
        self._sync_candidate_to_repo(candidate["id"])

    def get_listing_intake(self, intake_id: str) -> dict[str, Any] | None:
        try:
            return self._listing_intake(intake_id)
        except NetworkListingNotFound:
            return None

    def save_intake(self, intake: dict[str, Any]) -> None:
        # The stored row, not the caller's working copy, names the source.
        self.refuse_cut_over_intake(intake["id"])
        self._save_intake(intake)

    @_atomic_intake_submission
    def promote_intake(
        self,
        *,
        intake_id: str,
        reason: str | None = None,
        risk_summary: str | None = None,
        risk_acknowledged: bool = False,
        actor_role_id: str,
        actor_name: str | None,
        idempotency_key: str | None,
        correlation_id: str | None,
        authorize_existing: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        actor_name = self._require_actor(actor_name, actor_role_id)
        allowed_roles = {
            "expansionManager", "expansion-manager", "siteReviewer", "site_reviewer",
            "expansionUser", "expansion-user", "expansion_user", "executive", "data_owner"
        }
        if actor_role_id not in allowed_roles:
            raise NetworkListingPolicyError(f"role {actor_role_id!r} is not allowed to promote intake")

        governed_key = _require_governed_write_context(
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            action_label="promote intake",
        )
        write = self._prepare_write("promote_intake", governed_key, actor_name,
                                    {"intake_id": intake_id, "reason": reason, "risk_summary": risk_summary, "risk_acknowledged": risk_acknowledged}, correlation_id)
        if write.replayed_response is not None:
            return write.replayed_response

        reason_text = (reason or "").strip()
        if not reason_text:
            raise NetworkListingPolicyError("promotion reason is required")

        risk_summary_text = _require_acknowledged_risk(
            risk_summary=risk_summary,
            risk_acknowledged=risk_acknowledged,
            action_label="promote intake",
        )

        intake = self._listing_intake(intake_id)
        self._refuse_cut_over_write(intake)
        target_listing_id = intake["matchResult"].get("targetListingId")
        if not target_listing_id:
            raise NetworkListingConflict("intake must be resolved to a listing before promotion")

        listing = self._listing(target_listing_id)

        # Enforce segregation of duties & run reviewed promotion saga
        proposer_id = actor_name

        gate_snap = str(listing.get("fitScore", 0))
        gate_snapshot_sha256 = hashlib.sha256(gate_snap.encode()).hexdigest()

        from modules.listing.application.promotion import PromotionService
        from modules.listing.domain.intake_states import Actor, PrincipalRole, TransitionContext

        promo_service = PromotionService(
            promotion_repository=self._intakes,
            listing_repository=self,
            intake_repository=self,
            outbox_repository=(getattr(self._intakes, "outbox_repository", None)
                               or getattr(self._listing_repository, "outbox_repository", None)),
        )

        # 1. Propose
        if actor_role_id in {"site_reviewer", "executive", "expansionManager", "expansion-manager", "siteReviewer"}:
            proposer_role = PrincipalRole.EXPANSION_MANAGER
        elif actor_role_id in {"data_owner", "dataSteward"}:
            proposer_role = PrincipalRole.DATA_STEWARD
        else:
            proposer_role = PrincipalRole.EXPANSION_STAFF
        proposer_actor = Actor(
            actor_id=proposer_id,
            role=proposer_role,
            tenant_id=self._require_tenant(listing.get("tenantId")),
        )
        proposer_context = TransitionContext(
            actor=proposer_actor,
            idempotency_key=governed_key,
            correlation_id=correlation_id,
            risk_acknowledged=risk_acknowledged,
            reason=reason_text,
        )

        try:
            promo_record = promo_service.request_promotion(
                intake_id=intake_id,
                target_format_code="FORMAT-A",
                reason=reason_text,
                gate_snapshot_sha256=gate_snapshot_sha256,
                context=proposer_context,
            )
        except Exception as exc:
            if "DUPLICATE_CANDIDATE" in str(exc) or "DEPENDENCY_CONFLICT" in str(exc):
                raise NetworkListingConflict(str(exc)) from exc
            raise NetworkListingPolicyError(str(exc)) from exc

        audit_evt = {
            "id": f"AUD-INTAKE-{uuid.uuid4().hex[:8]}",
            "occurredAt": _now(),
            "actorRoleId": actor_role_id,
            "actorName": proposer_id,
            "action": "intake.promote_request",
            "targetId": intake_id,
            "message": f"Requested promotion of target listing {target_listing_id}. Reason: {reason_text}",
            "correlationId": correlation_id,
            "metadata": {
                "targetListingId": target_listing_id,
                "reason": reason_text,
                "riskSummary": risk_summary_text,
                "riskAcknowledged": True,
            }
        }
        intake["auditEvents"].append(audit_evt)
        intake["version"] = intake.get("version", 0) + 1
        self._save_intake(intake)

        result = {
            "promotion_decision_id": promo_record["promotion_decision_id"],
            "intake_id": promo_record["intake_id"],
            "listing_id": promo_record["listing_id"],
            "status": promo_record["status"],
            "version": promo_record["version"],
            "created": False,
        }

        self._save_write(write, result)
        return result

    def _get_match_listings(self) -> list[dict[str, Any]]:
        res = []
        for lst in self._state["listings"]:
            source_id = lst.get("sourceId", "")
            source_listing_id = lst.get("sourceListingId", "")

            fp = lst.get("contentFingerprint")
            if not fp:
                from modules.external_data.application.assisted_intake import content_fingerprint
                fields_for_fp = {
                    "address": lst.get("address", ""),
                    "floor": lst.get("floor", ""),
                    "areaPing": lst.get("areaPing"),
                    "rent": lst.get("rentPerMonth"),
                    "listingType": lst.get("listingType", "店面"),
                    "listingStatus": lst.get("listingStatus", "active"),
                }
                fp = content_fingerprint(fields_for_fp)
                lst["contentFingerprint"] = fp

            res.append({
                "id": lst["id"],
                "sourceId": source_id,
                "sourceListingId": source_listing_id,
                "canonicalUrl": lst.get("sourceUrl", ""),
                "contentFingerprint": fp,
                "address": lst.get("address", ""),
                "floor": lst.get("floor", ""),
                "areaPing": lst.get("areaPing"),
                "rentPerMonth": lst.get("rentPerMonth"),
                "listingType": lst.get("listingType"),
            })
        return res

    def _listing_intake(self, intake_id: str) -> dict[str, Any]:
        self._state.setdefault("assistedIntakes", [])
        for intake in self._state["assistedIntakes"]:
            if intake["id"] == intake_id:
                return intake
        raise NetworkListingNotFound(f"assisted intake record {intake_id} not found")

    def _listing(self, listing_id: str) -> dict[str, Any]:
        for listing in self._state["listings"]:
            if listing.get("id") == listing_id:
                return listing
        raise NetworkListingNotFound(f"listing {listing_id} not found")

    def _listing_photos(self, principal: Principal, listing_id: str) -> tuple[ListingPhotoReadModel, str]:
        listing = self._listing(listing_id)
        tenant_id = str(listing.get("tenantId") or self._tenant_id or "")
        if principal.tenant_id != tenant_id or (self._tenant_id and tenant_id != self._tenant_id):
            # Another tenant's listing is reported exactly like a missing one.
            raise NetworkListingNotFound(f"listing {listing_id} not found")
        if self._plain_read is None:
            self._load_native_history(listing_id)
        return ListingPhotoReadModel(PersistedListingRecords(
            tenant_id, listing_id,
            native=self._native_history or (lambda: None),
            intakes=self._state.get("assistedIntakes") or [],
            # The audit list is kept newest first.
            audit_events=list(reversed(self._state.get("auditEvents") or [])),
        )), tenant_id

    def listing_history(self, *, principal: Principal, listing_id: str) -> dict[str, Any]:
        """Read one listing's photo status and published value history."""
        model, tenant_id = self._listing_photos(principal, listing_id)
        try:
            history = model.history(principal, tenant_id, listing_id)
            return {
                "tenantId": tenant_id,
                "listingId": listing_id,
                "photos": {
                    "current": model.current(principal, tenant_id, listing_id).to_dict(),
                    "history": [state.to_dict() for state in history],
                },
                "versions": [row.to_dict() for row in model.versions(principal, tenant_id, listing_id)],
            }
        except ListingPhotoAccessDenied as exc:
            raise NetworkListingNotFound(f"listing {listing_id} not found") from exc
        except ValueError as exc:
            raise NetworkListingVersionUnavailable("LISTING_HISTORY_UNAVAILABLE") from exc

    def listing_photo_content(
        self, *, principal: Principal, listing_id: str, content_sha256: str,
    ) -> dict[str, Any]:
        """Read back one currently usable photo from the tenant's object store.

        Rejected, invalidated and superseded photos are not served. The object
        store enforces the tenant prefix and residency of the recorded URI.
        """
        model, tenant_id = self._listing_photos(principal, listing_id)
        try:
            current = model.current(principal, tenant_id, listing_id)
        except ListingPhotoAccessDenied as exc:
            raise NetworkListingNotFound(f"listing {listing_id} not found") from exc
        except ValueError as exc:
            raise NetworkListingVersionUnavailable("LISTING_HISTORY_UNAVAILABLE") from exc
        photo = next((item for item in current.photos if item.content_sha256 == content_sha256), None)
        if photo is None:
            raise NetworkListingNotFound("LISTING_PHOTO_NOT_FOUND")
        store = self._get_snapshot_service().object_store
        try:
            head = store.head_object(tenant_id, photo.object_uri)
            if not 0 < int(head["size"]) <= LISTING_PHOTO_MAX_BYTES:
                raise NetworkListingPhotoUnavailable("LISTING_PHOTO_SIZE_UNSUPPORTED")
            content = store.download_object(tenant_id, photo.object_uri, generation=head["generation"])
        except (FileNotFoundError, ValueError) as exc:
            # Missing, malformed, or outside this tenant's prefix/residency.
            raise NetworkListingNotFound("LISTING_PHOTO_NOT_FOUND") from exc
        except OSError as exc:
            raise NetworkListingPhotoUnavailable("LISTING_PHOTO_STORE_UNAVAILABLE") from exc
        if hashlib.sha256(content).hexdigest() != content_sha256:
            raise NetworkListingPhotoUnavailable("LISTING_PHOTO_CONTENT_MISMATCH")
        media_type = _image_media_type(content)
        if media_type is None:
            raise NetworkListingPhotoUnavailable("LISTING_PHOTO_TYPE_UNSUPPORTED")
        return {"data": content, "mediaType": media_type, "sha256": content_sha256}

    def _candidate_for_listing(self, listing_id: str) -> dict[str, Any] | None:
        return next(
            (candidate for candidate in self._state["candidates"] if candidate.get("listingId") == listing_id),
            None,
        )

    def _get_snapshot_service(self) -> Any:
        import os

        from modules.external_data.application.source_snapshots import SourceSnapshotService
        from shared.infrastructure.object_store.client import GcsObjectStore, InMemoryObjectStore

        doc_store = None
        db_conn = None
        if hasattr(self._intakes, "_store"):
            doc_store = self._intakes._store
            if hasattr(doc_store, "_engine"):
                db_conn = doc_store._engine

        def residency_resolver(tenant_id: str) -> str:
            if doc_store:
                tenant_meta = doc_store.get("operator.tenant_metadata", tenant_id)
                if tenant_meta:
                    return tenant_meta.get("residency_mode", "TW_ONLY")
            return "TW_ONLY"

        if os.environ.get("ODP_OBJECT_STORE") == "gcs":
            object_store = GcsObjectStore(tenant_residency_resolver=residency_resolver)
        else:
            object_store = InMemoryObjectStore(tenant_residency_resolver=residency_resolver)

        return SourceSnapshotService(
            db_conn=db_conn,
            object_store=object_store,
            document_store=doc_store,
        )

    def _get_security_gate(self, snapshot_service: Any) -> Any:
        from modules.external_data.security.assisted_listing_retrieval import RetrievalSecurityGate
        return RetrievalSecurityGate(source_snapshot_service=snapshot_service)

    def _audit(
        self,
        *,
        action: str,
        target_id: str,
        actor_role_id: str,
        actor_name: str | None,
        correlation_id: str | None,
        metadata: dict[str, Any],
    ) -> dict[str, Any]:
        event = {
            "id": f"AUD-NET-{uuid.uuid4().hex[:10]}",
            "occurredAt": _now(),
            "actorRoleId": actor_role_id,
            "actorName": actor_name,
            "category": "workflow",
            "action": action,
            "targetType": "listing",
            "targetId": target_id,
            "message": f"{action} recorded for {target_id}",
            "correlationId": correlation_id,
            "metadata": metadata,
        }
        self._state["auditEvents"].insert(0, event)
        return _copy(event)

    def _expansion_steps(
        self,
        *,
        selected_id: str | None,
    ) -> list[dict[str, Any]]:
        if not self._seed_fixtures:
            # This endpoint owns listings, not a selected scoring/report/review
            # context. Keep the six-step API shape without exposing a global
            # first row or claiming that candidate existence requires scoring.
            return [
                {
                    "id": step_id,
                    "label": label,
                    "tabIndex": tab_index,
                    "state": "blocked",
                    "entityId": None,
                    "summary": (
                        "Select an exact candidate context; progress requires "
                        "current authorized listing, report and review reads."
                    ),
                }
                for step_id, label, tab_index in (
                    ("find", "Find Area", 0),
                    ("radar", "Listing Radar", 1),
                    ("candidate", "Candidate", 2),
                    ("sitescore", "SiteScore", 3),
                    ("compare", "Compare", 4),
                    ("review", "Review", 5),
                )
            ]
        has_selected_zone = any(zone["id"] == selected_id for zone in self._state["heatZones"])
        candidate = next(
            (item for item in self._state["candidates"] if item.get("id") == "CS-1001"),
            None,
        )
        listing = self._listing("L-2024")
        candidate_created = candidate is not None
        return [
            {
                "id": "find",
                "label": "Find Area",
                "tabIndex": 0,
                "state": "completed" if has_selected_zone else "current",
                "entityId": selected_id,
                "summary": f"{selected_id} selected and synchronized to the map.",
            },
            {
                "id": "radar",
                "label": "Listing Radar",
                "tabIndex": 1,
                "state": "completed" if candidate_created else "current",
                "entityId": "L-2024",
                "summary": f"{listing['id']} clean; duplicate and hard-rule rows visible.",
            },
            {
                "id": "candidate",
                "label": "Candidate",
                "tabIndex": 2,
                "state": "current" if candidate_created else "next",
                "entityId": "CS-1001" if candidate_created else "L-2024",
                "summary": "CS-1001 created once from L-2024." if candidate_created else "Convert L-2024 to create CS-1001.",
            },
            {
                "id": "sitescore",
                "label": "SiteScore",
                "tabIndex": 3,
                "state": "next" if candidate_created else "blocked",
                "entityId": "CS-1001",
                "summary": "Ready for GO 82 evidence review." if candidate_created else "Blocked until candidate exists.",
            },
            {
                "id": "compare",
                "label": "Compare",
                "tabIndex": 4,
                "state": "next" if candidate_created else "blocked",
                "entityId": "CS-1001",
                "summary": "Compare HZ-01 candidate against HZ-02 pipeline." if candidate_created else "Blocked by missing candidate.",
            },
            {
                "id": "review",
                "label": "Review",
                "tabIndex": 5,
                "state": "blocked" if not candidate_created else "next",
                "entityId": "RV-1001" if candidate_created else None,
                "summary": "Reasoned review is available after scoring gate." if candidate_created else "No candidate review packet yet.",
            },
        ]


def search_geocode(
    service: Any,
    *,
    address: str,
    actor_role_id: str,
    actor_name: str | None,
    correlation_id: str | None,
    geocode_provider: Callable[[str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Admit, look up, then record one address search.

    ``service`` is a ``NetworkListingService`` or the tenant proxy of the live
    resolver. Admission is a plain read there and takes no tenant lock; each
    record call is its own locked transaction. The billable HTTP lookup sits
    between them, so neither is held while the provider answers.
    """
    actor = {"actor_role_id": actor_role_id, "actor_name": actor_name}
    admitted = service.admit_geocode_search(address=address, **actor)
    trimmed = admitted["address"]
    corr_id = (correlation_id or "").strip() or f"corr-geocode-{uuid.uuid4().hex[:12]}"

    def reject(error: RuntimeError) -> RuntimeError:
        service.record_geocode_search_rejection(
            address=trimmed, reason=str(error), correlation_id=corr_id, **actor
        )
        return error

    if admitted["savedRecordId"] is not None:
        raise reject(NetworkListingPolicyError(
            "GEOCODE_BILLING_GUARD_UNCHANGED_ADDRESS: address is unchanged after "
            f"normalization; {admitted['savedRecordId']} already saves its coordinates (#1418)"
        ))
    if geocode_provider is None:
        raise reject(NetworkListingGeocodeUnavailable(
            "ODP-GEOCODER-UNCONFIGURED: no approved geocode provider is configured"
        ))
    try:
        raw_payload = geocode_provider(trimmed, corr_id)
    except NetworkListingGeocodeUnavailable as exc:
        reject(exc)
        raise
    if not isinstance(raw_payload, dict):
        raise reject(NetworkListingGeocodeUnavailable(
            "ODP-GEOCODER-MALFORMED: provider returned an invalid payload"
        ))
    return service.record_geocode_search(
        address=trimmed, raw_payload=raw_payload, correlation_id=corr_id, **actor
    )


__all__ = [
    "NetworkListingConflict",
    "NetworkListingNotFound",
    "NetworkListingPolicyError",
    "NetworkListingService",
]
