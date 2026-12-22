"""Photo source status and update history read model for canonical listings.

W12 backend part (ODP-LISTING-RADAR-PHOTOS-HISTORY-261221-DEV, for the
original card ODP-LISTING-RADAR-PHOTOS-HISTORY-261221).

Every listing's photo status is exactly one of four states: has photo,
no photo, rejected, invalidated. Each state names the existing record that
decided it:

- a canonical intake source snapshot / parser run (``source_snapshot_id`` and
  ``parser_run_id``), read through ``intake_correction_lineage.field_lineage``
  and ``effective_value``;
- a published listing revision (``expansion.listing_revisions``);
- an applied human correction (``intake.human_corrections``).

No new identifier is minted. History is appended under the existing
canonical listing identity ``(tenant_id, listing_id)``. The store refuses an
entry for a listing it does not already know, so this model never creates a
listing, intake or case.

Status rules:

- A photo needs an ``object_uri`` and a 64-hex ``content_sha256``.
- Once any entry marks a content hash ``REJECTED`` or ``INVALIDATED``, that
  hash stays unusable for the listing. A later source update, published
  revision or correction that reuses the hash cannot launder it into a
  usable photo. Admitting a photo again requires new content.
- An entry without the photos field, or with an empty value, yields no photo
  with a reason. It does not inherit photos from older entries.

Reads require an authenticated principal in the listing's tenant and go
through the shared fail-closed ``check_tenant_isolation`` guard. Role
authorization stays with the calling service (``NetworkListingService``).

Persistence is only the ``ListingPhotoStore`` protocol plus an in-memory
implementation for tests. Wiring a persistent store into the composition
root is left to the original card.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol

from modules.listing.application.intake_correction_lineage import effective_value, field_lineage
from shared.auth import Principal, check_tenant_isolation

PHOTO_FIELD_PATH = "photos"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class PhotoStatus(StrEnum):
    HAS_PHOTO = "HAS_PHOTO"
    NO_PHOTO = "NO_PHOTO"
    REJECTED = "REJECTED"
    INVALIDATED = "INVALIDATED"


PHOTO_STATUS_LABEL: dict[PhotoStatus, str] = {
    PhotoStatus.HAS_PHOTO: "有圖",
    PhotoStatus.NO_PHOTO: "無圖",
    PhotoStatus.REJECTED: "拒用",
    PhotoStatus.INVALIDATED: "失效",
}


class PhotoDisposition(StrEnum):
    USABLE = "USABLE"
    REJECTED = "REJECTED"
    INVALIDATED = "INVALIDATED"


class PhotoVersionKind(StrEnum):
    SOURCE_SNAPSHOT = "SOURCE_SNAPSHOT"
    PUBLISHED_REVISION = "PUBLISHED_REVISION"
    MANUAL_CORRECTION = "MANUAL_CORRECTION"


class ListingPhotoAccessDenied(PermissionError):
    """The caller may not read this tenant's listing photos or history."""


class ListingPhotoListingUnknown(LookupError):
    """The tenant has no such canonical listing; nothing is created for it."""


@dataclass(frozen=True)
class PhotoVersionRef:
    """Identifiers of the existing record behind one photo history entry."""

    kind: PhotoVersionKind
    source_snapshot_id: str | None = None
    parser_run_id: str | None = None
    listing_revision_id: str | None = None
    revision_no: int | None = None
    correction_id: str | None = None

    @property
    def key(self) -> tuple[str, ...]:
        if self.kind is PhotoVersionKind.PUBLISHED_REVISION:
            return (self.kind.value, str(self.listing_revision_id))
        if self.kind is PhotoVersionKind.MANUAL_CORRECTION:
            return (self.kind.value, str(self.correction_id))
        return (self.kind.value, str(self.source_snapshot_id), str(self.parser_run_id))

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "sourceSnapshotId": self.source_snapshot_id,
            "parserRunId": self.parser_run_id,
            "listingRevisionId": self.listing_revision_id,
            "revisionNo": self.revision_no,
            "correctionId": self.correction_id,
        }


@dataclass(frozen=True)
class ListingPhoto:
    object_uri: str
    content_sha256: str
    disposition: PhotoDisposition = PhotoDisposition.USABLE
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "objectUri": self.object_uri,
            "contentSha256": self.content_sha256,
            "disposition": self.disposition.value,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ListingPhotoEntry:
    """One version of a listing's photo field, taken from an existing record."""

    tenant_id: str
    listing_id: str
    version: PhotoVersionRef
    recorded_at: datetime
    photos: tuple[ListingPhoto, ...]
    absent_reason: str | None = None


@dataclass(frozen=True)
class ListingPhotoState:
    tenant_id: str
    listing_id: str
    status: PhotoStatus
    reason: str | None
    version: PhotoVersionRef | None
    recorded_at: datetime | None
    photos: tuple[ListingPhoto, ...] = ()

    @property
    def label(self) -> str:
        return PHOTO_STATUS_LABEL[self.status]

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenantId": self.tenant_id,
            "listingId": self.listing_id,
            "status": self.status.value,
            "label": self.label,
            "reason": self.reason,
            "version": self.version.to_dict() if self.version else None,
            "recordedAt": self.recorded_at.isoformat() if self.recorded_at else None,
            "photos": [photo.to_dict() for photo in self.photos],
        }


# ---------------------------------------------------------------------------
# Entries from existing records. None of these write anything.
# ---------------------------------------------------------------------------


def _text(value: Any, name: str) -> str:
    text = str(value).strip() if value is not None else ""
    if not text:
        raise ValueError(f"LISTING_PHOTO_{name.upper()}_REQUIRED")
    return text


def _optional_text(value: Any) -> str | None:
    return str(value) if value is not None else None


def _instant(value: Any) -> datetime:
    instant = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
    if not isinstance(instant, datetime) or instant.tzinfo is None:
        raise ValueError("LISTING_PHOTO_RECORDED_AT_REQUIRES_TIMEZONE")
    return instant


def _photos(value: Any) -> tuple[tuple[ListingPhoto, ...], str | None]:
    if value is None or value == []:
        return (), "PHOTO_VALUE_EMPTY"
    if not isinstance(value, list):
        raise ValueError("LISTING_PHOTO_VALUE_MUST_BE_LIST")
    photos = []
    for item in value:
        if not isinstance(item, Mapping):
            raise ValueError("LISTING_PHOTO_ITEM_MUST_BE_OBJECT")
        uri = str(item.get("object_uri") or "").strip()
        digest = str(item.get("content_sha256") or "").strip().lower()
        if not uri or not _SHA256.match(digest):
            continue
        photos.append(ListingPhoto(
            object_uri=uri,
            content_sha256=digest,
            disposition=PhotoDisposition(item.get("disposition") or PhotoDisposition.USABLE),
            reason=_optional_text(item.get("reason")),
        ))
    return tuple(photos), None if photos else "PHOTO_REFERENCE_INCOMPLETE"


def entry_from_intake(intake: Mapping[str, Any], *, recorded_at: Any) -> ListingPhotoEntry:
    """Read the photo field of a canonical intake's source snapshot/parser run.

    The intake must already be resolved to a canonical listing. A field that
    already carries a manual correction is refused here: its effective value
    belongs to that correction record, not to the source snapshot.
    """
    # ``photos`` is not an undeclared internal input, so ``field_lineage``
    # only answers for a field the parser actually emitted.
    present = any(row.get("field_path") == PHOTO_FIELD_PATH for row in intake.get("fields", []))
    field = field_lineage(intake, PHOTO_FIELD_PATH) if present else None
    if field is not None and ("corrected" in field or "effective" in field):
        raise ValueError("LISTING_PHOTO_CORRECTED_FIELD_REQUIRES_CORRECTION_RECORD")
    if field is None:
        photos, absent = (), "PHOTO_FIELD_ABSENT"
    else:
        photos, absent = _photos(effective_value(field))
    return ListingPhotoEntry(
        tenant_id=_text(intake.get("tenant_id"), "tenant_id"),
        listing_id=_text(intake.get("resolved_listing_id"), "resolved_listing_id"),
        version=PhotoVersionRef(
            kind=PhotoVersionKind.SOURCE_SNAPSHOT,
            source_snapshot_id=_text(intake.get("source_snapshot_id"), "source_snapshot_id"),
            parser_run_id=_optional_text(intake.get("parser_run_id")),
        ),
        recorded_at=_instant(recorded_at),
        photos=photos,
        absent_reason=absent,
    )


def entry_from_revision(revision: Mapping[str, Any]) -> ListingPhotoEntry:
    """Read the photo value of a published ``expansion.listing_revisions`` row."""
    values = revision.get("effective_values")
    if not isinstance(values, Mapping):
        raise ValueError("LISTING_PHOTO_EFFECTIVE_VALUES_REQUIRED")
    if PHOTO_FIELD_PATH in values:
        photos, absent = _photos(values[PHOTO_FIELD_PATH])
    else:
        photos, absent = (), "PHOTO_FIELD_ABSENT"
    return ListingPhotoEntry(
        tenant_id=_text(revision.get("tenant_id"), "tenant_id"),
        listing_id=_text(revision.get("listing_id"), "listing_id"),
        version=PhotoVersionRef(
            kind=PhotoVersionKind.PUBLISHED_REVISION,
            source_snapshot_id=_optional_text(revision.get("source_snapshot_id")),
            parser_run_id=_optional_text(revision.get("parser_run_id")),
            listing_revision_id=_text(revision.get("listing_revision_id"), "listing_revision_id"),
            revision_no=int(revision["revision_no"]),
        ),
        recorded_at=_instant(revision.get("created_at")),
        photos=photos,
        absent_reason=absent,
    )


def entry_from_correction(correction: Mapping[str, Any]) -> ListingPhotoEntry:
    """Read an applied ``intake.human_corrections`` row for the photo field.

    The row goes through the same ``field_lineage`` classification and
    masking rule as every other correction, and ``effective_value`` picks its
    after-effective value.
    """
    if correction.get("field_path") != PHOTO_FIELD_PATH:
        raise ValueError("LISTING_PHOTO_CORRECTION_FIELD_MISMATCH")
    if correction.get("status") != "APPLIED":
        raise ValueError("LISTING_PHOTO_CORRECTION_NOT_APPLIED")
    field = field_lineage({"fields": [{
        "field_path": PHOTO_FIELD_PATH,
        "classification": correction.get("field_classification"),
        "masked": False,
        "corrected": correction.get("corrected_value"),
        "effective": correction.get("after_effective_value"),
    }]}, PHOTO_FIELD_PATH)
    photos, absent = _photos(effective_value(field))
    return ListingPhotoEntry(
        tenant_id=_text(correction.get("tenant_id"), "tenant_id"),
        listing_id=_text(correction.get("listing_id"), "listing_id"),
        version=PhotoVersionRef(
            kind=PhotoVersionKind.MANUAL_CORRECTION,
            source_snapshot_id=_optional_text(correction.get("source_snapshot_id")),
            parser_run_id=_optional_text(correction.get("parser_run_id")),
            correction_id=_text(correction.get("correction_id"), "correction_id"),
        ),
        recorded_at=_instant(correction.get("reviewed_at") or correction.get("created_at")),
        photos=photos,
        absent_reason=absent,
    )


# ---------------------------------------------------------------------------
# Storage protocol and test-only in-memory implementation.
# ---------------------------------------------------------------------------


class ListingPhotoStore(Protocol):
    def has_listing(self, tenant_id: str, listing_id: str) -> bool:
        """Whether the canonical listing already exists in this tenant."""

    def append(self, entry: ListingPhotoEntry) -> bool:
        """Append under the existing listing identity; never create a listing.

        Returns ``False`` for an identical replay of an already recorded
        version, and raises for an unknown listing or a conflicting replay.
        """

    def entries(self, tenant_id: str, listing_id: str) -> Sequence[ListingPhotoEntry]:
        """Entries for one tenant's listing, in append order."""


class InMemoryListingPhotoStore:
    """Test store. ``canonical_listings`` stands in for ``expansion.listings``."""

    def __init__(self, canonical_listings: Iterable[tuple[str, str]]) -> None:
        self._listings = frozenset(canonical_listings)
        self._entries: dict[tuple[str, str], list[ListingPhotoEntry]] = {}

    def has_listing(self, tenant_id: str, listing_id: str) -> bool:
        return (tenant_id, listing_id) in self._listings

    def append(self, entry: ListingPhotoEntry) -> bool:
        identity = (entry.tenant_id, entry.listing_id)
        if identity not in self._listings:
            raise ListingPhotoListingUnknown("LISTING_PHOTO_CANONICAL_LISTING_REQUIRED")
        recorded = self._entries.setdefault(identity, [])
        for existing in recorded:
            if existing.version.key == entry.version.key:
                if existing != entry:
                    raise ValueError("LISTING_PHOTO_VERSION_CONFLICT")
                return False
        recorded.append(entry)
        return True

    def entries(self, tenant_id: str, listing_id: str) -> Sequence[ListingPhotoEntry]:
        return tuple(self._entries.get((tenant_id, listing_id), ()))


# ---------------------------------------------------------------------------
# Read model.
# ---------------------------------------------------------------------------


def _state(entry: ListingPhotoEntry, denied: Mapping[str, ListingPhoto]) -> ListingPhotoState:
    usable = tuple(photo for photo in entry.photos
                   if photo.disposition is PhotoDisposition.USABLE and photo.content_sha256 not in denied)
    blocked = [photo if photo.disposition is not PhotoDisposition.USABLE else denied[photo.content_sha256]
               for photo in entry.photos if photo not in usable]
    status, reason = PhotoStatus.HAS_PHOTO, None
    if not usable:
        rejected = [photo for photo in blocked if photo.disposition is PhotoDisposition.REJECTED]
        invalidated = [photo for photo in blocked if photo.disposition is PhotoDisposition.INVALIDATED]
        if rejected:
            status, reason = PhotoStatus.REJECTED, rejected[0].reason or "PHOTO_REJECTED"
        elif invalidated:
            status, reason = PhotoStatus.INVALIDATED, invalidated[0].reason or "PHOTO_INVALIDATED"
        else:
            status, reason = PhotoStatus.NO_PHOTO, entry.absent_reason or "PHOTO_REFERENCE_INCOMPLETE"
    return ListingPhotoState(entry.tenant_id, entry.listing_id, status, reason, entry.version,
                             entry.recorded_at, usable)


class ListingPhotoReadModel:
    def __init__(self, store: ListingPhotoStore) -> None:
        self._store = store

    def record(self, entry: ListingPhotoEntry) -> bool:
        """Append one entry built from an existing record."""
        return self._store.append(entry)

    def history(self, principal: Principal, tenant_id: str, listing_id: str) -> tuple[ListingPhotoState, ...]:
        """Every version with the status it had, oldest first."""
        self._authorize(principal, tenant_id, listing_id)
        ordered = sorted(enumerate(self._store.entries(tenant_id, listing_id)),
                         key=lambda item: (item[1].recorded_at, item[0]))
        denied: dict[str, ListingPhoto] = {}
        states = []
        for _, entry in ordered:
            for photo in entry.photos:
                if photo.disposition is not PhotoDisposition.USABLE:
                    denied.setdefault(photo.content_sha256, photo)
            states.append(_state(entry, denied))
        return tuple(states)

    def current(self, principal: Principal, tenant_id: str, listing_id: str) -> ListingPhotoState:
        states = self.history(principal, tenant_id, listing_id)
        if states:
            return states[-1]
        return ListingPhotoState(tenant_id, listing_id, PhotoStatus.NO_PHOTO, "PHOTO_SOURCE_MISSING", None, None)

    def _authorize(self, principal: Principal, tenant_id: str, listing_id: str) -> None:
        decision = check_tenant_isolation(principal, tenant_id, resource_type="listing_photos",
                                          resource_id=listing_id)
        if not decision.allowed:
            raise ListingPhotoAccessDenied(decision.reason)
        if not self._store.has_listing(tenant_id, listing_id):
            raise ListingPhotoListingUnknown("LISTING_PHOTO_CANONICAL_LISTING_REQUIRED")
