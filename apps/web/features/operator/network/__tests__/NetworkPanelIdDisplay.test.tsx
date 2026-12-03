import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { buildNetworkFindAreasViewModel } from "../../networkFindAreasViewModel";
import type { Listing } from "../../types";
import { CandidatePanel } from "../CandidatePanel";
import { ListingRadarPanel } from "../ListingRadarPanel";
import { ReviewPanel } from "../ReviewPanel";
import { SiteScorePanel } from "../SiteScorePanel";
import type { ReviewItem } from "../networkReviewTypes";
import type { ScoreCard, ScoringCandidate } from "../networkScoringTypes";

vi.mock("../intake/AssistedIntakeSection", () => ({ AssistedIntakeSection: () => <div /> }));
afterEach(cleanup);

// Raw machine ids must not be visible operator text. They stay on the same
// element as `title` (hover) and a `data-*` attribute (automation), while the
// testids, selection and callbacks keep using the id exactly as before.
const CANDIDATE_ID = "cs-raw-7f3c2a91";
const BLOCKED_ID = "cs-raw-blocked-04be";
const REVIEW_ID = "rv-raw-5d81e0c2";
const LISTING_ID = "lst-raw-9a0b77e1";

function expectIdHidden(element: HTMLElement, attribute: string, id: string) {
  expect(element).toHaveAttribute(attribute, id);
  expect(element).toHaveAttribute("title", id);
  expect(element).not.toHaveTextContent(id);
}

const gate = { state: "ready" as const, passed: true, missing: [], otherMissing: [], blockNote: "",
  checks: [{ key: "address", label: "地址", state: "ok" as const, note: "已正規化" }], okCount: 1, totalCount: 1 };
const candidates: ScoringCandidate[] = [
  { id: CANDIDATE_ID, listingId: null, heatZoneId: "zone-a", title: "信義松仁候選點", zoneLabel: "信義松仁 86",
    address: "信義區松仁路 9X 號 1F", modelVersion: "SiteScore v2.3", datasetSnapshotId: "snapshot-a", stage: "scored",
    gate, scored: true, score: 82, recommendation: "GO", inCompare: false },
  { id: BLOCKED_ID, listingId: null, heatZoneId: "zone-b", title: "中壢中原候選點", zoneLabel: "中壢中原 69",
    address: "中壢區中北路 XX 號 1F", modelVersion: "SiteScore v2.3", datasetSnapshotId: "snapshot-a", stage: "needdata",
    gate: { ...gate, state: "blocked", passed: false, missing: ["地址人工確認"], okCount: 0 },
    scored: false, score: null, recommendation: null, inCompare: false },
];
const scorecard: ScoreCard = {
  id: CANDIDATE_ID, title: "信義松仁候選點", zoneLabel: "信義松仁 86", heatZoneId: "zone-a", score: 82,
  recommendation: "GO", modelVersion: "SiteScore v2.3", datasetSnapshotId: "snapshot-a", generatedAt: "今日 06:10",
  confidence: "中高", payback: "22 個月", revenuePath: { m1: 182, m3: 268, m6: 342, m12: 428 },
  band: { p10: "NT$356K", p50: "NT$428K", p90: "NT$512K" },
  subScores: { rentReasonableness: "合理", cannibalization: "低" }, capex: "NT$1.6M", rentAssumption: "NT$58,000",
  drivers: ["夜間人流"], reasons: ["住宅與商辦混合"], risks: ["週末停車不易"], conditions: [], conditionTitle: "",
};
const review: ReviewItem = {
  id: REVIEW_ID, candidateId: CANDIDATE_ID, candidateTitle: "信義松仁候選點", zoneLabel: "信義松仁 86",
  recommendation: "GO", score: 82, risk: "", status: "pending", statusLabel: "待審", requestedBy: "展店經理",
  reviewerRole: "展店總監", submittedAt: "今日 09:10", dueAt: null, payback: "22 個月", m12P50: "NT$428K",
  rentReasonableness: "合理", cannibalization: "低", sourceListingId: null, fieldVisit: null, brokerContact: null,
  notes: null, modelVersion: "SiteScore v2.3", datasetSnapshotId: "snapshot-a", compareText: null,
  eventChips: [], history: [], decision: null,
};

describe("network panels keep raw ids out of visible text", () => {
  it("CandidatePanel card and detail show human context with the id in title/data attributes", () => {
    const onToggleCompare = vi.fn();
    render(<CandidatePanel candidates={candidates} fallbackRows={[]} onScore={vi.fn()} onToggleCompare={onToggleCompare} />);

    const card = screen.getByTestId(`candidate-row-${CANDIDATE_ID}`);
    expectIdHidden(card, "data-candidate-id", CANDIDATE_ID);
    expect(card).toHaveTextContent("信義松仁候選點");
    expect(card).toHaveTextContent("候選新址");
    expect(within(screen.getByTestId("network-candidate-table")).queryByText(CANDIDATE_ID)).toBeNull();

    const detail = screen.getByLabelText("資料完整度 Gate detail");
    const detailLine = detail.querySelector<HTMLElement>(`[data-candidate-id="${CANDIDATE_ID}"]`);
    expect(detailLine).not.toBeNull();
    expectIdHidden(detailLine!, "data-candidate-id", CANDIDATE_ID);
    expect(detail).not.toHaveTextContent(CANDIDATE_ID);

    // Callbacks still receive the exact id.
    fireEvent.click(screen.getByTestId(`candidate-compare-${CANDIDATE_ID}`));
    expect(onToggleCompare).toHaveBeenCalledWith(CANDIDATE_ID);
  });

  it("SiteScorePanel picker, report, gate banner and batch table hide the candidate id", () => {
    const onSelectCandidate = vi.fn();
    const { container } = render(<SiteScorePanel candidates={candidates} fallbackRows={[]} modelVersion="SiteScore v2.3"
      onRescore={vi.fn()} onSelectCandidate={onSelectCandidate} scorecards={[scorecard]} />);

    const pick = screen.getByTestId(`sitescore-pick-${CANDIDATE_ID}`);
    expectIdHidden(pick, "data-candidate-id", CANDIDATE_ID);
    expect(pick).toHaveTextContent("信義松仁 86");
    const report = screen.getByTestId(`sitescore-card-${CANDIDATE_ID}`);
    expect(report).not.toHaveTextContent(CANDIDATE_ID);
    expectIdHidden(report.querySelector<HTMLElement>(`[data-candidate-id="${CANDIDATE_ID}"]`)!, "data-candidate-id", CANDIDATE_ID);
    const blocked = screen.getByTestId(`sitescore-blocked-${BLOCKED_ID}`);
    expectIdHidden(blocked, "data-candidate-id", BLOCKED_ID);
    expect(blocked).toHaveTextContent("中壢中原候選點：缺資料");
    expect(screen.getByRole("button", { name: /中壢中原候選點/ })).toHaveAttribute("data-candidate-id", BLOCKED_ID);
    expect(container).not.toHaveTextContent(CANDIDATE_ID);
    expect(container).not.toHaveTextContent(BLOCKED_ID);

    fireEvent.click(pick);
    expect(onSelectCandidate).toHaveBeenCalledWith(CANDIDATE_ID);

    fireEvent.click(screen.getByRole("button", { name: "批次評分" }));
    const table = screen.getByTestId("sitescore-batch-table");
    expect(table).not.toHaveTextContent(CANDIDATE_ID);
    expectIdHidden(table.querySelector<HTMLElement>(`[data-candidate-id="${CANDIDATE_ID}"]`)!, "data-candidate-id", CANDIDATE_ID);
  });

  it("ReviewPanel queue card and detail head hide the review id", () => {
    render(<ReviewPanel reviews={[review]} fallbackRows={[]} canDecide={false} expectedReport={null} />);

    const card = screen.getByTestId(`review-card-${REVIEW_ID}`);
    expectIdHidden(card, "data-review-id", REVIEW_ID);
    expect(card).toHaveTextContent("信義松仁候選點");
    fireEvent.click(card);
    const head = document.querySelector<HTMLElement>(`[data-review-id="${REVIEW_ID}"]:not(button)`);
    expect(head).not.toBeNull();
    expectIdHidden(head!, "data-review-id", REVIEW_ID);
    expect(screen.getByTestId("review-queue")).not.toHaveTextContent(REVIEW_ID);
  });

  it("ListingRadarPanel row and detail hide the listing id", () => {
    const listing: Listing = { id: LISTING_ID, sourceId: "recorded-source", heatZoneId: null, address: "Recorded test location",
      status: "new", rentPerMonth: 30000, areaPing: 25, geocodeConfidence: null, hardRuleFailures: null };
    const view = buildNetworkFindAreasViewModel({ heatZones: [], candidates: [], listings: [listing] });
    render(<ListingRadarPanel activeRoleId="expansion-manager" listings={[listing]} rows={view.listingRadar} sources={[]} />);

    const row = screen.getByTestId(`listing-row-${LISTING_ID}`);
    expectIdHidden(row, "data-listing-id", LISTING_ID);
    const detail = screen.getByLabelText("Listing detail");
    expectIdHidden(detail.querySelector<HTMLElement>(`[data-listing-id="${LISTING_ID}"]`)!, "data-listing-id", LISTING_ID);
    expect(screen.getByTestId("network-listing-table")).not.toHaveTextContent(LISTING_ID);
  });
});
