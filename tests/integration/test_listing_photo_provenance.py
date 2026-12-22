"""Listing photo source status and update history (ODP-LISTING-RADAR-PHOTOS-HISTORY-261221-DEV).

Backend read model for W12. Entries come from the existing canonical intake
(snapshot / parser run via ``intake_correction_lineage``), published listing
revisions and applied human corrections. The model is wired into
``NetworkListingService`` and ``ListingRadarPanel`` on the original card.
"""

from __future__ import annotations

from typing import Any

import pytest

from modules.listing.application.listing_photos import (
    PHOTO_STATUS_LABEL,
    InMemoryListingPhotoStore,
    ListingPhotoAccessDenied,
    ListingPhotoListingUnknown,
    ListingPhotoReadModel,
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


def _model(*listings: tuple[str, str]) -> tuple[ListingPhotoReadModel, InMemoryListingPhotoStore]:
    store = InMemoryListingPhotoStore(listings or [(TENANT_A, LISTING)])
    return ListingPhotoReadModel(store), store


# ---------------------------------------------------------------------------
# Four states, each with the identifiers of the record that decided it.
# ---------------------------------------------------------------------------


def test_source_snapshot_photo_is_has_photo_with_snapshot_identity() -> None:
    model, _ = _model()
    model.record(entry_from_intake(_intake([_photo(SHA_A)]), recorded_at="2026-12-01T00:00:00Z"))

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
    model, _ = _model()
    model.record(entry_from_intake(_intake(photos), recorded_at="2026-12-01T00:00:00Z"))

    state = model.current(_principal(), TENANT_A, LISTING)

    assert (state.status, state.reason, state.label) == (PhotoStatus.NO_PHOTO, reason, "無圖")
    assert state.version.source_snapshot_id == SNAPSHOT_1
    assert state.photos == ()


def test_rejected_and_invalidated_photos_keep_their_state_and_reason() -> None:
    model, _ = _model()
    model.record(entry_from_revision(_revision([_photo(SHA_A, "REJECTED", "PHOTO_SHOWS_OTHER_PROPERTY")])))
    rejected = model.current(_principal(), TENANT_A, LISTING)
    model.record(entry_from_revision(_revision([_photo(SHA_B, "INVALIDATED", "SOURCE_IMAGE_EXPIRED")],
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
    model, _ = _model()
    model.record(entry_from_revision(_revision([_photo(SHA_A)])))
    model.record(entry_from_correction(_correction([_photo(SHA_B)])))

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
    model, store = _model()
    second = entry_from_intake(_intake([_photo(SHA_B)], snapshot=SNAPSHOT_2, run=RUN_2),
                               recorded_at="2026-12-05T00:00:00Z")
    first = entry_from_intake(_intake([_photo(SHA_A)]), recorded_at="2026-12-01T00:00:00Z")
    published = entry_from_revision(_revision([_photo(SHA_A)], at="2026-12-02T00:00:00Z"))

    # Appended out of time order; read back oldest first.
    assert [model.record(entry) for entry in (second, first, published)] == [True, True, True]
    history = model.history(_principal(), TENANT_A, LISTING)

    assert [item.version.key for item in history] == [first.version.key, published.version.key,
                                                      second.version.key]
    assert [item.recorded_at.isoformat() for item in history] == [
        "2026-12-01T00:00:00+00:00", "2026-12-02T00:00:00+00:00", "2026-12-05T00:00:00+00:00"]
    assert {(item.tenant_id, item.listing_id) for item in history} == {(TENANT_A, LISTING)}
    current = model.current(_principal(), TENANT_A, LISTING)
    assert (current.version.source_snapshot_id, current.photos[0].content_sha256) == (SNAPSHOT_2, SHA_B)


def test_replayed_source_update_does_not_duplicate_and_conflict_is_refused() -> None:
    model, store = _model()
    entry = entry_from_intake(_intake([_photo(SHA_A)]), recorded_at="2026-12-01T00:00:00Z")

    assert model.record(entry) is True
    assert model.record(entry_from_intake(_intake([_photo(SHA_A)]), recorded_at="2026-12-01T00:00:00Z")) is False
    with pytest.raises(ValueError, match="LISTING_PHOTO_VERSION_CONFLICT"):
        model.record(entry_from_intake(_intake([_photo(SHA_C)]), recorded_at="2026-12-01T00:00:00Z"))
    assert len(store.entries(TENANT_A, LISTING)) == 1


def test_unknown_listing_is_refused_and_never_created() -> None:
    model, store = _model()
    entry = entry_from_intake(_intake([_photo(SHA_A)], listing=OTHER_LISTING), recorded_at="2026-12-01T00:00:00Z")

    with pytest.raises(ListingPhotoListingUnknown):
        model.record(entry)
    with pytest.raises(ListingPhotoListingUnknown):
        model.current(_principal(), TENANT_A, OTHER_LISTING)
    assert store.has_listing(TENANT_A, OTHER_LISTING) is False
    assert store.entries(TENANT_A, OTHER_LISTING) == ()


def test_unresolved_intake_cannot_open_a_listing() -> None:
    with pytest.raises(ValueError, match="LISTING_PHOTO_RESOLVED_LISTING_ID_REQUIRED"):
        entry_from_intake(_intake([_photo(SHA_A)], listing=None), recorded_at="2026-12-01T00:00:00Z")


# ---------------------------------------------------------------------------
# Tenant isolation: same listing id in two tenants.
# ---------------------------------------------------------------------------


def test_same_listing_id_in_two_tenants_is_isolated() -> None:
    model, _ = _model((TENANT_A, LISTING), (TENANT_B, LISTING))
    model.record(entry_from_intake(_intake([_photo(SHA_A)]), recorded_at="2026-12-01T00:00:00Z"))
    model.record(entry_from_intake(_intake([_photo(SHA_B)], tenant=TENANT_B, snapshot=SNAPSHOT_2, run=RUN_2),
                                   recorded_at="2026-12-01T00:00:00Z"))

    own_a = model.current(_principal(TENANT_A), TENANT_A, LISTING)
    own_b = model.current(_principal(TENANT_B), TENANT_B, LISTING)
    assert [photo.content_sha256 for photo in own_a.photos] == [SHA_A]
    assert [photo.content_sha256 for photo in own_b.photos] == [SHA_B]
    assert [item.version.source_snapshot_id for item in model.history(_principal(TENANT_A), TENANT_A, LISTING)] == [
        SNAPSHOT_1]

    for read in (model.current, model.history):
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


def test_entry_for_a_listing_of_another_tenant_is_refused() -> None:
    model, store = _model((TENANT_A, LISTING))

    with pytest.raises(ListingPhotoListingUnknown):
        model.record(entry_from_revision(_revision([_photo(SHA_A)], tenant=TENANT_B)))
    assert store.entries(TENANT_B, LISTING) == ()
    assert store.entries(TENANT_A, LISTING) == ()


# ---------------------------------------------------------------------------
# Rejected or invalidated content is never laundered into a usable photo.
# ---------------------------------------------------------------------------


def test_rejected_content_stays_rejected_when_a_later_revision_reuses_it() -> None:
    model, _ = _model()
    model.record(entry_from_revision(_revision([_photo(SHA_A, "REJECTED", "WATERMARKED")])))
    model.record(entry_from_revision(_revision([_photo(SHA_A)], revision=REVISION_2, no=2,
                                               at="2026-12-04T00:00:00Z")))

    state = model.current(_principal(), TENANT_A, LISTING)

    assert (state.status, state.reason, state.photos) == (PhotoStatus.REJECTED, "WATERMARKED", ())
    assert state.version.listing_revision_id == REVISION_2


def test_invalidated_content_stays_invalidated_when_a_correction_reasserts_it() -> None:
    model, _ = _model()
    model.record(entry_from_intake(_intake([_photo(SHA_A, "INVALIDATED", "SOURCE_SNAPSHOT_PURGED")]),
                                   recorded_at="2026-12-01T00:00:00Z"))
    model.record(entry_from_correction(_correction([_photo(SHA_A)])))

    state = model.current(_principal(), TENANT_A, LISTING)

    assert (state.status, state.reason) == (PhotoStatus.INVALIDATED, "SOURCE_SNAPSHOT_PURGED")
    assert state.version.correction_id == CORRECTION_1
    assert state.photos == ()


def test_new_content_after_rejection_is_usable_without_rewriting_history() -> None:
    model, _ = _model()
    model.record(entry_from_revision(_revision([_photo(SHA_A, "REJECTED")])))
    model.record(entry_from_correction(_correction([_photo(SHA_A), _photo(SHA_B)])))

    history = model.history(_principal(), TENANT_A, LISTING)

    assert [item.status for item in history] == [PhotoStatus.REJECTED, PhotoStatus.HAS_PHOTO]
    assert history[0].reason == "PHOTO_REJECTED"
    assert [photo.content_sha256 for photo in history[1].photos] == [SHA_B]


def test_older_photos_are_not_inherited_by_a_revision_without_photos() -> None:
    model, _ = _model()
    model.record(entry_from_revision(_revision([_photo(SHA_A)])))
    model.record(entry_from_revision(_revision(None, revision=REVISION_2, no=2, at="2026-12-04T00:00:00Z",
                                               include=False)))

    state = model.current(_principal(), TENANT_A, LISTING)

    assert (state.status, state.reason, state.version.revision_no) == (
        PhotoStatus.NO_PHOTO, "PHOTO_FIELD_ABSENT", 2)
