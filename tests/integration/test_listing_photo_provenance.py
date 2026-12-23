"""Listing photo source status and update history (ODP-LISTING-RADAR-PHOTOS-HISTORY-261221).

The read model derives photo entries and value changes from records that
already exist: published listing revisions, applied human corrections, and the
decision/correction audit events of retained operator intakes. The HTTP and
persistence path is covered in ``test_listing_platform_observations.py``.
"""

from __future__ import annotations

from typing import Any

import pytest

from modules.listing.application.listing_photos import (
    PHOTO_STATUS_LABEL,
    ListingPhotoAccessDenied,
    ListingPhotoEntry,
    ListingPhotoListingUnknown,
    ListingPhotoReadModel,
    PersistedListingRecords,
    PhotoStatus,
    PhotoVersionKind,
    entry_from_correction,
    entry_from_intake,
    entry_from_revision,
)
from shared.auth import Principal, Role, Scope

TENANT_A = "0b8f5a52-6f0e-4d0c-9a1e-0000000000aa"
TENANT_B = "0b8f5a52-6f0e-4d0c-9a1e-0000000000bb"
LISTING = "7d1c2e3f-1111-4c2d-8e9f-000000000001"
OTHER_LISTING = "7d1c2e3f-1111-4c2d-8e9f-000000000002"
SNAPSHOT_1 = "5a000000-0000-4000-8000-000000000001"
SNAPSHOT_2 = "5a000000-0000-4000-8000-000000000002"
RUN_1 = "9b000000-0000-4000-8000-000000000001"
RUN_2 = "9b000000-0000-4000-8000-000000000002"
REVISION_1 = "4c000000-0000-4000-8000-000000000001"
REVISION_2 = "4c000000-0000-4000-8000-000000000002"
CORRECTION_1 = "3d000000-0000-4000-8000-000000000001"
SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64


def _photo(digest: str, disposition: str | None = None, reason: str | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {"object_uri": f"s3://intake-snapshots/{digest[:8]}.jpg", "content_sha256": digest}
    if disposition:
        item["disposition"] = disposition
    if reason:
        item["reason"] = reason
    return item


def _intake(photos: list[dict[str, Any]] | None, *, tenant: str = TENANT_A, listing: str | None = LISTING,
            snapshot: str = SNAPSHOT_1, run: str = RUN_1, **field: Any) -> dict[str, Any]:
    fields = [{"field_path": "address", "classification": "INTERNAL", "masked": False, "normalized": "台北市"}]
    if photos is not None:
        fields.append({"field_path": "photos", "classification": "INTERNAL", "masked": False,
                       "parsed": photos, "normalized": photos, **field})
    return {"tenant_id": tenant, "intake_id": "1e000000-0000-4000-8000-000000000001",
            "resolved_listing_id": listing, "source_snapshot_id": snapshot, "parser_run_id": run,
            "fields": fields}


def _revision(photos: Any, *, revision: str = REVISION_1, no: int = 1, at: str = "2026-12-02T00:00:00Z",
              tenant: str = TENANT_A, include: bool = True) -> dict[str, Any]:
    values: dict[str, Any] = {"address": "台北市"}
    if include:
        values["photos"] = photos
    return {"tenant_id": tenant, "listing_id": LISTING, "listing_revision_id": revision, "revision_no": no,
            "revision_kind": "CREATED" if no == 1 else "CONTENT_CHANGED", "source_snapshot_id": SNAPSHOT_1,
            "parser_run_id": RUN_1, "effective_values": values, "created_at": at}


def _correction(photos: Any, *, at: str = "2026-12-03T00:00:00Z", status: str = "APPLIED",
                classification: str = "INTERNAL") -> dict[str, Any]:
    return {"correction_id": CORRECTION_1, "tenant_id": TENANT_A, "listing_id": LISTING,
            "intake_id": "1e000000-0000-4000-8000-000000000001", "field_path": "photos",
            "field_classification": classification, "corrected_value": photos,
            "after_effective_value": photos, "status": status, "source_snapshot_id": SNAPSHOT_1,
            "parser_run_id": RUN_1, "created_at": at, "reviewed_at": at}


def _principal(tenant: str = TENANT_A, *, authenticated: bool = True) -> Principal:
    return Principal(subject_id="expansion-user-1", roles=frozenset({Role.EXPANSION_USER}),
                     scope=Scope(tenant_id=tenant), authenticated=authenticated)


class _Records:
    """Already persisted entries, in the order an owner happens to return them."""

    def __init__(self, *listings: tuple[str, str]) -> None:
        self.listings, self.rows = listings, []

    def has_listing(self, tenant_id: str, listing_id: str) -> bool:
        return (tenant_id, listing_id) in self.listings

    def add(self, *entries: ListingPhotoEntry) -> None:
        self.rows.extend(entries)

    def entries(self, tenant_id: str, listing_id: str) -> list[ListingPhotoEntry]:
        return [row for row in self.rows if (row.tenant_id, row.listing_id) == (tenant_id, listing_id)]

    def versions(self, tenant_id: str, listing_id: str) -> list[Any]:
        return []


def _model(*listings: tuple[str, str]) -> tuple[ListingPhotoReadModel, _Records]:
    records = _Records(*(listings or [(TENANT_A, LISTING)]))
    return ListingPhotoReadModel(records), records


# ---------------------------------------------------------------------------
# Four states, each with the identifiers of the record that decided it.
# ---------------------------------------------------------------------------


def test_source_snapshot_photo_is_has_photo_with_snapshot_identity() -> None:
    model, records = _model()
    records.add(entry_from_intake(_intake([_photo(SHA_A)]), recorded_at="2026-12-01T00:00:00Z"))

    state = model.current(_principal(), TENANT_A, LISTING)

    assert state.status is PhotoStatus.HAS_PHOTO
    assert state.label == "有圖"
    assert state.reason is None
    assert state.version.kind is PhotoVersionKind.SOURCE_SNAPSHOT
    assert (state.version.source_snapshot_id, state.version.parser_run_id) == (SNAPSHOT_1, RUN_1)
    assert [photo.content_sha256 for photo in state.photos] == [SHA_A]
    assert state.to_dict()["version"]["sourceSnapshotId"] == SNAPSHOT_1


def test_status_labels_are_exactly_the_four_states() -> None:
    assert set(PhotoStatus) == {PhotoStatus.HAS_PHOTO, PhotoStatus.NO_PHOTO,
                                PhotoStatus.REJECTED, PhotoStatus.INVALIDATED}
    assert PHOTO_STATUS_LABEL == {PhotoStatus.HAS_PHOTO: "有圖", PhotoStatus.NO_PHOTO: "無圖",
                                  PhotoStatus.REJECTED: "拒用", PhotoStatus.INVALIDATED: "失效"}


def test_missing_source_is_no_photo_with_reason() -> None:
    model, _ = _model()

    state = model.current(_principal(), TENANT_A, LISTING)

    assert (state.status, state.reason, state.version) == (PhotoStatus.NO_PHOTO, "PHOTO_SOURCE_MISSING", None)


@pytest.mark.parametrize(("photos", "reason"), [
    (None, "PHOTO_FIELD_ABSENT"),
    ([], "PHOTO_VALUE_EMPTY"),
    ([{"object_uri": "s3://x.jpg", "content_sha256": "not-a-digest"}], "PHOTO_REFERENCE_INCOMPLETE"),
])
def test_snapshot_without_usable_photo_reference_is_no_photo(photos: Any, reason: str) -> None:
    model, records = _model()
    records.add(entry_from_intake(_intake(photos), recorded_at="2026-12-01T00:00:00Z"))

    state = model.current(_principal(), TENANT_A, LISTING)

    assert (state.status, state.reason, state.label) == (PhotoStatus.NO_PHOTO, reason, "無圖")
    assert state.version.source_snapshot_id == SNAPSHOT_1
    assert state.photos == ()


def test_rejected_and_invalidated_photos_keep_their_state_and_reason() -> None:
    model, records = _model()
    records.add(entry_from_revision(_revision([_photo(SHA_A, "REJECTED", "PHOTO_SHOWS_OTHER_PROPERTY")])))
    rejected = model.current(_principal(), TENANT_A, LISTING)
    records.add(entry_from_revision(_revision([_photo(SHA_B, "INVALIDATED", "SOURCE_IMAGE_EXPIRED")],
                                               revision=REVISION_2, no=2, at="2026-12-04T00:00:00Z")))
    invalidated = model.current(_principal(), TENANT_A, LISTING)

    assert (rejected.status, rejected.label, rejected.reason) == (
        PhotoStatus.REJECTED, "拒用", "PHOTO_SHOWS_OTHER_PROPERTY")
    assert rejected.version.listing_revision_id == REVISION_1
    assert (invalidated.status, invalidated.label, invalidated.reason) == (
        PhotoStatus.INVALIDATED, "失效", "SOURCE_IMAGE_EXPIRED")
    assert (invalidated.version.listing_revision_id, invalidated.version.revision_no) == (REVISION_2, 2)
    assert rejected.photos == invalidated.photos == ()


# ---------------------------------------------------------------------------
# Manual correction overrides the published version.
# ---------------------------------------------------------------------------


def test_manual_correction_overrides_published_revision() -> None:
    model, records = _model()
    records.add(entry_from_revision(_revision([_photo(SHA_A)])))
    records.add(entry_from_correction(_correction([_photo(SHA_B)])))

    state = model.current(_principal(), TENANT_A, LISTING)
    history = model.history(_principal(), TENANT_A, LISTING)

    assert state.status is PhotoStatus.HAS_PHOTO
    assert state.version.kind is PhotoVersionKind.MANUAL_CORRECTION
    assert state.version.correction_id == CORRECTION_1
    assert [photo.content_sha256 for photo in state.photos] == [SHA_B]
    assert [item.version.kind for item in history] == [
        PhotoVersionKind.PUBLISHED_REVISION, PhotoVersionKind.MANUAL_CORRECTION]
    assert [photo.content_sha256 for photo in history[0].photos] == [SHA_A]


def test_only_applied_unrestricted_corrections_are_read() -> None:
    with pytest.raises(ValueError, match="LISTING_PHOTO_CORRECTION_NOT_APPLIED"):
        entry_from_correction(_correction([_photo(SHA_B)], status="PROPOSED"))
    with pytest.raises(PermissionError, match="FIELD_MASKED"):
        entry_from_correction(_correction([_photo(SHA_B)], classification="RESTRICTED"))


def test_intake_field_with_correction_must_come_from_the_correction_record() -> None:
    corrected = _intake([_photo(SHA_A)], corrected=[_photo(SHA_B)], effective=[_photo(SHA_B)])

    with pytest.raises(ValueError, match="LISTING_PHOTO_CORRECTED_FIELD_REQUIRES_CORRECTION_RECORD"):
        entry_from_intake(corrected, recorded_at="2026-12-01T00:00:00Z")


def test_masked_intake_photo_field_is_refused() -> None:
    with pytest.raises(PermissionError, match="FIELD_MASKED"):
        entry_from_intake(_intake([_photo(SHA_A)], masked=True), recorded_at="2026-12-01T00:00:00Z")


# ---------------------------------------------------------------------------
# Source update history: time order, existing listing identity, no new case.
# ---------------------------------------------------------------------------


def test_source_updates_append_history_in_time_order_under_existing_listing() -> None:
    model, records = _model()
    second = entry_from_intake(_intake([_photo(SHA_B)], snapshot=SNAPSHOT_2, run=RUN_2),
                               recorded_at="2026-12-05T00:00:00Z")
    first = entry_from_intake(_intake([_photo(SHA_A)]), recorded_at="2026-12-01T00:00:00Z")
    published = entry_from_revision(_revision([_photo(SHA_A)], at="2026-12-02T00:00:00Z"))

    # Persisted out of time order; read back oldest first.
    records.add(second, first, published)
    history = model.history(_principal(), TENANT_A, LISTING)

    assert [item.version.key for item in history] == [first.version.key, published.version.key,
                                                      second.version.key]
    assert [item.recorded_at.isoformat() for item in history] == [
        "2026-12-01T00:00:00+00:00", "2026-12-02T00:00:00+00:00", "2026-12-05T00:00:00+00:00"]
    assert {(item.tenant_id, item.listing_id) for item in history} == {(TENANT_A, LISTING)}
    current = model.current(_principal(), TENANT_A, LISTING)
    assert (current.version.source_snapshot_id, current.photos[0].content_sha256) == (SNAPSHOT_2, SHA_B)


def test_repeated_record_is_one_version_and_conflicting_record_is_refused() -> None:
    model, records = _model()
    records.add(entry_from_intake(_intake([_photo(SHA_A)]), recorded_at="2026-12-01T00:00:00Z"),
                entry_from_intake(_intake([_photo(SHA_A)]), recorded_at="2026-12-01T00:00:00Z"))
    assert len(model.history(_principal(), TENANT_A, LISTING)) == 1

    records.add(entry_from_intake(_intake([_photo(SHA_C)]), recorded_at="2026-12-01T00:00:00Z"))
    with pytest.raises(ValueError, match="LISTING_PHOTO_VERSION_CONFLICT"):
        model.history(_principal(), TENANT_A, LISTING)


def test_unknown_listing_is_refused() -> None:
    model, _ = _model()

    for read in (model.current, model.history, model.versions):
        with pytest.raises(ListingPhotoListingUnknown):
            read(_principal(), TENANT_A, OTHER_LISTING)


def test_unresolved_intake_cannot_open_a_listing() -> None:
    with pytest.raises(ValueError, match="LISTING_PHOTO_RESOLVED_LISTING_ID_REQUIRED"):
        entry_from_intake(_intake([_photo(SHA_A)], listing=None), recorded_at="2026-12-01T00:00:00Z")


# ---------------------------------------------------------------------------
# Tenant isolation: same listing id in two tenants.
# ---------------------------------------------------------------------------


def test_same_listing_id_in_two_tenants_is_isolated() -> None:
    model, records = _model((TENANT_A, LISTING), (TENANT_B, LISTING))
    records.add(entry_from_intake(_intake([_photo(SHA_A)]), recorded_at="2026-12-01T00:00:00Z"))
    records.add(entry_from_intake(_intake([_photo(SHA_B)], tenant=TENANT_B, snapshot=SNAPSHOT_2, run=RUN_2),
                                   recorded_at="2026-12-01T00:00:00Z"))

    own_a = model.current(_principal(TENANT_A), TENANT_A, LISTING)
    own_b = model.current(_principal(TENANT_B), TENANT_B, LISTING)
    assert [photo.content_sha256 for photo in own_a.photos] == [SHA_A]
    assert [photo.content_sha256 for photo in own_b.photos] == [SHA_B]
    assert [item.version.source_snapshot_id for item in model.history(_principal(TENANT_A), TENANT_A, LISTING)] == [
        SNAPSHOT_1]

    for read in (model.current, model.history, model.versions):
        with pytest.raises(ListingPhotoAccessDenied, match="[Cc]ross-tenant"):
            read(_principal(TENANT_A), TENANT_B, LISTING)
        with pytest.raises(ListingPhotoAccessDenied, match="[Cc]ross-tenant"):
            read(_principal(TENANT_B), TENANT_A, LISTING)
        with pytest.raises(ListingPhotoAccessDenied, match="not authenticated"):
            read(_principal(TENANT_A, authenticated=False), TENANT_A, LISTING)


def test_cross_tenant_read_is_denied_before_listing_existence_is_revealed() -> None:
    model, _ = _model((TENANT_A, LISTING))

    with pytest.raises(ListingPhotoAccessDenied):
        model.current(_principal(TENANT_B), TENANT_A, LISTING)
    with pytest.raises(ListingPhotoAccessDenied):
        model.current(_principal(TENANT_B), TENANT_A, OTHER_LISTING)


@pytest.mark.parametrize("foreign", [
    entry_from_revision(_revision([_photo(SHA_A)], tenant=TENANT_B)),
    entry_from_intake(_intake([_photo(SHA_A)], listing=OTHER_LISTING), recorded_at="2026-12-01T00:00:00Z"),
])
def test_record_of_another_tenant_or_listing_is_refused(foreign: ListingPhotoEntry) -> None:
    model, records = _model()
    records.entries = lambda *_: [foreign]

    with pytest.raises(ListingPhotoListingUnknown):
        model.current(_principal(), TENANT_A, LISTING)


# ---------------------------------------------------------------------------
# Rejected or invalidated content is never laundered into a usable photo.
# ---------------------------------------------------------------------------


def test_rejected_content_stays_rejected_when_a_later_revision_reuses_it() -> None:
    model, records = _model()
    records.add(entry_from_revision(_revision([_photo(SHA_A, "REJECTED", "WATERMARKED")])))
    records.add(entry_from_revision(_revision([_photo(SHA_A)], revision=REVISION_2, no=2,
                                               at="2026-12-04T00:00:00Z")))

    state = model.current(_principal(), TENANT_A, LISTING)

    assert (state.status, state.reason, state.photos) == (PhotoStatus.REJECTED, "WATERMARKED", ())
    assert state.version.listing_revision_id == REVISION_2


def test_invalidated_content_stays_invalidated_when_a_correction_reasserts_it() -> None:
    model, records = _model()
    records.add(entry_from_intake(_intake([_photo(SHA_A, "INVALIDATED", "SOURCE_SNAPSHOT_PURGED")]),
                                   recorded_at="2026-12-01T00:00:00Z"))
    records.add(entry_from_correction(_correction([_photo(SHA_A)])))

    state = model.current(_principal(), TENANT_A, LISTING)

    assert (state.status, state.reason) == (PhotoStatus.INVALIDATED, "SOURCE_SNAPSHOT_PURGED")
    assert state.version.correction_id == CORRECTION_1
    assert state.photos == ()


def test_new_content_after_rejection_is_usable_without_rewriting_history() -> None:
    model, records = _model()
    records.add(entry_from_revision(_revision([_photo(SHA_A, "REJECTED")])))
    records.add(entry_from_correction(_correction([_photo(SHA_A), _photo(SHA_B)])))

    history = model.history(_principal(), TENANT_A, LISTING)

    assert [item.status for item in history] == [PhotoStatus.REJECTED, PhotoStatus.HAS_PHOTO]
    assert history[0].reason == "PHOTO_REJECTED"
    assert [photo.content_sha256 for photo in history[1].photos] == [SHA_B]


def test_older_photos_are_not_inherited_by_a_revision_without_photos() -> None:
    model, records = _model()
    records.add(entry_from_revision(_revision([_photo(SHA_A)])))
    records.add(entry_from_revision(_revision(None, revision=REVISION_2, no=2, at="2026-12-04T00:00:00Z",
                                               include=False)))

    state = model.current(_principal(), TENANT_A, LISTING)

    assert (state.status, state.reason, state.version.revision_no) == (
        PhotoStatus.NO_PHOTO, "PHOTO_FIELD_ABSENT", 2)


# ---------------------------------------------------------------------------
# Unreadable persisted photo values are never usable.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("value", "status", "reason"), [
    ("https://example.invalid/1.jpg", PhotoStatus.NO_PHOTO, "PHOTO_VALUE_INVALID"),
    (["https://example.invalid/1.jpg"], PhotoStatus.NO_PHOTO, "PHOTO_REFERENCE_INCOMPLETE"),
    ([_photo(SHA_A, "PENDING_CHECK")], PhotoStatus.REJECTED, "PHOTO_DISPOSITION_UNKNOWN"),
])
def test_unreadable_photo_value_is_reported_not_shown(value: Any, status: PhotoStatus, reason: str) -> None:
    model, records = _model()
    records.add(entry_from_revision(_revision(value)))

    state = model.current(_principal(), TENANT_A, LISTING)

    assert (state.status, state.reason, state.photos) == (status, reason, ())


# ---------------------------------------------------------------------------
# Histories derived from the two persisted owners.
# ---------------------------------------------------------------------------


def _persisted(*, native: dict[str, Any] | None = None, intakes: Any = (), audit_events: Any = ()) -> ListingPhotoReadModel:
    return ListingPhotoReadModel(PersistedListingRecords(
        TENANT_A, LISTING, native=lambda: native, intakes=intakes, audit_events=audit_events))


def _changes(model: ListingPhotoReadModel) -> list[tuple[str, list[tuple[Any, ...]]]]:
    return [(row.change_kind, [(item.field, item.before, item.after) for item in row.changes])
            for row in model.versions(_principal(), TENANT_A, LISTING)]


def test_native_revisions_give_photo_and_value_history_with_the_applied_correction() -> None:
    first = _revision([_photo(SHA_A)])
    first["effective_values"] |= {"rent": 58000, "areaPing": 23.5, "listingStatus": "active"}
    second = _revision([_photo(SHA_B)], revision=REVISION_2, no=2, at="2026-12-04T00:00:00Z")
    second["effective_values"] |= {"rent": 61000, "areaPing": 23.5, "listingStatus": "removed"}
    correction = _correction([_photo(SHA_B)], at="2026-12-04T00:00:00Z")
    model = _persisted(native={"revisions": [second, first], "corrections": [correction]})

    current = model.current(_principal(), TENANT_A, LISTING)

    assert (current.version.kind, current.version.correction_id) == (PhotoVersionKind.MANUAL_CORRECTION, CORRECTION_1)
    assert [item.version.kind for item in model.history(_principal(), TENANT_A, LISTING)] == [
        PhotoVersionKind.PUBLISHED_REVISION, PhotoVersionKind.PUBLISHED_REVISION, PhotoVersionKind.MANUAL_CORRECTION]
    assert _changes(model) == [
        ("CREATED", [("address", None, "台北市"), ("rent", None, 58000), ("areaPing", None, 23.5),
                     ("listingStatus", None, "active")]),
        ("CONTENT_CHANGED", [("rent", 58000, 61000), ("listingStatus", "active", "removed")]),
    ]


def test_native_restricted_correction_hides_the_value_its_revision_published() -> None:
    revision = _revision([_photo(SHA_B)])
    revision["effective_values"]["rent"] = 61000
    at = revision["created_at"]
    rent = {**_correction(61000, at=at, classification="RESTRICTED"), "field_path": "rent"}
    photos = _correction([_photo(SHA_B)], at=at, classification="RESTRICTED")
    model = _persisted(native={"revisions": [revision], "corrections": [rent, photos]})

    current = model.current(_principal(), TENANT_A, LISTING)
    change = next(item for item in model.versions(_principal(), TENANT_A, LISTING)[0].changes if item.masked)

    assert (current.status, current.reason, current.photos) == (PhotoStatus.NO_PHOTO, "PHOTO_FIELD_MASKED", ())
    assert (change.field, change.before, change.after) == ("rent", None, None)


def _operator_intake(photos: Any, *events: dict[str, Any], corrected: Any = None, **overrides: Any) -> dict[str, Any]:
    return {"id": "intake-1", "tenantId": TENANT_A, "snapshotId": SNAPSHOT_1, "auditEvents": list(events),
            "parsedFields": {"rent": {"normalizedValue": 58000, "correctedValue": None},
                             "photos": {"normalizedValue": photos, "correctedValue": corrected}}, **overrides}


def _event(name: str, at: str, action: str, **metadata: Any) -> dict[str, Any]:
    return {"id": name, "occurredAt": f"2026-12-0{at}T00:00:00Z", "action": action, "metadata": metadata}


def _decided(name: str, at: str, kind: str = "create") -> dict[str, Any]:
    return _event(name, at, f"intake.decide.{kind}", targetListingId=LISTING)


def _corrected(name: str, at: str, value: Any) -> dict[str, Any]:
    return _event(name, at, "intake.correct", beforeAfter=[{"field": "photos", "before": None, "after": value}])


def test_operator_correction_counts_only_from_the_decision_that_published_it() -> None:
    waiting = _operator_intake([_photo(SHA_A)], _decided("AUD-1", "1"), _corrected("AUD-2", "2", [_photo(SHA_B)]),
                               corrected=[_photo(SHA_B)])
    published = {**waiting, "auditEvents": [*waiting["auditEvents"], _decided("AUD-3", "3", "revise")]}

    before = _persisted(intakes=[waiting]).current(_principal(), TENANT_A, LISTING)
    history = _persisted(intakes=[published]).history(_principal(), TENANT_A, LISTING)

    assert (before.version.audit_event_id, before.photos[0].content_sha256) == ("AUD-1", SHA_A)
    assert [(row.version.kind.value, row.version.audit_event_id, row.photos[0].content_sha256) for row in history] == [
        ("PUBLISHED_REVISION", "AUD-1", SHA_A),
        ("PUBLISHED_REVISION", "AUD-3", SHA_B),
        ("MANUAL_CORRECTION", "AUD-2", SHA_B),
    ]


def test_retry_after_the_decision_makes_the_old_version_unprovable_not_rewritten() -> None:
    model = _persisted(intakes=[_operator_intake(
        [_photo(SHA_C)], _decided("AUD-1", "1"), _event("AUD-2", "2", "intake.retry"))])

    current = model.current(_principal(), TENANT_A, LISTING)
    version = model.versions(_principal(), TENANT_A, LISTING)[0]

    assert (current.status, current.reason, current.photos) == (PhotoStatus.NO_PHOTO, "PHOTO_VERSION_UNAVAILABLE", ())
    assert current.version.source_snapshot_id is None
    assert (version.unavailable_reason, version.changes) == ("VERSION_VALUES_UNAVAILABLE", ())


def test_replayed_job_that_the_worker_quarantined_withdraws_the_published_photo() -> None:
    replayed = _operator_intake([_photo(SHA_A)], _decided("AUD-1", "1"),
                                _event("AUD-2", "2", "intake.retry", stage="SUBMITTED"), stage="QUARANTINED")

    history = _persisted(intakes=[replayed]).history(_principal(), TENANT_A, LISTING)
    pending = _persisted(intakes=[{**replayed, "stage": "SUBMITTED"}]).current(_principal(), TENANT_A, LISTING)

    assert [(row.status, row.reason, row.version.audit_event_id) for row in history] == [
        (PhotoStatus.HAS_PHOTO, None, "AUD-1"), (PhotoStatus.INVALIDATED, "PHOTO_SOURCE_WITHDRAWN", "AUD-2")]
    # Until the worker decides, the retried version is only unprovable.
    assert (pending.status, pending.reason) == (PhotoStatus.NO_PHOTO, "PHOTO_VERSION_UNAVAILABLE")


def test_operator_history_ignores_other_tenants_other_listings_and_undecided_intakes() -> None:
    foreign = _operator_intake([_photo(SHA_A)], _decided("AUD-1", "1"), tenantId=TENANT_B)
    other = _operator_intake([_photo(SHA_A)], _event("AUD-2", "1", "intake.decide.create", targetListingId=OTHER_LISTING))
    rejected = _operator_intake([_photo(SHA_A)], _decided("AUD-3", "1", "reject"))

    model = _persisted(intakes=[foreign, other, rejected])

    assert model.history(_principal(), TENANT_A, LISTING) == ()
    assert model.versions(_principal(), TENANT_A, LISTING) == ()


def test_confirmed_duplicate_adds_its_own_source_photo_without_changing_values() -> None:
    first = _operator_intake([_photo(SHA_A)], _decided("AUD-1", "1"))
    silent = _operator_intake(None, _decided("AUD-2", "2", "duplicate"), snapshotId=SNAPSHOT_2)
    newer = _operator_intake([_photo(SHA_B)], _decided("AUD-3", "3", "duplicate"), snapshotId=SNAPSHOT_2)
    model = _persisted(intakes=[first, silent, newer])

    assert [(row.version.kind.value, row.photos[0].content_sha256)
            for row in model.history(_principal(), TENANT_A, LISTING)] == [
        ("PUBLISHED_REVISION", SHA_A), ("SOURCE_SNAPSHOT", SHA_B)]
    assert _changes(model) == [("CREATED", [("rent", None, 58000)]), ("DUPLICATE_CONFIRMED", []),
                               ("DUPLICATE_CONFIRMED", [])]


@pytest.mark.parametrize("kind", ["quarantine", "reject"])
def test_withdrawing_the_current_source_invalidates_its_photo_without_reviving_an_older_one(kind: str) -> None:
    first = _operator_intake([_photo(SHA_A)], _decided("AUD-1", "1"), _decided("AUD-4", "4", kind))
    second = _operator_intake([_photo(SHA_B)], _decided("AUD-2", "2", "revise"), _decided("AUD-3", "3", kind),
                              snapshotId=SNAPSHOT_2)

    current = _persisted(intakes=[first, second]).current(_principal(), TENANT_A, LISTING)
    superseded = {**second, "auditEvents": second["auditEvents"][:1]}
    unaffected = _persisted(intakes=[first, superseded]).current(_principal(), TENANT_A, LISTING)

    assert (current.status, current.reason, current.photos) == (
        PhotoStatus.INVALIDATED, "PHOTO_SOURCE_WITHDRAWN", ())
    assert (current.version.source_snapshot_id, current.version.audit_event_id) == (SNAPSHOT_2, "AUD-3")
    # Withdrawing an already superseded source leaves the current photo alone.
    assert (unaffected.status, unaffected.photos[0].content_sha256) == (PhotoStatus.HAS_PHOTO, SHA_B)


def test_archive_and_merge_appear_as_status_changes_without_naming_the_other_listing() -> None:
    model = _persisted(audit_events=[
        {"id": "AUD-NET-1", "occurredAt": "2026-12-05T00:00:00Z", "action": "listing.merge", "targetId": OTHER_LISTING,
         "metadata": {"sourceListingId": LISTING, "targetListingId": OTHER_LISTING,
                      "before": {"sourceStatus": "watching"}, "after": {"sourceStatus": "duplicate"}}},
        {"id": "AUD-NET-2", "occurredAt": "2026-12-06T00:00:00Z", "action": "listing.archive", "targetId": LISTING,
         "metadata": {"before": {"status": "duplicate"}, "after": {"status": "archived"}}},
        {"id": "AUD-NET-3", "occurredAt": "2026-12-06T00:00:00Z", "action": "listing.archive",
         "targetId": OTHER_LISTING, "metadata": {"before": {"status": "new"}, "after": {"status": "archived"}}},
    ])

    assert _changes(model) == [("MERGED", [("status", "watching", "duplicate")]),
                               ("ARCHIVED", [("status", "duplicate", "archived")])]
    assert OTHER_LISTING not in str([row.to_dict() for row in model.versions(_principal(), TENANT_A, LISTING)])
