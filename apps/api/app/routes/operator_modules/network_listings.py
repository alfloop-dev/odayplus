"""Operator Console Network Listing Radar routes.

Owns:
- GET /operator/network-listings
- GET /operator/network-listings/listings/{id}/history
- GET /operator/network-listings/listings/{id}/photos/{sha256}
- POST /operator/network-listings/listings/{id}/convert
- POST /operator/network-listings/listings/{id}/merge
- POST /operator/network-listings/listings/{id}/archive

The routes wrap NetworkListingService and keep write auth/idempotency headers at
the HTTP boundary. They compose through apps.api.app.routes.operator.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import partial
from typing import Annotated, Any, Literal

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    status,
)
from pydantic import BaseModel, ConfigDict, Field

from apps.api.app.routes._common import reset_allowed_guard
from apps.api.app.routes.operator_modules.live_service import resolve_service
from modules.external_data.application.assisted_intake import validate_url
from modules.external_data.security import contains_sensitive_submission_material
from modules.listing.application.intake_authorization import (
    authorize_intake_action,
    can_read_listing_photo_content,
    collection_rows_are_scope_projected,
    deferred_denials,
    has_recorded_legal_hold,
    intake_resource_in_scope,
    mask_intake,
    mask_listing,
    mask_listing_history,
)
from modules.listing.application.intake_workflow_bootstrap import IntakeWorkflowUnavailable
from modules.listing.domain.intake_states import AssignmentState
from modules.opsboard.application.network_listings import (
    NetworkListingConflict,
    NetworkListingFlagReadFailed,
    NetworkListingGeocodeUnavailable,
    NetworkListingNotFound,
    NetworkListingPhotoUnavailable,
    NetworkListingPolicyError,
    NetworkListingPreconditionRequired,
    NetworkListingService,
    NetworkListingVersionUnavailable,
    NetworkListingWriteUnavailable,
    RetryState,
    recorded_flag_refusals,
)
from modules.opsboard.application.network_listings import (
    search_geocode as run_geocode_search,
)
from modules.opsboard.application.network_read_scope import (
    project_intake_record,
    project_listing_snapshot,
    record_in_scope,
)
from modules.opsboard.application.operator_actor import operator_actor
from shared.api.errors import ErrorResponse
from shared.audit import InMemoryAuditLog
from shared.auth import Action, DataClassification, Principal, Role, rbac_allows
from shared.infrastructure.persistence.assisted_listing_intake import (
    AssistedIntakePersistenceConflict,
)
from shared.jobs.queue import JobFenceRejectedError


def _inbox_value_withheld(item: dict[str, Any], key: str) -> bool:
    return (item.get(f"{key}_masked") is True or key in (item.get("masked_fields") or [])
            or any(field.get("field_path") == key and field.get("masked") is True
                   for field in (item.get("fields") or []) if isinstance(field, dict)))


def _visible_inbox_value(item: dict[str, Any], key: str) -> Any:
    """Filtering/search must not make a withheld value observable through membership."""
    return None if _inbox_value_withheld(item, key) else item.get(key)


def _inbox_instant(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return instant.astimezone(UTC) if instant.utcoffset() is not None else None
    except ValueError:
        return None


def _inbox_query_instant(value: str | None, name: str) -> datetime | None:
    if value is None:
        return None
    instant = _inbox_instant(value)
    if instant is None:
        raise HTTPException(422, f"{name} requires an ISO 8601 timestamp with timezone")
    return instant


def _inbox_visibility(item: dict[str, Any]) -> tuple[bool, bool | None]:
    fields = [field for field in (item.get("fields") or []) if isinstance(field, dict)]
    parsed = item.get("parsedFields") or {}
    parsed = parsed if isinstance(parsed, dict) else {}
    masked = bool(item.get("masked_fields")) or any(
        value is True for key, value in item.items() if key.endswith("_masked")
    ) or any(field.get("masked") is True for field in fields) or any(
        isinstance(field, dict) and field.get("masked") is True for field in parsed.values()
    )
    restricted = None if not fields and not parsed else False
    for field in fields:
        classification = field.get("classification", "RESTRICTED")
        try:
            level = (classification if isinstance(classification, DataClassification)
                     else DataClassification[str(classification).upper()])
        except (KeyError, TypeError):
            level = DataClassification.HIGHLY_RESTRICTED
        if level >= DataClassification.RESTRICTED:
            restricted = True
    # These are the existing parsedFields classifications in mask_intake.
    if any(key in parsed for key in ("contactPhone", "brokerEmail", "privateNotes")):
        restricted = True
    return masked, restricted


def _project_inbox_visibility(item: dict[str, Any]) -> dict[str, Any]:
    projected = dict(item)
    for key in ("sourceId", "submittedBy", "ownerSubjectId", "assignedAreaId", "assignmentStatus",
                "submittedAt", "updatedAt", "lastObservedAt", "dueAt", "canonicalUrl", "failure"):
        if key in item:
            projected[key] = _visible_inbox_value(item, key)
    for authority, legacy in (("submittedBy", "submitter"), ("ownerSubjectId", "owner")):
        if item.get(authority) is not None and projected.get(authority) is None:
            projected[legacy] = None
    projected["masked"], projected["restricted"] = _inbox_visibility(item)
    return projected


def is_record_owner(principal: Principal, record: dict[str, Any]) -> bool:
    owner = record.get("owner")
    submitter = record.get("submitter")
    sentinels = {"system", "unassigned", "SYSTEM", "UNASSIGNED", None, ""}
    ownership_subjects = {subject for subject in (owner, submitter) if subject not in sentinels}
    return principal.subject_id in ownership_subjects


class NetworkListingActorPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    actorRoleId: str = "expansionManager"
    actorName: str | None = None
    reason: str | None = None


class RiskDisclosurePayload(NetworkListingActorPayload):
    """Actor payload for a high-impact write that must disclose its risk.

    ``riskSummary`` is the text the caller actually showed the operator, and
    ``riskAcknowledged`` records that they accepted it. Both are caller-owned
    on purpose: the server cannot attest to a disclosure it wrote itself.
    """

    riskSummary: str | None = None
    riskAcknowledged: bool = False


class NetworkListingMergePayload(RiskDisclosurePayload):
    targetListingId: str
    targetIfMatch: str | None = None
    expectedActorSubjectId: str | None = None


class NetworkListingArchivePayload(NetworkListingActorPayload):
    expectedActorSubjectId: str | None = None


class IntakeSubmitPayload(BaseModel):
    model_config = ConfigDict(extra="allow")
    url: str
    heatZoneId: str | None = None
    actorRoleId: str = "expansionManager"
    actorName: str | None = None


class IntakeCorrectPayload(RiskDisclosurePayload):
    fields: dict[str, Any]


class IntakeDecidePayload(RiskDisclosurePayload):
    action: str


class IntakePromotePayload(RiskDisclosurePayload):
    """Promotion carries no extra fields beyond the risk disclosure."""


class GeocodeSearchPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    address: str
    # Accepted for contract compatibility only. The #1418 billing guard reads
    # the tenant's canonical saved addresses and never trusts these values.
    addressChangeKind: Literal["create", "modify", "unchanged"] = "create"
    previousAddress: str | None = None
    heatZoneId: str | None = None


def approved_geocode_provider(
    *,
    env: Mapping[str, str] | None = None,
    client: Any | None = None,
) -> Callable[[str, str], dict[str, Any]]:
    """Adapt the admitted ``geocode.primary_api`` source for address search.

    Product code never imports the frozen provider packages. The persistence
    factory's single composition point supplies the original provider types,
    and the Listing Geo owner's ``admitted_provider()`` applies the original
    live validation (mode, allowlist, licence, credential, HTTPS endpoint).
    Fixture replay is never offered for adoption. Any refusal or upstream
    failure raises ``NetworkListingGeocodeUnavailable`` so nothing is saved.
    """
    from types import SimpleNamespace

    from modules.external_data.geo.pipeline import normalize_address
    from modules.listing.application.native_intake_retrieval_policy import (
        GEO_PROVIDER_ID,
        NativeIntakeGeoUnadmitted,
    )
    from modules.listing.application.pipeline import NativeIntakeGeoOwner
    from shared.infrastructure.persistence.factory import native_intake_geo_provider

    adapter = native_intake_geo_provider()
    unconfigured = (
        f"ODP-GEOCODER-UNCONFIGURED: {GEO_PROVIDER_ID} is not admitted; it needs "
        "ODP_EXTERNAL_PROVIDER_MODE=live, ODP_PRODUCTION_PROVIDER_IDS including it, an HTTPS "
        f"{adapter.endpoint_env_var} and a usable provider credential"
    )

    def lookup(address: str, correlation_id: str) -> dict[str, Any]:
        source_env = os.environ if env is None else env
        # The owner only reads its injected adapter and env for admission.
        owner = NativeIntakeGeoOwner(
            SimpleNamespace(engine=None, queue=None, geo_provider=adapter), env=source_env,
        )
        try:
            endpoint, _licence_end = owner.admitted_provider()
        except NativeIntakeGeoUnadmitted as exc:
            raise NetworkListingGeocodeUnavailable(f"{unconfigured} ({exc})") from exc
        provider = adapter.provider_type(
            client=client if client is not None else adapter.client_type(endpoint),
            env=source_env,
            mode=adapter.live_mode,
            retry_budget=0,
            correlation_id=correlation_id,
        )
        try:
            candidate, payload = provider.lookup_with_payload(normalize_address(address))
        except adapter.config_error as exc:
            raise NetworkListingGeocodeUnavailable(unconfigured) from exc
        except adapter.provider_error as exc:
            code = getattr(exc, "code", None) or "provider_error"
            raise NetworkListingGeocodeUnavailable(
                f"ODP-GEOCODER-UNAVAILABLE: {GEO_PROVIDER_ID} refused or failed ({code})"
            ) from exc
        rows: list[dict[str, Any]] = []
        if candidate is not None and "malformed_provider_response" not in candidate.quality_flags:
            observed = candidate.provider_observed_at
            # The candidate fills an unstated admin level from the searched
            # address; read what the provider actually said instead.
            nested = payload.get("result")
            stated = nested if isinstance(nested, Mapping) else payload
            rows.append({
                "latitude": candidate.latitude,
                "longitude": candidate.longitude,
                "precision": candidate.precision,
                "confidence": candidate.confidence,
                "provider_id": candidate.provider,
                "provider_request_id": candidate.provider_request_id,
                "observed_at": observed.isoformat() if observed is not None else None,
                "admin_city": stated.get("city") or stated.get("admin_city"),
                "admin_district": stated.get("district") or stated.get("admin_district"),
                "formatted_address": stated.get("formatted_address"),
            })
        return {"results": rows, "upstream": GEO_PROVIDER_ID}

    lookup.approved_provider_id = GEO_PROVIDER_ID  # type: ignore[attr-defined]
    return lookup


class GeocodeSelectedPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    latitude: float
    longitude: float
    precision: str
    confidence: float | None = None
    provider: str
    providerRequestId: str
    formattedAddress: str = ""
    observedAt: str | None = None
    h3Index: str | None = None


class GeocodeAdoptPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["candidate_selected", "low_confidence_override", "search_rejected"]
    addressRaw: str
    heatZoneId: str | None = None
    candidateId: str | None = None
    selected: GeocodeSelectedPayload | None = None
    flags: list[str] = Field(default_factory=list)
    requirement: Literal["auto_selectable", "explicit_review_required"] = "auto_selectable"
    reviewReason: str | None = None
    reviewAcknowledged: bool = False
    riskSummary: str = ""
    expectedVersion: int | None = Field(default=None, ge=1)


class NetworkListingReadResponse(BaseModel):
    """The recorded hard-rule verdict; other authorized listing fields survive."""

    model_config = ConfigDict(extra="allow")

    hardRuleFailures: list[str] | None = Field(
        default=None,
        description=(
            "Recorded hard-rule failures. Null or absent means unmeasured, not passed. "
            "An empty array means a recorded check found no failures; a nonempty "
            "array names recorded failures. This field alone does not authorize promotion."
        ),
    )


class HeatZoneAvailabilityReadResponse(BaseModel):
    state: Literal["available", "unavailable"]
    source: Literal["canonical-heatzone"]
    count: int | None = Field(default=None, ge=0)
    code: str | None = None
    message: str | None = None


class NetworkListingRadarReadResponse(BaseModel):
    """Narrow read contract preserving the existing authorized snapshot fields."""

    model_config = ConfigDict(extra="allow")

    listings: list[NetworkListingReadResponse]
    heatZoneAvailability: HeatZoneAvailabilityReadResponse | None = None


class ListingHistoryVersionRef(BaseModel):
    """The existing record behind one history entry."""

    kind: Literal["SOURCE_SNAPSHOT", "PUBLISHED_REVISION", "MANUAL_CORRECTION", "LISTING_STATUS"]
    sourceSnapshotId: str | None = None
    parserRunId: str | None = None
    listingRevisionId: str | None = None
    revisionNo: int | None = None
    correctionId: str | None = None
    auditEventId: str | None = None


class ListingPhotoReference(BaseModel):
    objectUri: str | None = Field(description="Null when the caller's clearance does not cover photo sources.")
    contentSha256: str
    disposition: Literal["USABLE", "REJECTED", "INVALIDATED"]
    reason: str | None = None


class ListingPhotoStateResponse(BaseModel):
    tenantId: str
    listingId: str
    status: Literal["HAS_PHOTO", "NO_PHOTO", "REJECTED", "INVALIDATED"]
    label: str
    reason: str | None = None
    version: ListingHistoryVersionRef | None = None
    recordedAt: str | None = None
    photos: list[ListingPhotoReference]


class ListingPhotoRecordResponse(BaseModel):
    current: ListingPhotoStateResponse
    history: list[ListingPhotoStateResponse]


class ListingFieldChangeResponse(BaseModel):
    field: str
    before: str | float | None = None
    after: str | float | None = None
    correctionRef: str | None = None
    masked: bool = False


class ListingVersionResponse(BaseModel):
    version: ListingHistoryVersionRef
    recordedAt: str
    changeKind: str
    changes: list[ListingFieldChangeResponse]
    unavailableReason: str | None = None


class ListingHistoryResponse(BaseModel):
    """Photo status and published changes of one listing, oldest first."""

    tenantId: str
    listingId: str
    photos: ListingPhotoRecordResponse
    versions: list[ListingVersionResponse]


def create_network_listings_sub_router(
    service: NetworkListingService,
    *,
    require_view_permission_fn: Callable[..., Any],
    require_write_permission_fn: Callable[..., Any],
    audit_log: InMemoryAuditLog | None = None,
    service_resolver: Callable[[Request], Any] | None = None,
    heat_zone_reader: Callable[[Request], dict[str, Any]] | None = None,
    geocode_provider: Callable[[str, str], dict[str, Any]] | None = None,
    allow_reset: bool = True,
) -> APIRouter:
    router = APIRouter(prefix="/network-listings")
    from apps.api.app.routes.operator_modules.listing_searches import (
        create_listing_search_sub_router,
    )
    router.include_router(create_listing_search_sub_router(require_view_permission_fn))

    def reject_sensitive_submission_material(body: IntakeSubmitPayload) -> None:
        payload = body.model_dump()
        payload.update(body.model_extra or {})
        offenders = contains_sensitive_submission_material(payload)
        if offenders:
            if offenders == ["url"]:
                # Preserve this route's original 400 URL-validation response.
                # Other secret fields and token-shaped paths retain 422.
                validate_url(body.url)
            fields = ", ".join(sorted(offenders))
            raise HTTPException(
                status_code=422,
                detail=(
                    "assisted listing intake does not accept credentials, "
                    f"cookies, bearer tokens, or private API endpoints: {fields}"
                ),
            )

    def get_principal(request: Request) -> Any:
        principal = getattr(request.state, "operator_principal", None)
        if principal is None:
            from apps.api.oday_api.security.dependencies import principal_from_headers

            principal = principal_from_headers(request.headers)
        return principal

    def get_operator_role_id(request: Request) -> str | None:
        return getattr(request.state, "operator_role_id", None)

    def active_service(request: Request) -> Any:
        return resolve_service(request, service, service_resolver)

    @contextmanager
    def command_check(request: Request, authorize: Callable[..., None] | None = None,
                      ) -> Iterator[Callable[..., None] | None]:
        """Yield the grant check a command repeats inside its own transaction.

        Enclose the whole service call: the refusal is recorded once that
        transaction has rolled back and released its locks. A command that
        decides its grant only once, before the call, passes no check.
        """
        with deferred_denials(audit_log) as audit, recorded_flag_refusals(
            audit, get_principal(request), Action.UPDATE,
            correlation_id=request.headers.get("x-correlation-id"),
        ):
            check = partial(authorize, audit=audit) if authorize is not None else None
            try:
                yield check
            except NetworkListingFlagReadFailed as exc:
                if check is not None:
                    check(exc.record, flag_read_failed=True)
                raise

    def authorize_retry(request: Request, current: dict[str, Any], *, audit: Any,
                        flag_read_failed: bool = False) -> None:
        """The caller's grant on the retry of one stored case."""
        authorize_intake_action(
            get_principal(request),
            "reopen_quarantine" if current.get("stage") == "QUARANTINED" else "reopen_failed",
            resource=current,
            operator_role_id=get_operator_role_id(request),
            audit_log=audit,
            correlation_id=request.headers.get("x-correlation-id"), flag_read_failed=flag_read_failed,
        )

    def read_intakes(request: Request, intake_id: str | None = None, **filters: Any) -> tuple[list[dict[str, Any]], Any]:
        """Stored rows, with the retry rule of the same read for a caller who may write."""
        reader = active_service(request)
        # The same permission the write guard of the command asks for.
        if rbac_allows(get_principal(request), "listing", Action.UPDATE):
            return reader.read_intakes(intake_id, **filters)
        return [reader.get_intake(intake_id)] if intake_id is not None else reader.list_intakes(**filters), None

    def retry_states(request: Request, availability: Callable[..., dict[str, RetryState]] | None,
                     stored: Iterable[dict[str, Any]], shown: list[dict[str, Any]]) -> dict[str, RetryState]:
        """Whether this caller's retry of each shown case would be accepted now.

        ``availability`` comes with the rows from ``read_intakes``; None offers nothing.
        ``stored`` are the rows as the service returned them, because the shown
        ones may be masked. Asking is not an attempt, so it leaves no record. A
        case this caller may not retry has no entry, whatever its job says.
        """
        rows, wanted = [], {item["id"] for item in shown}
        for row in stored:
            if availability is not None and row["id"] in wanted:
                try:
                    authorize_retry(request, row, audit=None)
                except HTTPException:
                    continue
                rows.append(row)
        return availability(
            rows, tenant_id=get_principal(request).tenant_id,
            job_queue=getattr(request.app.state, "job_queue", None),
        ) if rows else {}

    def with_retry_availability(states: dict[str, RetryState], shown: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Add the one answer the row text, the retry button and the filter share."""
        return [{**item, "retryAvailable": states[item["id"]].available if item["id"] in states else False}
                for item in shown]

    def on_retry_side(item: dict[str, Any], state: RetryState | None, retryable: bool) -> bool:
        """Whether the ``retryable`` filter lists a case, by the answer its row shows.

        True lists what can be retried now. False lists only cases that failed
        and cannot be. An unreadable job or flag, and a withheld failure, put a
        case on neither side. A caller who may not retry has no ``state`` and
        is told only of the failure the row itself shows.
        """
        if _inbox_value_withheld(item, "failure"):
            return False
        if state is None:
            state = RetryState(False, item.get("failure") is not None or item.get("stage") == "FAILED")
        return state.available is True if retryable else state.available is False and state.failed is True

    def is_staff_viewer(principal: Principal, operator_role_id: str | None) -> bool:
        is_manager = principal.has_role(Role.SITE_REVIEWER, Role.EXECUTIVE) or operator_role_id in (
            "expansion-manager",
            "expansionManager",
            "site-reviewer",
            "siteReviewer",
            "executive",
        )
        return (
            principal.has_role(Role.EXPANSION_USER)
            or operator_role_id
            in (
                "expansion-staff",
                "expansionStaff",
                "expansion-user",
                "expansion_user",
            )
        ) and not is_manager

    def visible_rows(principal: Principal, operator_role_id: str | None,
                     snap: dict[str, Any]) -> dict[str, Any]:
        """Keep the listing and intake rows this caller may see on the Radar."""
        if is_staff_viewer(principal, operator_role_id):
            if "listings" in snap:
                snap["listings"] = [
                    lst for lst in snap["listings"] if is_record_owner(principal, lst)
                ]
            if "assistedIntakes" in snap:
                snap["assistedIntakes"] = [
                    intake
                    for intake in snap["assistedIntakes"]
                    if is_record_owner(principal, intake)
                ]

        if collection_rows_are_scope_projected(principal):
            snap = project_listing_snapshot(principal, snap)
        return snap

    def listing_is_visible(
        principal: Principal,
        operator_role_id: str | None,
        listing: Any,
    ) -> bool:
        """Return whether one stored listing row appears on this caller's Radar.

        Mirrors ``snapshot(tenant_id=principal.tenant_id)`` + ``visible_rows``
        without building a full snapshot or mutating the raw dict returned by
        ``get_listing``.
        """
        if not isinstance(listing, dict):
            return False
        visible_tenant = (
            principal.tenant_id.strip()
            if isinstance(principal.tenant_id, str)
            else ""
        )
        if not visible_tenant or listing.get("tenantId") != visible_tenant:
            return False
        if is_staff_viewer(principal, operator_role_id) and not is_record_owner(principal, listing):
            return False
        if collection_rows_are_scope_projected(principal) and not record_in_scope(principal, listing):
            return False
        return True

    def read_visible_listing(request: Request, listing_id: str, correlation_id: str | None,
                             method: str, **arguments: Any) -> tuple[Principal, dict[str, Any]]:
        """Read one listing's evidence only if the Radar list shows it to this caller."""
        principal = get_principal(request)
        operator_role_id = get_operator_role_id(request)
        authorize_intake_action(principal, "view", operator_role_id=operator_role_id, audit_log=audit_log,
                                correlation_id=correlation_id, tenant_id=principal.tenant_id)
        owner = active_service(request)
        listing = owner.get_listing(listing_id)
        if listing is None or listing.get("id") != listing_id or not listing_is_visible(
            principal, operator_role_id, listing
        ):
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"listing {listing_id} not found")
        try:
            return principal, getattr(owner, method)(principal=principal, listing_id=listing_id, **arguments)
        except NetworkListingNotFound as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except NetworkListingVersionUnavailable as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
        except NetworkListingPhotoUnavailable as exc:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    require_reset_allowed = reset_allowed_guard(
        allow_reset=allow_reset,
        resource_label="network listing",
    )

    @router.get("", dependencies=[Depends(require_view_permission_fn)],
                response_model=NetworkListingRadarReadResponse)
    @router.get("/", dependencies=[Depends(require_view_permission_fn)],
                response_model=NetworkListingRadarReadResponse)
    def get_network_listings(
        request: Request,
        selected_heat_zone_id: str | None = Query(default=None, alias="selectedHeatZoneId"),
        lens: str | None = None,
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        principal = get_principal(request)
        operator_role_id = get_operator_role_id(request)
        authorize_intake_action(
            principal,
            "view",
            collection_scope=(
                {"heatZoneId": selected_heat_zone_id} if selected_heat_zone_id else None
            ),
            operator_role_id=operator_role_id,
            audit_log=audit_log,
            correlation_id=x_correlation_id,
            tenant_id=principal.tenant_id,
        )
        snap = active_service(request).snapshot(
            selected_heat_zone_id=selected_heat_zone_id,
            lens=lens,
            correlation_id=x_correlation_id,
            tenant_id=principal.tenant_id,
        )
        if heat_zone_reader is not None:
            from modules.opsboard.application.network_heat_zones import project_canonical_heat_zones

            snap = project_canonical_heat_zones(snap, heat_zone_reader(request),
                                               principal=principal, selected_id=selected_heat_zone_id)

        snap = visible_rows(principal, operator_role_id, snap)

        if "listings" in snap:
            snap["listings"] = [mask_listing(principal, lst) for lst in snap["listings"]]
        if "assistedIntakes" in snap:
            snap["assistedIntakes"] = [
                mask_intake(principal, intake) for intake in snap["assistedIntakes"]
            ]
        if (snap.get("heatZoneAvailability") or {}).get("state") == "unavailable":
            snap["counts"] = {**snap.get("counts", {}), "heatZones": None}
        return snap

    @router.get("/listings/{listing_id}/history", dependencies=[Depends(require_view_permission_fn)],
                response_model=ListingHistoryResponse)
    def get_listing_history(
        listing_id: str,
        request: Request,
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        principal, history = read_visible_listing(request, listing_id, x_correlation_id, "listing_history")
        return mask_listing_history(principal, history)

    @router.get("/listings/{listing_id}/photos/{content_sha256}",
                dependencies=[Depends(require_view_permission_fn)], response_class=Response,
                responses={200: {"content": {"image/*": {"schema": {"type": "string", "format": "binary"}}}}})
    def get_listing_photo(
        listing_id: str,
        request: Request,
        content_sha256: Annotated[str, Path(pattern="^[0-9a-f]{64}$")],
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> Response:
        if not can_read_listing_photo_content(get_principal(request)):
            raise HTTPException(status.HTTP_403_FORBIDDEN, detail="FIELD_MASKED")
        _, photo = read_visible_listing(request, listing_id, x_correlation_id, "listing_photo_content",
                                        content_sha256=content_sha256)
        return Response(content=photo["data"], media_type=photo["mediaType"], headers={
            "Content-Disposition": f'attachment; filename="listing-photo-{photo["sha256"][:12]}.bin"',
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
            "X-Content-SHA256": photo["sha256"]})

    @router.post(
        "/reset",
        dependencies=[
            Depends(require_write_permission_fn),
            Depends(require_reset_allowed),
        ],
    )
    def reset_network_listings(request: Request) -> dict[str, Any]:
        return active_service(request).reset()

    @router.post(
        "/listings/{listing_id}/convert",
        dependencies=[Depends(require_write_permission_fn)],
    )
    def convert_listing(
        request: Request,
        listing_id: str,
        body: NetworkListingActorPayload,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        try:
            principal = get_principal(request)
            operator_role_id = get_operator_role_id(request)
            listing = active_service(request)._listing(listing_id)
            has_legal_hold = has_recorded_legal_hold(listing)
            first_actor_id = listing.get("submitter") or listing.get("owner")
            actor = operator_actor(principal)

            authorize_intake_action(
                principal,
                "convert",
                resource=listing,
                risk_acknowledged=body.model_extra.get("riskAcknowledged")
                or getattr(body, "riskAcknowledged", False),
                risk_summary=body.model_extra.get("riskSummary")
                or getattr(body, "riskSummary", None),
                first_actor_id=first_actor_id,
                has_legal_hold=has_legal_hold,
                operator_role_id=operator_role_id,
                audit_log=audit_log,
                correlation_id=x_correlation_id,
            )

            with command_check(request):
                result = active_service(request).convert_listing(
                    listing_id=listing_id,
                    actor_role_id=actor.role_id,
                    actor_name=actor.subject_id,
                    idempotency_key=idempotency_key,
                    correlation_id=x_correlation_id,
                )

            if "listing" in result:
                result["listing"] = mask_listing(principal, result["listing"])
            if "candidate" in result:
                result["candidate"] = mask_listing(principal, result["candidate"])
            return result
        except NetworkListingWriteUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except NetworkListingNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except NetworkListingConflict as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except NetworkListingPolicyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post(
        "/listings/{listing_id}/merge",
        dependencies=[Depends(require_write_permission_fn)],
    )
    def merge_listing(
        request: Request,
        listing_id: str,
        body: NetworkListingMergePayload,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
        if_match: str | None = Header(default=None, alias="If-Match"),
        if_actor_match: str | None = Header(default=None, alias="If-Actor-Match"),
    ) -> dict[str, Any]:
        try:
            principal = get_principal(request)
            operator_role_id = get_operator_role_id(request)
            actor = operator_actor(principal)
            if if_actor_match is not None and if_actor_match != actor.subject_id:
                raise NetworkListingConflict("ACTOR_CONTEXT_CONFLICT")
            if body.expectedActorSubjectId is not None and body.expectedActorSubjectId != actor.subject_id:
                raise NetworkListingConflict("ACTOR_CONTEXT_CONFLICT")

            def authorize_current(resource: dict[str, Any], *, audit: Any,
                                  flag_read_failed: bool = False) -> None:
                authorize_intake_action(
                    principal, "merge", resource=resource,
                    risk_acknowledged=body.riskAcknowledged,
                    risk_summary=body.riskSummary,
                    first_actor_id=resource.get("proposer") or resource.get("submitter"),
                    has_legal_hold=has_recorded_legal_hold(resource),
                    operator_role_id=operator_role_id, audit_log=audit,
                    correlation_id=x_correlation_id, flag_read_failed=flag_read_failed,
                )

            with command_check(request, authorize_current) as check:
                result = active_service(request).merge_listing(
                    source_listing_id=listing_id,
                    target_listing_id=body.targetListingId,
                    target_if_match=body.targetIfMatch,
                    reason=body.reason or "",
                    risk_summary=body.riskSummary,
                    risk_acknowledged=body.riskAcknowledged,
                    actor_role_id=actor.role_id,
                    actor_name=actor.subject_id,
                    idempotency_key=idempotency_key,
                    correlation_id=x_correlation_id,
                    if_match=if_match,
                    authorize_existing=check,
                )

            if "source" in result:
                result["source"] = mask_listing(principal, result["source"])
            if "target" in result:
                result["target"] = mask_listing(principal, result["target"])
            return result
        except NetworkListingWriteUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except NetworkListingNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except NetworkListingConflict as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except NetworkListingPreconditionRequired as exc:
            raise HTTPException(status_code=428, detail=str(exc)) from exc
        except NetworkListingVersionUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except NetworkListingPolicyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post(
        "/listings/{listing_id}/archive",
        dependencies=[Depends(require_write_permission_fn)],
    )
    def archive_listing(
        request: Request,
        listing_id: str,
        body: NetworkListingArchivePayload,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
        if_match: str | None = Header(default=None, alias="If-Match"),
        if_actor_match: str | None = Header(default=None, alias="If-Actor-Match"),
    ) -> dict[str, Any]:
        try:
            principal = get_principal(request)
            operator_role_id = get_operator_role_id(request)
            actor = operator_actor(principal)
            if if_actor_match is not None and if_actor_match != actor.subject_id:
                raise NetworkListingConflict("ACTOR_CONTEXT_CONFLICT")
            if body.expectedActorSubjectId is not None and body.expectedActorSubjectId != actor.subject_id:
                raise NetworkListingConflict("ACTOR_CONTEXT_CONFLICT")

            def authorize_current(resource: dict[str, Any], *, audit: Any,
                                  flag_read_failed: bool = False) -> None:
                # Archive has retention semantics distinct from intake cancel.
                # Its hold/terminal guards run in the listing write owner.
                authorize_intake_action(
                    principal, "archive", resource=resource,
                    has_legal_hold=has_recorded_legal_hold(resource),
                    operator_role_id=operator_role_id, audit_log=audit,
                    correlation_id=x_correlation_id, flag_read_failed=flag_read_failed,
                )

            with command_check(request, authorize_current) as check:
                result = active_service(request).archive_listing(
                    listing_id=listing_id,
                    reason=body.reason or "",
                    actor_role_id=actor.role_id,
                    actor_name=actor.subject_id,
                    idempotency_key=idempotency_key,
                    correlation_id=x_correlation_id,
                    if_match=if_match,
                    authorize_existing=check,
                )

            if "listing" in result:
                result["listing"] = mask_listing(principal, result["listing"])
            return result
        except NetworkListingWriteUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except NetworkListingNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except NetworkListingConflict as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except NetworkListingPreconditionRequired as exc:
            raise HTTPException(status_code=428, detail=str(exc)) from exc
        except NetworkListingVersionUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except NetworkListingPolicyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    # --- Assisted Ingestion (Intake) Routes (ODP-OC-R5-001) ---

    @router.post(
        "/intake/submit",
        dependencies=[Depends(require_write_permission_fn)],
    )
    def submit_intake(
        request: Request,
        body: IntakeSubmitPayload,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
        x_async_intake: str | None = Header(default=None, alias="X-Async-Intake"),
    ) -> dict[str, Any]:
        try:
            reject_sensitive_submission_material(body)

            # Backpressure Check
            job_queue = getattr(request.app.state, "job_queue", None)
            if job_queue is not None:
                if job_queue.count_active_jobs() >= 200:
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail="BACKPRESSURE_ACTIVE",
                        headers={"Retry-After": "30"},
                    )

            principal = get_principal(request)
            operator_role_id = get_operator_role_id(request)
            actor = operator_actor(principal)

            # Submitting a URL creates a new intake inside the caller's scope;
            # there is no existing object to read a tenant from, so the heat
            # zone travels as a collection filter and the verified principal
            # tenant is the declared query scope.
            authorize_intake_action(
                principal,
                "submit_url",
                collection_scope={"heatZoneId": body.heatZoneId},
                operator_role_id=operator_role_id,
                audit_log=audit_log,
                correlation_id=x_correlation_id,
                tenant_id=principal.tenant_id,
            )

            is_async = x_async_intake == "true"

            with deferred_denials(audit_log) as audit:
                result = active_service(request).submit_intake(
                    url=body.url,
                    heat_zone_id=body.heatZoneId,
                    actor_role_id=actor.role_id,
                    actor_name=actor.subject_id,
                    idempotency_key=idempotency_key,
                    correlation_id=x_correlation_id,
                    job_queue=job_queue,
                    async_intake=is_async,
                    tenant_id=actor.tenant_id,
                    authorize_existing=lambda intake: authorize_intake_action(
                        principal, "view", resource=intake,
                        operator_role_id=operator_role_id, audit_log=audit,
                        correlation_id=x_correlation_id,
                    ),
                )
            return mask_intake(principal, result)
        except IntakeWorkflowUnavailable as exc:
            raise HTTPException(503, "INTAKE_WORKFLOW_POLICY_UNAVAILABLE") from exc
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except NetworkListingNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except (NetworkListingConflict, AssistedIntakePersistenceConflict) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except NetworkListingPolicyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get(
        "/intake",
        dependencies=[Depends(require_view_permission_fn)],
    )
    def list_intakes(
        request: Request,
        selected_heat_zone_id: str | None = Query(default=None, alias="selectedHeatZoneId"),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=10, alias="pageSize", ge=1, le=100),
        search: str = Query(default="", max_length=200),
        saved_view: str = Query(default="all", alias="savedView"),
        intake_method: str = Query(default="", alias="intakeMethod"),
        intake_stage: str = Query(default="", alias="intakeStage"),
        match_outcome: str = Query(default="", alias="matchOutcome"),
        sla_state: str = Query(default="", alias="slaState"),
        source_id: str = Query(default="", alias="sourceId", max_length=200),
        submitted_by: str = Query(default="", alias="submittedBy", max_length=200),
        owner_id: str = Query(default="", alias="ownerId", max_length=200),
        assignment_status: Annotated[AssignmentState | None, Query(alias="assignmentStatus")] = None,
        assigned_area_id: str = Query(default="", alias="assignedAreaId", max_length=200),
        observed_from: str | None = Query(default=None, alias="observedFrom", max_length=64, json_schema_extra={"format": "date-time"}),
        observed_to: str | None = Query(default=None, alias="observedTo", max_length=64, json_schema_extra={"format": "date-time"}),
        updated_from: str | None = Query(default=None, alias="updatedFrom", max_length=64, json_schema_extra={"format": "date-time"}),
        updated_to: str | None = Query(default=None, alias="updatedTo", max_length=64, json_schema_extra={"format": "date-time"}),
        masked: bool | None = Query(default=None),
        restricted: bool | None = Query(default=None),
        retryable: bool | None = Query(default=None),
        sort_by: str = Query(default="updatedAt", alias="sortBy"),
        sort_order: str = Query(default="desc", alias="sortOrder", pattern="^(asc|desc)$"),
    ) -> dict[str, Any]:
        observed_start = _inbox_query_instant(observed_from, "observedFrom")
        observed_end = _inbox_query_instant(observed_to, "observedTo")
        updated_start = _inbox_query_instant(updated_from, "updatedFrom")
        updated_end = _inbox_query_instant(updated_to, "updatedTo")
        if ((observed_start and observed_end and observed_start > observed_end)
                or (updated_start and updated_end and updated_start > updated_end)):
            raise HTTPException(422, "Date range start must not follow its end")
        principal = get_principal(request)
        operator_role_id = get_operator_role_id(request)
        correlation_id = request.headers.get("x-correlation-id") or request.headers.get(
            "X-Correlation-Id"
        )
        # Listing intakes is a collection query: the heat zone is a filter on
        # that query, never a stand-in target resource.
        authorize_intake_action(
            principal,
            "view",
            collection_scope={
                **({"heatZoneId": selected_heat_zone_id} if selected_heat_zone_id else {}),
                **({"assignedAreaId": assigned_area_id} if assigned_area_id else {}),
            } or None,
            operator_role_id=operator_role_id,
            audit_log=audit_log,
            correlation_id=correlation_id,
            tenant_id=principal.tenant_id,
        )
        intakes, availability = read_intakes(
            request,
            selected_heat_zone_id=selected_heat_zone_id,
            tenant_id=principal.tenant_id,
        )

        is_manager = principal.has_role(Role.SITE_REVIEWER, Role.EXECUTIVE) or operator_role_id in (
            "expansion-manager",
            "expansionManager",
            "site-reviewer",
            "siteReviewer",
            "executive",
        )
        is_staff = (
            principal.has_role(Role.EXPANSION_USER)
            or operator_role_id
            in (
                "expansion-staff",
                "expansionStaff",
                "expansion-user",
                "expansion_user",
            )
        ) and not is_manager

        if is_staff:
            intakes = [intake for intake in intakes if is_record_owner(principal, intake)]
        intakes = stored = [i for i in intakes if intake_resource_in_scope(principal, i)]
        if collection_rows_are_scope_projected(principal):
            intakes = [project_intake_record(intake) for intake in intakes]
        visible = [mask_intake(principal, intake) for intake in intakes]
        visible = [_project_inbox_visibility(item) for item in visible]
        processing_stages = {
            "SUBMITTED",
            "CHECKING_IDENTITY",
            "CHECKING_SOURCE_POLICY",
            "RETRIEVING",
            "PARSING",
            "MATCHING",
        }
        counts = {
            "needsReview": sum(item.get("stage") == "NEEDS_REVIEW" for item in visible),
            "awaitingEntry": sum(
                item.get("stage") == "AWAITING_ASSISTED_ENTRY" for item in visible
            ),
            "processing": sum(item.get("stage") in processing_stages for item in visible),
            "blocked": sum(item.get("stage") in {"QUARANTINED", "FAILED"} for item in visible),
            "ready": sum(item.get("stage") == "READY" for item in visible),
        }

        if saved_view == "needsReview":
            visible = [i for i in visible if i.get("stage") == "NEEDS_REVIEW"]
        elif saved_view == "awaitingEntry":
            visible = [i for i in visible if i.get("stage") == "AWAITING_ASSISTED_ENTRY"]
        elif saved_view == "blocked":
            visible = [i for i in visible if i.get("stage") in {"QUARANTINED", "FAILED"}]
        elif saved_view == "processing":
            visible = [i for i in visible if i.get("stage") in processing_stages]
        elif saved_view == "ready":
            visible = [i for i in visible if i.get("stage") == "READY"]
        if intake_method:
            visible = [i for i in visible if i.get("intakeMethod") == intake_method]
        if intake_stage:
            visible = [i for i in visible if i.get("stage") == intake_stage]
        if match_outcome:
            visible = [
                i for i in visible if (i.get("matchResult") or {}).get("outcome") == match_outcome
            ]
        if sla_state:
            visible = [i for i in visible if i.get("slaState") == sla_state]
        for key, expected in (
            ("sourceId", source_id), ("submittedBy", submitted_by),
            ("ownerSubjectId", owner_id), ("assignmentStatus", assignment_status),
            ("assignedAreaId", assigned_area_id),
        ):
            if expected:
                visible = [i for i in visible if _visible_inbox_value(i, key) == expected]
        for key, start_at, end_at in (
            ("lastObservedAt", observed_start, observed_end),
            ("updatedAt", updated_start, updated_end),
        ):
            if start_at is not None or end_at is not None:
                visible = [i for i in visible
                           if (at := _inbox_instant(_visible_inbox_value(i, key))) is not None
                           and (start_at is None or at >= start_at)
                           and (end_at is None or at <= end_at)]
        for key, expected in (("masked", masked), ("restricted", restricted)):
            if expected is not None:
                visible = [i for i in visible if i.get(key) is expected]
        if search:
            needle = search.casefold()
            visible = [
                i
                for i in visible
                if any(
                    needle in str(_visible_inbox_value(i, k) or "").casefold()
                    for k in ("id", "canonicalUrl", "sourceId", "submitter", "owner", "submittedBy", "ownerSubjectId")
                )
            ]
        states: dict[str, RetryState] = {}
        if retryable is not None:
            # Last, so only the rows every other filter kept are asked about.
            states = retry_states(request, availability, stored, visible)
            visible = [i for i in visible if on_retry_side(i, states.get(i["id"]), retryable)]
        sort_key = sort_by if sort_by in {
            "id", "stage", "sourceId", "updatedAt", "submittedAt", "lastObservedAt", "dueAt",
        } else "updatedAt"
        def ordering_value(item: dict[str, Any]) -> Any:
            value = _visible_inbox_value(item, sort_key)
            if sort_key in {"updatedAt", "submittedAt", "lastObservedAt", "dueAt"}:
                return _inbox_instant(value)
            return value if isinstance(value, str) and value else None
        known = [item for item in visible if ordering_value(item) is not None]
        unknown = [item for item in visible if ordering_value(item) is None]
        known.sort(key=lambda i: (ordering_value(i), i.get("id", "")), reverse=sort_order == "desc")
        unknown.sort(key=lambda i: i.get("id", ""))
        visible = known + unknown
        total = len(visible)
        start = (page - 1) * page_size
        page_items = visible[start : start + page_size]
        if retryable is None:
            states = retry_states(request, availability, stored, page_items)
        evidence_state = (
            "degraded"
            if any(i.get("failure") for i in page_items)
            else ("partial" if any(not i.get("rawSnapshot") for i in page_items) else "complete")
        )
        return {
            "items": with_retry_availability(states, page_items),
            "total": total,
            "page": page,
            "pageSize": page_size,
            "counts": counts,
            "evidenceState": evidence_state,
        }

    @router.get(
        "/intake/{intake_id}",
        dependencies=[Depends(require_view_permission_fn)],
    )
    def get_intake(request: Request, intake_id: str) -> dict[str, Any]:
        try:
            principal = get_principal(request)
            operator_role_id = get_operator_role_id(request)
            (intake,), availability = read_intakes(request, intake_id)
            correlation_id = request.headers.get("x-correlation-id") or request.headers.get(
                "X-Correlation-Id"
            )
            authorize_intake_action(
                principal,
                "view",
                resource=intake,
                operator_role_id=operator_role_id,
                audit_log=audit_log,
                correlation_id=correlation_id,
            )
            shown = project_intake_record(intake) if principal.has_role(Role.OPERATOR_VIEWER) else intake
            masked = [mask_intake(principal, shown)]
            return with_retry_availability(retry_states(request, availability, [intake], masked), masked)[0]
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except NetworkListingNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    @router.post(
        "/intake/{intake_id}/correct",
        dependencies=[Depends(require_write_permission_fn)],
    )
    def correct_intake(
        request: Request,
        intake_id: str,
        body: IntakeCorrectPayload,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        try:
            principal = get_principal(request)
            operator_role_id = get_operator_role_id(request)
            intake = active_service(request).get_intake(intake_id)

            is_identity_affecting = any(
                k in {"providerListingId", "address", "rent", "areaPing"} for k in body.fields
            )
            actor = operator_actor(principal)

            def authorize_existing(current: dict[str, Any], *, audit: Any = audit_log,
                                   flag_read_failed: bool = False) -> None:
                authorize_intake_action(
                    principal,
                    "correct",
                    resource=current,
                    risk_acknowledged=body.riskAcknowledged,
                    risk_summary=body.riskSummary,
                    first_actor_id=current.get("submitter"),
                    is_identity_affecting=is_identity_affecting,
                    has_legal_hold=bool(current.get("hasLegalHold") or current.get("legalHold")),
                    operator_role_id=operator_role_id,
                    audit_log=audit,
                    correlation_id=x_correlation_id, flag_read_failed=flag_read_failed,
                )

            authorize_existing(intake)

            with command_check(request, authorize_existing) as check:
                result = active_service(request).correct_intake(
                    intake_id=intake_id,
                    fields=body.fields,
                    reason=body.reason,
                    risk_summary=body.riskSummary,
                    risk_acknowledged=body.riskAcknowledged,
                    actor_role_id=actor.role_id,
                    actor_name=actor.subject_id,
                    idempotency_key=idempotency_key,
                    correlation_id=x_correlation_id,
                    authorize_existing=check,
                )
            return mask_intake(principal, result)
        except NetworkListingWriteUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except NetworkListingNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except (NetworkListingConflict, AssistedIntakePersistenceConflict) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except NetworkListingPolicyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post(
        "/intake/{intake_id}/decide",
        dependencies=[Depends(require_write_permission_fn)],
        responses={
            428: {"model": ErrorResponse, "description": "The observed Intake version is required"},
            503: {"model": ErrorResponse, "description": "The authoritative Intake version is unavailable"},
        },
    )
    def decide_intake(
        request: Request,
        intake_id: str,
        body: IntakeDecidePayload,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
        if_match: str | None = Header(default=None, alias="If-Match"),
    ) -> dict[str, Any]:
        try:
            principal = get_principal(request)
            operator_role_id = get_operator_role_id(request)
            intake = active_service(request).get_intake(intake_id)
            actor = operator_actor(principal)

            def authorize_existing(current: dict[str, Any], *, audit: Any = audit_log,
                                   flag_read_failed: bool = False) -> None:
                authorize_intake_action(
                    principal,
                    "decide",
                    resource=current,
                    risk_acknowledged=body.riskAcknowledged,
                    risk_summary=body.riskSummary,
                    first_actor_id=current.get("proposer") or current.get("submitter"),
                    has_legal_hold=has_recorded_legal_hold(current),
                    operator_role_id=operator_role_id,
                    audit_log=audit,
                    correlation_id=x_correlation_id, flag_read_failed=flag_read_failed,
                )

            authorize_existing(intake)

            with command_check(request, authorize_existing) as check:
                result = active_service(request).decide_intake(
                    intake_id=intake_id,
                    action=body.action,
                    reason=body.reason,
                    risk_summary=body.riskSummary,
                    risk_acknowledged=body.riskAcknowledged,
                    actor_role_id=actor.role_id,
                    actor_name=actor.subject_id,
                    idempotency_key=idempotency_key,
                    correlation_id=x_correlation_id,
                    target_listing_id=getattr(body, "targetListingId", None),
                    authorize_existing=check,
                    if_match=if_match,
                )
            return mask_intake(principal, result)
        except NetworkListingWriteUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except NetworkListingNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except (NetworkListingConflict, AssistedIntakePersistenceConflict) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except NetworkListingPreconditionRequired as exc:
            raise HTTPException(status_code=428, detail=str(exc)) from exc
        except NetworkListingVersionUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except NetworkListingPolicyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post(
        "/intake/{intake_id}/retry",
        dependencies=[Depends(require_write_permission_fn)],
    )
    def retry_intake(
        request: Request,
        intake_id: str,
        body: NetworkListingActorPayload,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        try:
            principal = get_principal(request)
            intake = active_service(request).get_intake(intake_id)
            actor = operator_actor(principal)
            authorize_retry(request, intake, audit=audit_log)

            job_queue = getattr(request.app.state, "job_queue", None)
            with command_check(request, partial(authorize_retry, request)) as check:
                result = active_service(request).retry_intake(
                    intake_id=intake_id,
                    actor_role_id=actor.role_id,
                    actor_name=actor.subject_id,
                    correlation_id=x_correlation_id,
                    job_queue=job_queue,
                    tenant_id=actor.tenant_id,
                    idempotency_key=idempotency_key,
                    authorize_existing=check,
                )
            return mask_intake(principal, result)
        except IntakeWorkflowUnavailable as exc:
            raise HTTPException(503, "INTAKE_WORKFLOW_POLICY_UNAVAILABLE") from exc
        except NetworkListingWriteUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except NetworkListingNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except (NetworkListingConflict, AssistedIntakePersistenceConflict, JobFenceRejectedError) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except NetworkListingPolicyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post(
        "/intake/{intake_id}/promote",
        dependencies=[Depends(require_write_permission_fn)],
    )
    def promote_intake(
        request: Request,
        intake_id: str,
        body: IntakePromotePayload,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        try:
            principal = get_principal(request)
            operator_role_id = get_operator_role_id(request)
            intake = active_service(request).get_intake(intake_id)
            actor = operator_actor(principal)

            def authorize_existing(current: dict[str, Any], *, audit: Any = audit_log,
                                   flag_read_failed: bool = False) -> None:
                authorize_intake_action(
                    principal,
                    "promote",
                    resource=current,
                    risk_acknowledged=body.riskAcknowledged,
                    risk_summary=body.riskSummary,
                    first_actor_id=current.get("submitter"),
                    has_legal_hold=bool(current.get("hasLegalHold") or current.get("legalHold")),
                    operator_role_id=operator_role_id,
                    audit_log=audit,
                    correlation_id=x_correlation_id, flag_read_failed=flag_read_failed,
                )

            authorize_existing(intake)

            with command_check(request, authorize_existing) as check:
                result = active_service(request).promote_intake(
                    intake_id=intake_id,
                    reason=body.reason,
                    risk_summary=body.riskSummary,
                    risk_acknowledged=body.riskAcknowledged,
                    actor_role_id=actor.role_id,
                    actor_name=actor.subject_id,
                    idempotency_key=idempotency_key,
                    correlation_id=x_correlation_id,
                    authorize_existing=check,
                )

            if "listing" in result:
                result["listing"] = mask_listing(principal, result["listing"])
            if "candidate" in result:
                result["candidate"] = mask_listing(principal, result["candidate"])
            return result
        except NetworkListingWriteUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except NetworkListingNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except (NetworkListingConflict, AssistedIntakePersistenceConflict) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except NetworkListingPolicyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post(
        "/geocode/search",
        dependencies=[Depends(require_view_permission_fn)],
    )
    def search_geocode(
        request: Request,
        body: GeocodeSearchPayload,
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        try:
            principal = get_principal(request)
            try:
                actor = operator_actor(principal)
                actor_name = actor.subject_id
                actor_role_id = actor.role_id
            except PermissionError:
                if (
                    principal.authenticated
                    and principal.subject_id.strip()
                    and principal.tenant_id
                    and principal.tenant_id.strip()
                    and principal.has_role(Role.AUDITOR, Role.COMPLIANCE_OFFICER)
                ):
                    actor_name = principal.subject_id
                    actor_role_id = (
                        Role.AUDITOR.value
                        if principal.has_role(Role.AUDITOR)
                        else Role.COMPLIANCE_OFFICER.value
                    )
                else:
                    raise
            return run_geocode_search(
                active_service(request),
                address=body.address,
                actor_role_id=actor_role_id,
                actor_name=actor_name,
                correlation_id=x_correlation_id,
                geocode_provider=geocode_provider,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except NetworkListingGeocodeUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except NetworkListingPolicyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post(
        "/geocode/adopt",
        dependencies=[Depends(require_write_permission_fn)],
    )
    def adopt_geocode(
        request: Request,
        body: GeocodeAdoptPayload,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
        if_match: str | None = Header(default=None, alias="If-Match"),
    ) -> dict[str, Any]:
        try:
            principal = get_principal(request)
            actor = operator_actor(principal)
            expected_version = body.expectedVersion
            if expected_version is None and if_match is not None:
                cleaned_match = if_match.strip().strip('"').lstrip("W/").strip('"')
                if cleaned_match.isdigit():
                    expected_version = int(cleaned_match)
            with command_check(request):
                result = active_service(request).adopt_geocode(
                    action=body.action,
                    address_raw=body.addressRaw,
                    heat_zone_id=body.heatZoneId,
                    candidate_id=body.candidateId,
                    selected=body.selected.model_dump() if body.selected is not None else None,
                    flags=list(body.flags),
                    requirement=body.requirement,
                    review_reason=body.reviewReason,
                    review_acknowledged=body.reviewAcknowledged,
                    risk_summary=body.riskSummary,
                    actor_role_id=actor.role_id,
                    actor_name=actor.subject_id,
                    idempotency_key=idempotency_key,
                    correlation_id=x_correlation_id,
                    expected_version=expected_version,
                )
            if isinstance(result.get("listing"), dict):
                result["listing"] = mask_listing(principal, result["listing"])
            if isinstance(result.get("candidate"), dict):
                result["candidate"] = mask_listing(principal, result["candidate"])
            return result
        except NetworkListingWriteUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except NetworkListingNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except (NetworkListingConflict, AssistedIntakePersistenceConflict) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except NetworkListingPolicyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    return router


__all__ = ["create_network_listings_sub_router"]
