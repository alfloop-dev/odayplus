"""Photo source status and update history of one canonical listing.

Everything here is derived from records the listing already has; nothing is
written and no second history store exists. ``PersistedListingRecords`` reads
the two existing owners:

- normalized SQL: published ``expansion.listing_revisions`` and the applied
  ``intake.human_corrections`` each revision published;
- retained operator intakes: the ``intake.decide.*`` and ``intake.correct``
  audit events kept inside the intake, plus the listing's own archive/merge
  audit events.

Every photo status is exactly one of four states (has photo, no photo,
rejected, invalidated) and names the existing record that decided it.

Status rules:

- A photo needs an ``object_uri`` and a 64-hex ``content_sha256``.
- Once any entry marks a content hash ``REJECTED`` or ``INVALIDATED``, that
  hash stays unusable for the listing. A later source update, published
  revision or correction that reuses the hash cannot launder it into a
  usable photo. Admitting a photo again requires new content.
- An entry without the photos field, or with an empty value, yields no photo
  with a reason. It does not inherit photos from older entries.
- A correction counts only once a decision published it. When the values of an
  older version can no longer be proven (its intake was retried afterwards),
  the version says so instead of showing the newer values.
- Quarantining or rejecting the intake whose photos are current withdraws that
  source: its photos become invalidated, and older ones do not return. This
  follows the intake itself, because a later correction may have matched it to
  another listing or none. A retry that source policy quarantined counts too.

Reads require an authenticated principal in the listing's tenant and go
through the shared fail-closed ``check_tenant_isolation`` guard. Role
authorization and row visibility stay with the calling service and route.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol

from modules.listing.application.intake_correction_lineage import effective_value, field_lineage
from shared.auth import Principal, check_tenant_isolation

PHOTO_FIELD_PATH = "photos"
# Listing values whose changes are shown, with the spellings a published
# revision may carry (the same ones the listing projection already reads).
HISTORY_FIELDS: dict[str, tuple[str, ...]] = {
    "address": ("address",),
    "rent": ("rent", "rent_amount", "rentPerMonth"),
    "areaPing": ("areaPing", "area_ping", "area"),
    "floor": ("floor",),
    "listingType": ("listingType",),
    "listingStatus": ("listingStatus",),
}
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
    LISTING_STATUS = "LISTING_STATUS"


class ListingPhotoAccessDenied(PermissionError):
    """The caller may not read this tenant's listing photos or history."""


class ListingPhotoListingUnknown(LookupError):
    """The tenant has no such canonical listing; nothing is created for it."""


@dataclass(frozen=True)
class PhotoVersionRef:
    """Identifiers of the existing record behind one history entry.

    Retained operator records have no revision or correction row; the audit
    event that published or corrected them (``audit_event_id``) identifies them.
    """

    kind: PhotoVersionKind
    source_snapshot_id: str | None = None
    parser_run_id: str | None = None
    listing_revision_id: str | None = None
    revision_no: int | None = None
    correction_id: str | None = None
    audit_event_id: str | None = None

    @property
    def key(self) -> tuple[str, ...]:
        if self.kind is PhotoVersionKind.PUBLISHED_REVISION:
            identity: tuple[str | None, ...] = (self.listing_revision_id,)
        elif self.kind is PhotoVersionKind.MANUAL_CORRECTION:
            identity = (self.correction_id,)
        else:
            identity = (self.source_snapshot_id, self.parser_run_id)
        return (self.kind.value, *(str(value) for value in (*identity, self.audit_event_id)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "sourceSnapshotId": self.source_snapshot_id,
            "parserRunId": self.parser_run_id,
            "listingRevisionId": self.listing_revision_id,
            "revisionNo": self.revision_no,
            "correctionId": self.correction_id,
            "auditEventId": self.audit_event_id,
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


def _shown(value: Any) -> str | float | None:
    # Retained corrections accept any JSON; only a scalar is a listing value.
    return value if value is None or isinstance(value, (str, int, float)) else str(value)


@dataclass(frozen=True)
class ListingFieldChange:
    field: str
    before: Any
    after: Any
    correction_ref: str | None = None
    masked: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "before": _shown(self.before),
            "after": _shown(self.after),
            "correctionRef": self.correction_ref,
            "masked": self.masked,
        }


@dataclass(frozen=True)
class ListingVersion:
    """One published change of the listing's own values or status."""

    version: PhotoVersionRef
    recorded_at: datetime
    change_kind: str
    changes: tuple[ListingFieldChange, ...] = ()
    unavailable_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version.to_dict(),
            "recordedAt": self.recorded_at.isoformat(),
            "changeKind": self.change_kind,
            "changes": [change.to_dict() for change in self.changes],
            "unavailableReason": self.unavailable_reason,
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
    """Read a persisted photo value; an unreadable part never becomes usable."""
    if value is None or value == []:
        return (), "PHOTO_VALUE_EMPTY"
    if not isinstance(value, list):
        return (), "PHOTO_VALUE_INVALID"
    photos = []
    for item in value:
        if not isinstance(item, Mapping):
            continue
        uri = str(item.get("object_uri") or "").strip()
        digest = str(item.get("content_sha256") or "").strip().lower()
        if not uri or not _SHA256.match(digest):
            continue
        reason = _optional_text(item.get("reason"))
        try:
            disposition = PhotoDisposition(item.get("disposition") or PhotoDisposition.USABLE)
        except ValueError:
            disposition, reason = PhotoDisposition.REJECTED, "PHOTO_DISPOSITION_UNKNOWN"
        photos.append(ListingPhoto(uri, digest, disposition, reason))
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
            audit_event_id=_optional_text(intake.get("audit_event_id")),
        ),
        recorded_at=_instant(recorded_at),
        photos=photos,
        absent_reason=absent,
    )


def entry_from_revision(revision: Mapping[str, Any]) -> ListingPhotoEntry:
    """Read the photo value of a published listing version.

    The version is an ``expansion.listing_revisions`` row, or a retained
    operator decision identified by its ``audit_event_id``.
    """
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
            **({"audit_event_id": _text(revision["audit_event_id"], "audit_event_id")}
               if "audit_event_id" in revision else {
                "listing_revision_id": _text(revision.get("listing_revision_id"), "listing_revision_id"),
                "revision_no": int(revision["revision_no"]),
            }),
        ),
        recorded_at=_instant(revision.get("created_at")),
        photos=photos,
        absent_reason=absent,
    )


def entry_from_correction(correction: Mapping[str, Any]) -> ListingPhotoEntry:
    """Read an applied manual correction of the photo field.

    It is an ``intake.human_corrections`` row, or a retained operator
    correction identified by its ``audit_event_id``.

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
            **({"audit_event_id": _text(correction["audit_event_id"], "audit_event_id")}
               if "audit_event_id" in correction else {
                "correction_id": _text(correction.get("correction_id"), "correction_id"),
            }),
        ),
        recorded_at=_instant(correction.get("reviewed_at") or correction.get("created_at")),
        photos=photos,
        absent_reason=absent,
    )


# ---------------------------------------------------------------------------
# Listing records already persisted by the two existing owners.
# ---------------------------------------------------------------------------


class ListingRecords(Protocol):
    def has_listing(self, tenant_id: str, listing_id: str) -> bool:
        """Whether the canonical listing already exists in this tenant."""

    def entries(self, tenant_id: str, listing_id: str) -> Sequence[ListingPhotoEntry]:
        """Photo entries of one tenant's listing."""

    def versions(self, tenant_id: str, listing_id: str) -> Sequence[ListingVersion]:
        """Published value and status changes of one tenant's listing."""


def _native_history(
    native: Mapping[str, Any],
) -> tuple[list[ListingPhotoEntry], list[ListingVersion]]:
    entries, versions, known = [], [], {}
    for revision in sorted(native["revisions"], key=lambda row: int(row["revision_no"])):
        # The revision writer stamps the corrections it applies with its own time.
        applied = [row for row in native["corrections"]
                   if _instant(row["reviewed_at"]) == _instant(revision["created_at"])
                   and str(row["parser_run_id"]) == str(revision["parser_run_id"])]
        corrected = {row["field_path"]: str(row["correction_id"]) for row in applied}
        restricted = {row["field_path"] for row in applied if row["field_classification"] == "RESTRICTED"}
        entry = entry_from_revision(revision)
        if PHOTO_FIELD_PATH in restricted:
            entries.append(replace(entry, photos=(), absent_reason="PHOTO_FIELD_MASKED"))
        else:
            entries.append(entry)
            entries.extend(entry_from_correction(row) for row in applied if row["field_path"] == PHOTO_FIELD_PATH)
        changes = []
        for field, spellings in HISTORY_FIELDS.items():
            after = next((revision["effective_values"][name] for name in spellings
                          if revision["effective_values"].get(name) is not None), None)
            before, known[field] = known.get(field), after
            if before == after:
                continue
            ref = next((corrected[name] for name in spellings if name in corrected), None)
            if restricted.intersection(spellings):
                changes.append(ListingFieldChange(field, None, None, ref, masked=True))
                known[field] = None
            else:
                changes.append(ListingFieldChange(field, before, after, ref))
        versions.append(ListingVersion(entry.version, entry.recorded_at, str(revision["revision_kind"]), tuple(changes)))
    return entries, versions


def _quarantined_by_retry(intake: Mapping[str, Any], position: int) -> bool:
    """Whether source policy quarantined the intake when it was retried.

    A direct retry records that stage itself. A replayed job is quarantined by
    the worker afterwards, which leaves only the intake's own stage.
    """
    events = intake["auditEvents"]
    return events[position].get("action") == "intake.retry" and "QUARANTINED" in (
        (events[position].get("metadata") or {}).get("stage"),
        intake.get("stage") if position == len(events) - 1 else None,
    )


def _decided_values(intake: Mapping[str, Any], position: int) -> tuple[dict[str, Any], dict[str, str]] | None:
    """Effective intake values when the decision at ``position`` was taken.

    Corrections recorded later are undone from the audit trail. A later retry
    replaced the parsed values, so nothing about the older version is provable;
    a retry that ended in quarantine retrieved nothing and kept them.
    """
    events = intake["auditEvents"]
    retries = [index for index, event in enumerate(events)
               if event.get("action") == "intake.retry" and not _quarantined_by_retry(intake, index)]
    if any(index > position for index in retries):
        return None
    corrections: dict[str, list[tuple[int, str, Any]]] = {}
    for index, event in enumerate(events):
        if event.get("action") == "intake.correct":
            for change in (event.get("metadata") or {}).get("beforeAfter") or ():
                corrections.setdefault(change["field"], []).append((index, str(event["id"]), change["after"]))
    values, refs = {}, {}
    for field, cell in (intake.get("parsedFields") or {}).items():
        recorded = corrections.get(field, [])
        made = [row for row in recorded if row[0] < position]
        if len(made) == len(recorded):
            corrected = cell.get("correctedValue")
        elif not made:
            corrected = None
        elif any(made[-1][0] < index for index in retries):
            return None
        else:
            corrected = made[-1][2]
        if corrected in (None, ""):
            if cell.get("normalizedValue") is not None:
                values[field] = cell["normalizedValue"]
            continue
        values[field] = corrected
        if made:
            refs[field] = made[-1][1]
    return values, refs


def _operator_history(
    tenant_id: str, listing_id: str, intakes: Sequence[Mapping[str, Any]],
) -> tuple[list[ListingPhotoEntry], list[ListingVersion]]:
    decisions = []
    for intake in intakes:
        if intake.get("tenantId") != tenant_id:
            continue
        for position, event in enumerate(intake.get("auditEvents") or ()):
            kind = str(event.get("action") or "").removeprefix("intake.decide.")
            if _quarantined_by_retry(intake, position):
                kind = "quarantine"
            # A withdrawal names the intake's latest match, which need not be the
            # listing it published to; whether it applies is decided below.
            if kind in {"quarantine", "reject"} or (
                    kind in {"create", "revise", "duplicate"}
                    and (event.get("metadata") or {}).get("targetListingId") == listing_id):
                decisions.append((_instant(event.get("occurredAt")), kind != "create", intake, position, event, kind))
    # Decision times are recorded per second; a listing's creation still comes first.
    decisions.sort(key=lambda row: row[:2])

    entries, versions, known, published = [], [], {}, set()
    source = None  # the intake whose photo field is the listing's current one
    for at, _, intake, position, event, kind in decisions:
        if kind in {"quarantine", "reject"}:
            if source is not intake:
                continue
            source, last = None, entries[-1]
            withdrawn = replace(last.version, kind=PhotoVersionKind.SOURCE_SNAPSHOT,
                                audit_event_id=_text(event.get("id"), "audit_event_id"))
            entries.append(replace(last, version=withdrawn, recorded_at=at, photos=tuple(
                replace(photo, disposition=PhotoDisposition.INVALIDATED, reason="PHOTO_SOURCE_WITHDRAWN")
                if photo.disposition is PhotoDisposition.USABLE else photo for photo in last.photos)))
            versions.append(ListingVersion(withdrawn, at, "SOURCE_WITHDRAWN"))
            continue
        recorded_before = len(entries)
        decided = _decided_values(intake, position)
        values, refs = decided or ({}, {})
        # The snapshot a later retry captured is not the one this decision used.
        snapshot = intake.get("snapshotId") if decided else None
        record = {"tenant_id": tenant_id, "listing_id": listing_id, "source_snapshot_id": snapshot,
                  "audit_event_id": event.get("id")}
        revision = {**record, "created_at": at, "effective_values": {
            key: value for key, value in values.items() if key == PHOTO_FIELD_PATH}}
        entry = entry_from_revision(revision)
        corrected = refs.get(PHOTO_FIELD_PATH)
        if kind != "duplicate":
            entries.append(entry if decided else replace(entry, absent_reason="PHOTO_VERSION_UNAVAILABLE"))
        elif PHOTO_FIELD_PATH in values and corrected is None and snapshot:
            # A confirmed duplicate publishes no listing values; its own source
            # snapshot is still a newer observation of the same listing.
            entries.append(entry_from_intake({
                **record, "resolved_listing_id": listing_id,
                "fields": [{"field_path": PHOTO_FIELD_PATH, "classification": "CONFIDENTIAL", "masked": False,
                            "normalized": values[PHOTO_FIELD_PATH]}],
            }, recorded_at=at))
        if corrected is not None and corrected not in published:
            published.add(corrected)
            entries.append(entry_from_correction({
                **record, "audit_event_id": corrected, "field_path": PHOTO_FIELD_PATH, "status": "APPLIED",
                "field_classification": "CONFIDENTIAL", "corrected_value": values[PHOTO_FIELD_PATH],
                "after_effective_value": values[PHOTO_FIELD_PATH], "reviewed_at": at,
            }))
        if len(entries) > recorded_before:
            source = intake

        changes = []
        applied = (event.get("metadata") or {}).get("beforeAfter") or {}
        # A revision publishes rent, area and floor only, and its audit event
        # keeps both sides. Type and status are what the source then stated.
        targets = {"rent": "target_rent", "areaPing": "target_area", "floor": "target_floor"}
        for field in HISTORY_FIELDS if kind != "duplicate" else ():
            if kind == "revise" and field == "address":
                continue
            recorded = applied.get(targets.get(field, ""))
            if kind == "revise" and recorded:
                before, after = recorded.get("before"), recorded.get("after")
            else:
                before, after = known.get(field), values.get(field, known.get(field))
            known[field] = after
            if before != after:
                changes.append(ListingFieldChange(field, before, after, refs.get(field)))
        versions.append(ListingVersion(
            entry.version, at, {"create": "CREATED", "revise": "CONTENT_CHANGED"}.get(kind, "DUPLICATE_CONFIRMED"),
            tuple(changes), None if decided else "VERSION_VALUES_UNAVAILABLE",
        ))
    return entries, versions


def _status_history(listing_id: str, events: Sequence[Mapping[str, Any]]) -> list[ListingVersion]:
    versions = []
    for event in events:
        metadata = event.get("metadata") or {}
        before, after = metadata.get("before") or {}, metadata.get("after") or {}
        if event.get("action") == "listing.archive" and event.get("targetId") == listing_id:
            kind, name = "ARCHIVED", "status"
        elif event.get("action") == "listing.merge" and metadata.get("sourceListingId") == listing_id:
            kind, name = "MERGED", "sourceStatus"
        else:
            continue
        versions.append(ListingVersion(
            PhotoVersionRef(PhotoVersionKind.LISTING_STATUS, audit_event_id=_text(event.get("id"), "audit_event_id")),
            _instant(event.get("occurredAt")), kind,
            (ListingFieldChange("status", before.get(name), after.get(name)),),
        ))
    return versions


class PersistedListingRecords:
    """One listing's history, read from its existing owner on first use.

    ``native`` returns the listing's SQL revisions and corrections, or ``None``
    when normalized SQL does not own the listing. A native listing never takes
    history from retained operator documents.
    """

    def __init__(self, tenant_id: str, listing_id: str, *, native: Callable[[], Mapping[str, Any] | None],
                 intakes: Sequence[Mapping[str, Any]], audit_events: Sequence[Mapping[str, Any]]) -> None:
        self._identity = (tenant_id, listing_id)
        self._native, self._intakes, self._audit_events = native, intakes, audit_events
        self._history: tuple[list[ListingPhotoEntry], list[ListingVersion]] | None = None

    def has_listing(self, tenant_id: str, listing_id: str) -> bool:
        return (tenant_id, listing_id) == self._identity

    def entries(self, tenant_id: str, listing_id: str) -> Sequence[ListingPhotoEntry]:
        return self._read()[0] if self.has_listing(tenant_id, listing_id) else ()

    def versions(self, tenant_id: str, listing_id: str) -> Sequence[ListingVersion]:
        return self._read()[1] if self.has_listing(tenant_id, listing_id) else ()

    def _read(self) -> tuple[list[ListingPhotoEntry], list[ListingVersion]]:
        if self._history is None:
            native = self._native()
            entries, versions = (_native_history(native) if native is not None
                                 else _operator_history(*self._identity, self._intakes))
            versions.extend(_status_history(self._identity[1], self._audit_events))
            versions.sort(key=lambda row: row.recorded_at)
            self._history = entries, versions
        return self._history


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
    def __init__(self, records: ListingRecords) -> None:
        self._records = records

    def versions(self, principal: Principal, tenant_id: str, listing_id: str) -> tuple[ListingVersion, ...]:
        """Published value and status changes, oldest first."""
        self._authorize(principal, tenant_id, listing_id)
        return tuple(self._records.versions(tenant_id, listing_id))

    def history(self, principal: Principal, tenant_id: str, listing_id: str) -> tuple[ListingPhotoState, ...]:
        """Every version with the status it had, oldest first."""
        self._authorize(principal, tenant_id, listing_id)
        entries: dict[tuple[str, ...], ListingPhotoEntry] = {}
        for entry in self._records.entries(tenant_id, listing_id):
            if (entry.tenant_id, entry.listing_id) != (tenant_id, listing_id):
                raise ListingPhotoListingUnknown("LISTING_PHOTO_CANONICAL_LISTING_REQUIRED")
            if entries.setdefault(entry.version.key, entry) != entry:
                raise ValueError("LISTING_PHOTO_VERSION_CONFLICT")
        denied: dict[str, ListingPhoto] = {}
        states = []
        for entry in sorted(entries.values(), key=lambda item: item.recorded_at):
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
        if not self._records.has_listing(tenant_id, listing_id):
            raise ListingPhotoListingUnknown("LISTING_PHOTO_CANONICAL_LISTING_REQUIRED")
