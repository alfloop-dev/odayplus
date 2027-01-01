import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { buildNetworkFindAreasViewModel } from "../../networkFindAreasViewModel";
import type { Listing } from "../../types";
import {
  ListingPhotoHistory,
  type ListingPhotoState,
  type ListingPhotoVersionRef,
} from "../ListingPhotoHistory";
import {
  createListingHistoryReader,
  type ListingHistory,
  type ListingHistoryReader,
  type ListingHistoryResult,
} from "../listingHistoryClient";
import { ListingRadarPanel } from "../ListingRadarPanel";

vi.mock("../intake/AssistedIntakeSection", () => ({ AssistedIntakeSection: () => <div /> }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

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

function makeHistory(state: ListingPhotoState, versions: ListingHistory["versions"] = []): ListingHistory {
  return { tenantId: state.tenantId, listingId: state.listingId, photos: { current: state, history: [state] }, versions };
}

function makeReader(records: Record<string, ListingHistoryResult<ListingHistory>>, photo = vi.fn()): ListingHistoryReader {
  if (!photo.getMockImplementation()) photo.mockResolvedValue({ ok: false, denied: true, message: "照片目前無法存取" });
  return {
    read: vi.fn(async (id: string) => records[id] ?? { ok: false, denied: true, message: "照片與更新歷程目前無法存取（HTTP 404）" }),
    photo,
  };
}

function renderPanel(listings: Listing[], historyReader?: ListingHistoryReader) {
  const rows = buildNetworkFindAreasViewModel({ heatZones: [], candidates: [], listings }).listingRadar;
  const panel = (reader?: ListingHistoryReader) => (
    <ListingRadarPanel activeRoleId="expansion-manager" historyReader={reader} listings={listings} rows={rows} sources={[]} />
  );
  const view = render(panel(historyReader));
  return { refresh: (reader: ListingHistoryReader) => view.rerender(panel(reader)) };
}

function stubObjectUrls() {
  let next = 0;
  const createObjectURL = vi.fn(() => `blob:photo-${++next}`), revokeObjectURL = vi.fn();
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL, revokeObjectURL }));
  return { createObjectURL, revokeObjectURL };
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
  it("shows 尚未取得 when no reader is available", () => {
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

  it("refuses a record that belongs to another listing", async () => {
    renderPanel([makeListing(LISTING_1, "台北市信義區松仁路 1 號")], makeReader({
      [LISTING_1]: { ok: true, value: makeHistory(makeState({ listingId: LISTING_2, reason: "FOREIGN_LISTING_REASON" })) },
    }));

    await waitFor(() => expect(screen.getByTestId("listing-photo-history")).toHaveAttribute("data-photo-state", "mismatch"));
    const section = screen.getByTestId("listing-photo-history");
    expect(section).not.toHaveTextContent("FOREIGN_LISTING_REASON");
    expect(section).not.toHaveTextContent("s3://intake-snapshots/photo-a.jpg");
  });

  it("reads each selected listing and never paints the previous listing's photos", async () => {
    const listings = [LISTING_1, LISTING_2, LISTING_3].map((id, index) => makeListing(id, `台北市信義區松仁路 ${index + 1} 號`));
    const reader = makeReader({
      [LISTING_1]: { ok: true, value: makeHistory(makeState()) },
      [LISTING_2]: { ok: true, value: makeHistory(makeState({
        listingId: LISTING_2, status: "REJECTED", label: "拒用", reason: "PHOTO_SHOWS_OTHER_PROPERTY",
        version: correctionVersion, photos: [],
      })) },
    });
    renderPanel(listings, reader);

    await waitFor(() => expect(screen.getByTestId("listing-photo-status")).toHaveTextContent("有圖"));
    fireEvent.click(screen.getByTestId(`listing-row-${LISTING_2}`));
    expect(screen.getByTestId("listing-photo-unavailable")).toHaveTextContent("讀取中");
    expect(screen.getByTestId("listing-photo-history")).not.toHaveTextContent(SNAPSHOT_1);
    await waitFor(() => expect(screen.getByTestId("listing-photo-status")).toHaveTextContent("拒用"));
    expect(screen.getByTestId("listing-photo-history")).toHaveTextContent(CORRECTION_1);

    fireEvent.click(screen.getByTestId(`listing-row-${LISTING_3}`));
    await waitFor(() => expect(screen.getByTestId("listing-photo-unavailable")).toHaveTextContent("目前無法存取"));
    expect(screen.getByTestId("listing-photo-status")).toHaveTextContent("尚未取得");
    expect(screen.queryByTestId("listing-value-history")).toBeNull();
  });

  it("discards an answer that arrives after another listing was selected", async () => {
    let answerFirst: (value: ListingHistoryResult<ListingHistory>) => void = () => undefined;
    const second = makeHistory(makeState({ listingId: LISTING_2, status: "NO_PHOTO", label: "無圖", photos: [] }));
    const reader: ListingHistoryReader = {
      read: vi.fn((id: string) => id === LISTING_1
        ? new Promise<ListingHistoryResult<ListingHistory>>((resolve) => { answerFirst = resolve; })
        : Promise.resolve<ListingHistoryResult<ListingHistory>>({ ok: true, value: second })),
      photo: vi.fn(),
    };
    renderPanel([makeListing(LISTING_1, "一號"), makeListing(LISTING_2, "二號")], reader);
    fireEvent.click(screen.getByTestId(`listing-row-${LISTING_2}`));
    await waitFor(() => expect(screen.getByTestId("listing-photo-status")).toHaveTextContent("無圖"));

    answerFirst({ ok: true, value: makeHistory(makeState()) });
    await Promise.resolve();

    expect(screen.getByTestId("listing-photo-status")).toHaveTextContent("無圖");
    expect(screen.getByTestId("listing-photo-history")).toHaveAttribute("data-photo-state", "ready");
  });

  it("withdraws shown photos when a refreshed read is refused and lets the user retry", async () => {
    const { revokeObjectURL } = stubObjectUrls();
    const allowed = makeReader({ [LISTING_1]: { ok: true, value: makeHistory(makeState()) } },
      vi.fn(async () => ({ ok: true, value: new Blob(["photo"]) })));
    const view = renderPanel([makeListing(LISTING_1, "一號")], allowed);
    expect(await screen.findByTestId("listing-photo-image")).toHaveAttribute("src", "blob:photo-1");

    const refused = makeReader({});
    view.refresh(refused);

    await waitFor(() => expect(screen.getByTestId("listing-photo-unavailable")).toHaveTextContent("HTTP 404"));
    expect(screen.queryByTestId("listing-photo-image")).toBeNull();
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:photo-1");
    fireEvent.click(screen.getByRole("button", { name: "重新讀取" }));
    await waitFor(() => expect(refused.read).toHaveBeenCalledTimes(2));
  });

  it("shows published field changes, a manual correction and masked values", async () => {
    renderPanel([makeListing(LISTING_1, "一號")], makeReader({ [LISTING_1]: { ok: true, value: makeHistory(makeState(), [
      { version: { ...revisionVersion, revisionNo: null, listingRevisionId: null, auditEventId: "AUD-INTAKE-1" },
        recordedAt: "2026-12-01T00:00:00+00:00", changeKind: "CREATED", unavailableReason: "VERSION_VALUES_UNAVAILABLE", changes: [] },
      { version: revisionVersion, recordedAt: "2026-12-02T00:00:00+00:00", changeKind: "CONTENT_CHANGED", unavailableReason: null,
        changes: [
          { field: "rent", before: 58000, after: 61000, correctionRef: CORRECTION_1, masked: false },
          { field: "listingStatus", before: "active", after: "removed", correctionRef: null, masked: false },
          { field: "address", before: null, after: null, correctionRef: null, masked: true },
        ] },
    ]) } }));

    const created = await screen.findByTestId("listing-value-history-item-0");
    expect(created).toHaveTextContent("建立物件");
    expect(created).toHaveTextContent("稽核 AUD-INTAKE-1");
    expect(created).toHaveTextContent("無法核對");
    const changed = screen.getByTestId("listing-value-history-item-1");
    expect(changed).toHaveTextContent("租金：NT$ 58,000 → NT$ 61,000");
    expect(changed).toHaveTextContent(`人工更正 ${CORRECTION_1}`);
    expect(changed).toHaveTextContent("來源上下架狀態：上架 → 下架");
    expect(changed).toHaveTextContent("地址：權限不足，未顯示");
  });
});

describe("Listing photo images", () => {
  const second = { objectUri: "s3://intake-snapshots/photo-b.jpg", contentSha256: SHA_B, disposition: "USABLE" as const, reason: null };

  it("loads the first usable photo, the others on request, and reports a failed one", async () => {
    stubObjectUrls();
    const loadPhoto = vi.fn(async (sha: string) => sha === SHA_A ? { ok: true as const, value: new Blob(["a"]) }
      : { ok: false as const, denied: false, message: "照片讀取失敗（HTTP 502）" });
    const state = makeState({ photos: [...makeState().photos, second] });
    render(<ListingPhotoHistory current={state} history={[state]} listingId={LISTING_1} loadPhoto={loadPhoto} />);

    expect(await screen.findByTestId("listing-photo-image")).toHaveAttribute("src", "blob:photo-1");
    expect(loadPhoto).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "顯示照片" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("HTTP 502");
    expect(screen.getByRole("button", { name: "重新讀取照片" })).toBeEnabled();

    fireEvent.error(screen.getByTestId("listing-photo-image"));
    expect(screen.queryByTestId("listing-photo-image")).toBeNull();
    expect(screen.getByText("照片內容無法顯示。")).toBeInTheDocument();
  });

  it.each([
    ["a rejected status", makeState({ status: "REJECTED", label: "拒用", reason: "WATERMARKED" })],
    ["a masked source", makeState({ photos: [{ ...second, objectUri: null }] })],
    ["a rejected photo", makeState({ photos: [{ ...second, disposition: "REJECTED" }] })],
  ])("never requests image bytes for %s", (_name, state) => {
    const loadPhoto = vi.fn();
    render(<ListingPhotoHistory current={state} history={[state]} listingId={LISTING_1} loadPhoto={loadPhoto} />);
    expect(loadPhoto).not.toHaveBeenCalled();
    expect(screen.queryByRole("button")).toBeNull();
  });
});

describe("createListingHistoryReader", () => {
  const bytes = new TextEncoder().encode("synthetic photo bytes");
  const headers = { "content-type": "image/jpeg", "x-content-type-options": "nosniff" };
  const digest = async () => Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)))
    .map((value) => value.toString(16).padStart(2, "0")).join("");
  const reader = (transport: typeof fetch, current = async () => true) =>
    createListingHistoryReader({ "x-role": "recorded" }, () => current, transport);

  it("reads the selected listing's history and refuses another listing's answer", async () => {
    const own = makeHistory(makeState());
    const transport = vi.fn(async () => new Response(JSON.stringify(own))) as unknown as typeof fetch;
    expect(await reader(transport).read(LISTING_1)).toEqual({ ok: true, value: own });
    expect(vi.mocked(transport).mock.calls[0][0]).toBe(`/api/v1/operator/network-listings/listings/${LISTING_1}/history`);
    expect(await reader(transport).read(LISTING_2)).toMatchObject({ ok: false, denied: false });
  });

  it("returns only bytes that match the recorded digest and an image type", async () => {
    const sha = await digest();
    const answer = (init: ResponseInit) => vi.fn(async () => new Response(bytes, init)) as unknown as typeof fetch;
    const accepted = await reader(answer({ headers })).photo(LISTING_1, sha);
    expect(accepted.ok && accepted.value.type).toBe("image/jpeg");
    expect(await reader(answer({ headers })).photo(LISTING_1, SHA_A)).toMatchObject({ ok: false, denied: false });
    expect(await reader(answer({ headers: { ...headers, "content-type": "text/html" } })).photo(LISTING_1, sha)).toMatchObject({ ok: false });
    expect(await reader(answer({ status: 404 })).photo(LISTING_1, sha)).toMatchObject({ ok: false, denied: true });
  });

  it("discards an answer once the session that asked for it is gone", async () => {
    let live = true;
    const transport = vi.fn(async () => { live = false; return new Response(JSON.stringify(makeHistory(makeState()))); }) as unknown as typeof fetch;
    expect(await reader(transport, async () => live).read(LISTING_1)).toEqual({ ok: false, superseded: true });
  });

  it("forwards AbortSignal on read and photo requests without aborting valid calls", async () => {
    const sha = await digest();
    const own = makeHistory(makeState());
    const controller = new AbortController();
    const transport = vi.fn(async (url: RequestInfo | URL) => String(url).endsWith("/history")
      ? new Response(JSON.stringify(own))
      : new Response(bytes, { headers })) as unknown as typeof fetch;

    expect(await reader(transport).read(LISTING_1, { signal: controller.signal })).toEqual({ ok: true, value: own });
    expect(vi.mocked(transport).mock.calls[0][1]?.signal).toBe(controller.signal);
    expect(controller.signal.aborted).toBe(false);

    const photoResult = await reader(transport).photo(LISTING_1, sha, { signal: controller.signal });
    expect(photoResult.ok && photoResult.value.type).toBe("image/jpeg");
    expect(vi.mocked(transport).mock.calls[1][1]?.signal).toBe(controller.signal);
    expect(controller.signal.aborted).toBe(false);
  });

  it("skips transport when signal is already aborted or aborted during guard check", async () => {
    const preAborted = new AbortController();
    preAborted.abort();
    const transport = vi.fn() as unknown as typeof fetch;
    expect(await reader(transport).read(LISTING_1, { signal: preAborted.signal })).toEqual({ ok: false, superseded: true });
    expect(transport).not.toHaveBeenCalled();

    const duringGuard = new AbortController();
    const guard = async () => { duringGuard.abort(); return true; };
    expect(await reader(transport, guard).read(LISTING_1, { signal: duringGuard.signal })).toEqual({ ok: false, superseded: true });
    expect(transport).not.toHaveBeenCalled();
  });

  it("treats an in-flight AbortError as superseded rather than a display error", async () => {
    const controller = new AbortController();
    const transport = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
      controller.abort();
      expect(init?.signal?.aborted).toBe(true);
      throw new DOMException("aborted", "AbortError");
    }) as unknown as typeof fetch;
    expect(await reader(transport).read(LISTING_1, { signal: controller.signal })).toEqual({ ok: false, superseded: true });
  });
});

describe("ListingHistoryDetail cancellation signals", () => {
  it("aborts superseded history requests when switching listings rapidly and keeps the active request alive", async () => {
    const signals: Record<string, AbortSignal | undefined> = {};
    const resolvers: Record<string, (value: ListingHistoryResult<ListingHistory>) => void> = {};
    const reader: ListingHistoryReader = {
      read: vi.fn((id: string, options?: { signal?: AbortSignal }) => {
        signals[id] = options?.signal;
        return new Promise<ListingHistoryResult<ListingHistory>>((resolve) => {
          resolvers[id] = resolve;
        });
      }),
      photo: vi.fn(),
    };

    const listings = [LISTING_1, LISTING_2, LISTING_3].map((id, i) => makeListing(id, `測試路 ${i + 1} 號`));
    renderPanel(listings, reader);

    expect(signals[LISTING_1]?.aborted).toBe(false);
    fireEvent.click(screen.getByTestId(`listing-row-${LISTING_2}`));
    expect(signals[LISTING_1]?.aborted).toBe(true);
    expect(signals[LISTING_2]?.aborted).toBe(false);

    fireEvent.click(screen.getByTestId(`listing-row-${LISTING_3}`));
    expect(signals[LISTING_2]?.aborted).toBe(true);
    expect(signals[LISTING_3]?.aborted).toBe(false);

    resolvers[LISTING_3]({
      ok: true,
      value: makeHistory(makeState({ listingId: LISTING_3, status: "NO_PHOTO", label: "無圖", photos: [] })),
    });
    await waitFor(() => expect(screen.getByTestId("listing-photo-status")).toHaveTextContent("無圖"));
    expect(signals[LISTING_3]?.aborted).toBe(false);

    // Late answer from an aborted listing cannot overwrite the active listing.
    resolvers[LISTING_1]({
      ok: true,
      value: makeHistory(makeState({ listingId: LISTING_1, status: "HAS_PHOTO", label: "有圖" })),
    });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
    expect(screen.getByTestId("listing-photo-status")).toHaveTextContent("無圖");
  });

  it("retries with a fresh request and keeps the answer of the replaced one out", async () => {
    const calls: Array<{ signal?: AbortSignal; answer: (value: ListingHistoryResult<ListingHistory>) => void }> = [];
    const reader: ListingHistoryReader = {
      read: vi.fn((_id: string, options?: { signal?: AbortSignal }) =>
        new Promise<ListingHistoryResult<ListingHistory>>((answer) => { calls.push({ signal: options?.signal, answer }); })),
      photo: vi.fn(),
    };
    const answerOf = (listingId: string, label: string) => ({
      ok: true as const,
      value: makeHistory(makeState({ listingId, status: "NO_PHOTO", label, photos: [] })),
    });
    renderPanel([makeListing(LISTING_1, "一號"), makeListing(LISTING_2, "二號")], reader);
    calls[0].answer({ ok: false, denied: false, message: "照片與更新歷程讀取失敗" });
    fireEvent.click(await screen.findByRole("button", { name: "重新讀取" }));

    expect(calls).toHaveLength(2);
    expect(calls[0].signal?.aborted).toBe(true);
    expect(calls[1].signal?.aborted).toBe(false);

    // Leaving and coming back replaces the retry; only the last request counts.
    fireEvent.click(screen.getByTestId(`listing-row-${LISTING_2}`));
    fireEvent.click(screen.getByTestId(`listing-row-${LISTING_1}`));
    expect(calls.map((call) => call.signal?.aborted)).toEqual([true, true, true, false]);
    calls[3].answer(answerOf(LISTING_1, "最新回應"));
    await waitFor(() => expect(screen.getByTestId("listing-photo-status")).toHaveTextContent("最新回應"));
    calls[1].answer(answerOf(LISTING_1, "過期回應"));
    calls[2].answer(answerOf(LISTING_2, "過期回應"));
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
    expect(screen.getByTestId("listing-photo-status")).toHaveTextContent("最新回應");
  });

  it("aborts the previous reader's request when the reader identity refreshes", () => {
    const signals: Array<AbortSignal | undefined> = [];
    const makePendingReader = (): ListingHistoryReader => ({
      read: vi.fn((_id: string, options?: { signal?: AbortSignal }) => {
        signals.push(options?.signal);
        return new Promise<ListingHistoryResult<ListingHistory>>(() => undefined);
      }),
      photo: vi.fn(),
    });
    const first = makePendingReader();
    const second = makePendingReader();
    const view = renderPanel([makeListing(LISTING_1, "一號")], first);
    expect(signals).toHaveLength(1);
    expect(signals[0]?.aborted).toBe(false);

    view.refresh(second);
    expect(signals).toHaveLength(2);
    expect(signals[0]?.aborted).toBe(true);
    expect(signals[1]?.aborted).toBe(false);
  });

  it("aborts in-flight history and photo requests on unmount", async () => {
    let historySignal: AbortSignal | undefined;
    let photoSignal: AbortSignal | undefined;
    const pendingReader: ListingHistoryReader = {
      read: vi.fn((_id: string, options?: { signal?: AbortSignal }) => {
        historySignal = options?.signal;
        return new Promise<ListingHistoryResult<ListingHistory>>(() => undefined);
      }),
      photo: vi.fn(),
    };
    const firstView = render(
      <ListingRadarPanel
        activeRoleId="expansion-manager"
        historyReader={pendingReader}
        listings={[makeListing(LISTING_1, "一號")]}
        rows={buildNetworkFindAreasViewModel({ heatZones: [], candidates: [], listings: [makeListing(LISTING_1, "一號")] }).listingRadar}
        sources={[]}
      />,
    );
    expect(historySignal?.aborted).toBe(false);
    firstView.unmount();
    expect(historySignal?.aborted).toBe(true);

    const loadPhoto = vi.fn((_sha: string, options?: { signal?: AbortSignal }) => {
      photoSignal = options?.signal;
      return new Promise<ListingHistoryResult<Blob>>(() => undefined);
    });
    const state = makeState();
    const secondView = render(
      <ListingPhotoHistory current={state} history={[state]} listingId={LISTING_1} loadPhoto={loadPhoto} />,
    );
    await waitFor(() => expect(loadPhoto).toHaveBeenCalledTimes(1));
    expect(photoSignal?.aborted).toBe(false);
    secondView.unmount();
    expect(photoSignal?.aborted).toBe(true);
  });
});
