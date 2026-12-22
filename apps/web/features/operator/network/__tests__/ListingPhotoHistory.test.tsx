import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { buildNetworkFindAreasViewModel } from "../../networkFindAreasViewModel";
import type { Listing } from "../../types";
import {
  ListingPhotoHistory,
  type ListingPhotoRecord,
  type ListingPhotoState,
  type ListingPhotoVersionRef,
} from "../ListingPhotoHistory";
import { ListingRadarPanel } from "../ListingRadarPanel";

vi.mock("../intake/AssistedIntakeSection", () => ({ AssistedIntakeSection: () => <div /> }));

afterEach(cleanup);

const TENANT_A = "0b8f5a52-6f0e-4d0c-9a1e-0000000000aa";
const TENANT_B = "0b8f5a52-6f0e-4d0c-9a1e-0000000000bb";
const LISTING_1 = "7d1c2e3f-1111-4c2d-8e9f-000000000001";
const LISTING_2 = "7d1c2e3f-1111-4c2d-8e9f-000000000002";
const LISTING_3 = "7d1c2e3f-1111-4c2d-8e9f-000000000003";
const SNAPSHOT_1 = "5a000000-0000-4000-8000-000000000001";
const RUN_1 = "9b000000-0000-4000-8000-000000000001";
const REVISION_1 = "4c000000-0000-4000-8000-000000000001";
const CORRECTION_1 = "3d000000-0000-4000-8000-000000000001";
const SHA_A = "a".repeat(64);
const SHA_B = "b".repeat(64);
const SHA_C = "c".repeat(64);

const snapshotVersion: ListingPhotoVersionRef = {
  kind: "SOURCE_SNAPSHOT",
  sourceSnapshotId: SNAPSHOT_1,
  parserRunId: RUN_1,
  listingRevisionId: null,
  revisionNo: null,
  correctionId: null,
};

const revisionVersion: ListingPhotoVersionRef = {
  kind: "PUBLISHED_REVISION",
  sourceSnapshotId: SNAPSHOT_1,
  parserRunId: RUN_1,
  listingRevisionId: REVISION_1,
  revisionNo: 2,
  correctionId: null,
};

const correctionVersion: ListingPhotoVersionRef = {
  kind: "MANUAL_CORRECTION",
  sourceSnapshotId: null,
  parserRunId: null,
  listingRevisionId: null,
  revisionNo: null,
  correctionId: CORRECTION_1,
};

function makeState(overrides: Partial<ListingPhotoState> = {}): ListingPhotoState {
  return {
    tenantId: TENANT_A,
    listingId: LISTING_1,
    status: "HAS_PHOTO",
    label: "有圖",
    reason: null,
    version: snapshotVersion,
    recordedAt: "2026-12-01T00:00:00+00:00",
    photos: [
      {
        objectUri: "s3://intake-snapshots/photo-a.jpg",
        contentSha256: SHA_A,
        disposition: "USABLE",
        reason: null,
      },
    ],
    ...overrides,
  };
}

function makeListing(id: string, address: string): Listing {
  return {
    id,
    sourceId: "recorded-source",
    heatZoneId: null,
    address,
    status: "new",
    rentPerMonth: 30000,
    areaPing: 25,
    geocodeConfidence: null,
    hardRuleFailures: null,
  };
}

describe("ListingPhotoHistory", () => {
  it.each([
    {
      name: "HAS_PHOTO",
      state: makeState({
        status: "HAS_PHOTO",
        label: "有圖",
        reason: null,
        photos: [
          {
            objectUri: "s3://intake-snapshots/has-photo.jpg",
            contentSha256: SHA_A,
            disposition: "USABLE",
            reason: null,
          },
        ],
      }),
      expectedLabel: "有圖",
      expectedReason: "已收錄 1 筆來源參照",
    },
    {
      name: "NO_PHOTO",
      state: makeState({
        status: "NO_PHOTO",
        label: "無圖",
        reason: "PHOTO_FIELD_ABSENT",
        photos: [],
      }),
      expectedLabel: "無圖",
      expectedReason: "PHOTO_FIELD_ABSENT",
    },
    {
      name: "REJECTED",
      state: makeState({
        status: "REJECTED",
        label: "拒用",
        reason: "PHOTO_SHOWS_OTHER_PROPERTY",
        version: revisionVersion,
        photos: [],
      }),
      expectedLabel: "拒用",
      expectedReason: "PHOTO_SHOWS_OTHER_PROPERTY",
    },
    {
      name: "INVALIDATED",
      state: makeState({
        status: "INVALIDATED",
        label: "失效",
        reason: "SOURCE_IMAGE_EXPIRED",
        version: revisionVersion,
        photos: [],
      }),
      expectedLabel: "失效",
      expectedReason: "SOURCE_IMAGE_EXPIRED",
    },
  ])("renders $name state with visible label and reason", ({ name, state, expectedLabel, expectedReason }) => {
    render(<ListingPhotoHistory current={state} history={[state]} listingId={LISTING_1} />);

    const badge = screen.getByTestId("listing-photo-status");
    expect(badge).toHaveAttribute("data-photo-status", name);
    expect(badge).toHaveTextContent(expectedLabel);
    expect(screen.getByTestId("listing-photo-reason")).toHaveTextContent(expectedReason);
    expect(screen.getByTestId("listing-photo-history")).not.toHaveTextContent(LISTING_1);
  });

  it("trusts backend status without re-judging from photos array length", () => {
    const emptyHasPhoto = makeState({
      status: "HAS_PHOTO",
      label: "有圖",
      reason: null,
      photos: [],
    });
    const view = render(
      <ListingPhotoHistory current={emptyHasPhoto} history={[emptyHasPhoto]} listingId={LISTING_1} />,
    );
    expect(screen.getByTestId("listing-photo-status")).toHaveTextContent("有圖");
    expect(screen.getByTestId("listing-photo-status")).toHaveAttribute("data-photo-status", "HAS_PHOTO");
    expect(screen.getByTestId("listing-photo-reason")).toHaveTextContent("已收錄 0 筆來源參照");

    const rejectedWithRef = makeState({
      status: "REJECTED",
      label: "拒用",
      reason: "WATERMARKED",
      photos: [
        {
          objectUri: "s3://intake-snapshots/watermarked.jpg",
          contentSha256: SHA_B,
          disposition: "REJECTED",
          reason: "WATERMARKED",
        },
      ],
    });
    view.rerender(
      <ListingPhotoHistory current={rejectedWithRef} history={[rejectedWithRef]} listingId={LISTING_1} />,
    );
    expect(screen.getByTestId("listing-photo-status")).toHaveTextContent("拒用");
    expect(screen.getByTestId("listing-photo-status")).toHaveAttribute("data-photo-status", "REJECTED");
    expect(screen.getByTestId("listing-photo-reason")).toHaveTextContent("WATERMARKED");
  });

  it("shows all three version sources with traceable ids in the exact backend order", () => {
    // Deliberately out of timestamp order to verify the frontend never re-sorts.
    const manualCorrection = makeState({
      status: "HAS_PHOTO",
      label: "有圖",
      reason: null,
      version: correctionVersion,
      recordedAt: "2026-12-03T08:00:00+00:00",
      photos: [
        {
          objectUri: "s3://intake-snapshots/manual-c.jpg",
          contentSha256: SHA_C,
          disposition: "USABLE",
          reason: null,
        },
      ],
    });
    const sourceSnapshot = makeState({
      status: "NO_PHOTO",
      label: "無圖",
      reason: "PHOTO_VALUE_EMPTY",
      version: snapshotVersion,
      recordedAt: "2026-12-01T08:00:00+00:00",
      photos: [],
    });
    const publishedRevision = makeState({
      status: "INVALIDATED",
      label: "失效",
      reason: "SOURCE_IMAGE_EXPIRED",
      version: revisionVersion,
      recordedAt: "2026-12-02T08:00:00+00:00",
      photos: [],
    });

    render(
      <ListingPhotoHistory
        current={manualCorrection}
        history={[manualCorrection, sourceSnapshot, publishedRevision]}
        listingId={LISTING_1}
      />,
    );

    const item0 = screen.getByTestId("listing-photo-history-item-0");
    const item1 = screen.getByTestId("listing-photo-history-item-1");
    const item2 = screen.getByTestId("listing-photo-history-item-2");

    expect(item0).toHaveAttribute("data-version-kind", "MANUAL_CORRECTION");
    expect(item0).toHaveTextContent("人工補件");
    expect(item0).toHaveTextContent(CORRECTION_1);
    expect(item0).toHaveTextContent("2026-12-03T08:00:00+00:00");

    expect(item1).toHaveAttribute("data-version-kind", "SOURCE_SNAPSHOT");
    expect(item1).toHaveTextContent("來源快照");
    expect(item1).toHaveTextContent(SNAPSHOT_1);
    expect(item1).toHaveTextContent(RUN_1);
    expect(item1).toHaveTextContent("2026-12-01T08:00:00+00:00");

    expect(item2).toHaveAttribute("data-version-kind", "PUBLISHED_REVISION");
    expect(item2).toHaveTextContent("已發布版本");
    expect(item2).toHaveTextContent(REVISION_1);
    expect(item2).toHaveTextContent("版本 #2");
    expect(item2).toHaveTextContent("2026-12-02T08:00:00+00:00");

    const ordered = within(screen.getByTestId("listing-photo-history-list")).getAllByTestId(
      /^listing-photo-history-item-/,
    );
    expect(ordered.map((el) => el.getAttribute("data-version-kind"))).toEqual([
      "MANUAL_CORRECTION",
      "SOURCE_SNAPSHOT",
      "PUBLISHED_REVISION",
    ]);
  });

  it("displays objectUri only as plain text references without loading images or links", () => {
    const state = makeState({
      photos: [
        {
          objectUri: "s3://private-bucket/listings/photo-1.jpg",
          contentSha256: SHA_A,
          disposition: "USABLE",
          reason: null,
        },
        {
          objectUri: "https://storage.example.internal/listings/photo-2.jpg",
          contentSha256: SHA_B,
          disposition: "USABLE",
          reason: null,
        },
      ],
    });

    const { container } = render(
      <ListingPhotoHistory current={state} history={[state]} listingId={LISTING_1} />,
    );

    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("picture")).toBeNull();
    expect(container.querySelector("source")).toBeNull();
    expect(container.querySelector("iframe")).toBeNull();
    expect(container.querySelector("a")).toBeNull();

    const refs = screen.getByTestId("listing-photo-refs");
    expect(refs).toHaveTextContent("s3://private-bucket/listings/photo-1.jpg");
    expect(refs).toHaveTextContent("https://storage.example.internal/listings/photo-2.jpg");
    expect(refs.querySelector(`[data-content-sha256="${SHA_A}"]`)).toHaveAttribute("title", SHA_A);
    expect(refs.querySelector(`[data-content-sha256="${SHA_B}"]`)).toHaveAttribute("title", SHA_B);
  });

  it("shows 尚未取得 when photo data is omitted or null without inventing any photo status", () => {
    const view = render(<ListingPhotoHistory listingId={LISTING_1} />);
    const assertUnavailable = () => {
      const section = screen.getByTestId("listing-photo-history");
      expect(section).toHaveAttribute("data-photo-state", "unavailable");
      expect(screen.getByTestId("listing-photo-status")).toHaveTextContent("尚未取得");
      expect(screen.getByTestId("listing-photo-unavailable")).toHaveTextContent("尚未取得");
      for (const forbidden of ["有圖", "無圖", "拒用", "失效", "物件照片 placeholder"]) {
        expect(section).not.toHaveTextContent(forbidden);
      }
    };
    assertUnavailable();

    view.rerender(<ListingPhotoHistory current={null} history={[makeState()]} listingId={LISTING_1} />);
    assertUnavailable();
  });

  it("fails closed when current or history listingId or tenantId mismatches", () => {
    const assertMismatch = () => {
      const section = screen.getByTestId("listing-photo-history");
      expect(section).toHaveAttribute("data-photo-state", "mismatch");
      expect(screen.getByTestId("listing-photo-status")).toHaveTextContent("資料不符");
      expect(screen.getByTestId("listing-photo-mismatch")).toBeInTheDocument();
      for (const leaked of [
        "有圖",
        "無圖",
        "拒用",
        "失效",
        "PHOTO_SHOWS_OTHER_PROPERTY",
        "s3://intake-snapshots/photo-a.jpg",
        CORRECTION_1,
        REVISION_1,
      ]) {
        expect(section).not.toHaveTextContent(leaked);
      }
    };

    const view = render(
      <ListingPhotoHistory
        current={makeState({ listingId: LISTING_2, reason: "PHOTO_SHOWS_OTHER_PROPERTY" })}
        history={[makeState({ listingId: LISTING_2, version: correctionVersion })]}
        listingId={LISTING_1}
      />,
    );
    assertMismatch();

    view.rerender(
      <ListingPhotoHistory
        current={makeState({ listingId: LISTING_1 })}
        history={[
          makeState({ listingId: LISTING_1, version: revisionVersion }),
          makeState({ listingId: LISTING_2, version: correctionVersion }),
        ]}
        listingId={LISTING_1}
      />,
    );
    assertMismatch();

    view.rerender(
      <ListingPhotoHistory
        current={makeState({ listingId: LISTING_1, tenantId: TENANT_A })}
        history={[makeState({ listingId: LISTING_1, tenantId: TENANT_B, version: correctionVersion })]}
        listingId={LISTING_1}
      />,
    );
    assertMismatch();

    view.rerender(
      <ListingPhotoHistory
        current={null}
        history={[
          makeState({ listingId: LISTING_1, tenantId: TENANT_A, version: revisionVersion }),
          makeState({ listingId: LISTING_1, tenantId: TENANT_B, version: correctionVersion }),
        ]}
        listingId={LISTING_1}
      />,
    );
    assertMismatch();
  });
});

describe("ListingRadarPanel photo history integration", () => {
  it("shows 尚未取得 when photoHistoryByListing prop is omitted", () => {
    const listing = makeListing(LISTING_1, "台北市信義區松仁路 1 號");
    const view = buildNetworkFindAreasViewModel({ heatZones: [], candidates: [], listings: [listing] });
    render(
      <ListingRadarPanel
        activeRoleId="expansion-manager"
        listings={[listing]}
        rows={view.listingRadar}
        sources={[]}
      />,
    );

    const section = screen.getByTestId("listing-photo-history");
    expect(section).toHaveAttribute("data-photo-state", "unavailable");
    expect(screen.getByTestId("listing-photo-status")).toHaveTextContent("尚未取得");
    for (const forbidden of ["有圖", "無圖", "拒用", "失效", "物件照片 placeholder"]) {
      expect(section).not.toHaveTextContent(forbidden);
    }
    expect(screen.queryByText("物件照片 placeholder")).toBeNull();
  });

  it("refuses a mismatched record keyed under the selected listing id", () => {
    const listing = makeListing(LISTING_1, "台北市信義區松仁路 1 號");
    const view = buildNetworkFindAreasViewModel({ heatZones: [], candidates: [], listings: [listing] });
    const records = new Map<string, ListingPhotoRecord>([
      [
        LISTING_1,
        {
          current: makeState({ listingId: LISTING_2, reason: "FOREIGN_LISTING_REASON" }),
          history: [makeState({ listingId: LISTING_2, version: correctionVersion })],
        },
      ],
    ]);

    render(
      <ListingRadarPanel
        activeRoleId="expansion-manager"
        listings={[listing]}
        photoHistoryByListing={records}
        rows={view.listingRadar}
        sources={[]}
      />,
    );

    const section = screen.getByTestId("listing-photo-history");
    expect(section).toHaveAttribute("data-photo-state", "mismatch");
    expect(section).not.toHaveTextContent("FOREIGN_LISTING_REASON");
    expect(section).not.toHaveTextContent(CORRECTION_1);
    expect(section).not.toHaveTextContent("s3://intake-snapshots/photo-a.jpg");
  });

  it("updates photo state and history cleanly when switching selected listings", () => {
    const listing1 = makeListing(LISTING_1, "台北市信義區松仁路 1 號");
    const listing2 = makeListing(LISTING_2, "台北市大安區忠孝東路 2 號");
    const listing3 = makeListing(LISTING_3, "台北市中山區南京東路 3 號");
    const listings = [listing1, listing2, listing3];
    const view = buildNetworkFindAreasViewModel({ heatZones: [], candidates: [], listings });

    const listing1Snapshot = makeState({
      listingId: LISTING_1,
      status: "HAS_PHOTO",
      label: "有圖",
      version: snapshotVersion,
      recordedAt: "2026-12-01T00:00:00+00:00",
      photos: [
        {
          objectUri: "s3://intake-snapshots/listing-1.jpg",
          contentSha256: SHA_A,
          disposition: "USABLE",
          reason: null,
        },
      ],
    });
    const listing2Correction = makeState({
      listingId: LISTING_2,
      status: "REJECTED",
      label: "拒用",
      reason: "PHOTO_SHOWS_OTHER_PROPERTY",
      version: correctionVersion,
      recordedAt: "2026-12-04T00:00:00+00:00",
      photos: [],
    });

    const records = new Map<string, ListingPhotoRecord>([
      [LISTING_1, { current: listing1Snapshot, history: [listing1Snapshot] }],
      [LISTING_2, { current: listing2Correction, history: [listing2Correction] }],
    ]);

    render(
      <ListingRadarPanel
        activeRoleId="expansion-manager"
        listings={listings}
        photoHistoryByListing={records}
        rows={view.listingRadar}
        sources={[]}
      />,
    );

    // Initially selects listing 1.
    let section = screen.getByTestId("listing-photo-history");
    expect(screen.getByTestId("listing-photo-status")).toHaveTextContent("有圖");
    expect(section).toHaveTextContent("s3://intake-snapshots/listing-1.jpg");
    expect(section).toHaveTextContent(SNAPSHOT_1);
    expect(screen.queryByText("物件照片 placeholder")).toBeNull();

    // Switch to listing 2.
    fireEvent.click(screen.getByTestId(`listing-row-${LISTING_2}`));
    section = screen.getByTestId("listing-photo-history");
    expect(screen.getByTestId("listing-photo-status")).toHaveTextContent("拒用");
    expect(screen.getByTestId("listing-photo-reason")).toHaveTextContent("PHOTO_SHOWS_OTHER_PROPERTY");
    expect(section).toHaveTextContent(CORRECTION_1);
    expect(section).not.toHaveTextContent("s3://intake-snapshots/listing-1.jpg");
    expect(section).not.toHaveTextContent(SNAPSHOT_1);

    // Switch to listing 3 (no photo record).
    fireEvent.click(screen.getByTestId(`listing-row-${LISTING_3}`));
    section = screen.getByTestId("listing-photo-history");
    expect(section).toHaveAttribute("data-photo-state", "unavailable");
    expect(screen.getByTestId("listing-photo-status")).toHaveTextContent("尚未取得");
    expect(section).not.toHaveTextContent("拒用");
    expect(section).not.toHaveTextContent("PHOTO_SHOWS_OTHER_PROPERTY");
    expect(section).not.toHaveTextContent(CORRECTION_1);
    expect(section).not.toHaveTextContent("無圖");
    expect(section).not.toHaveTextContent("有圖");
    expect(screen.queryByText("物件照片 placeholder")).toBeNull();
  });
});
