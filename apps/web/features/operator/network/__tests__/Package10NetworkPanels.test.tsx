import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import type { ComponentProps } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CandidatePanel } from "../CandidatePanel";
import { ComparePanel } from "../ComparePanel";
import { NetworkShell } from "../NetworkShell";
import { ListingRadarPanel } from "../ListingRadarPanel";
import { RebalancePanel } from "../RebalancePanel";
import { SiteScorePanel } from "../SiteScorePanel";
import { NetworkFindAreasWorkspace } from "../../NetworkFindAreasWorkspace";
import { NETWORK_TAB_IDS } from "../networkUrlState";
import type { RebalanceQueueRow } from "../../networkFindAreasViewModel";

vi.mock("../HeatZoneMap", () => ({ HeatZoneMap: () => <div data-testid="heat-zone-map-stub" /> }));
const navigation = vi.hoisted(() => ({ push: vi.fn(), search: "ws=network" }));
vi.mock("next/navigation", () => ({
  usePathname: () => "/operator",
  useRouter: () => ({ push: navigation.push }),
  useSearchParams: () => new URLSearchParams(navigation.search),
}));
import type {
  NetworkScoringCompare,
  ScoreCard,
  ScoringCandidate,
} from "../networkScoringTypes";

afterEach(cleanup);

const gateChecks = [
  { key: "address", label: "地址", state: "ok" as const, note: "已正規化" },
  { key: "geocode", label: "Geocode", state: "ok" as const, note: "0.94" },
];

const candidates: ScoringCandidate[] = [
  {
    id: "CS-1001",
    listingId: "L-2024",
    heatZoneId: "HZ-01",
    title: "信義松仁候選點",
    zoneLabel: "信義松仁 86",
    address: "信義區松仁路 9X 號 1F",
    modelVersion: "SiteScore v2.3",
    datasetSnapshotId: "FS-20260704-0600",
    stage: "scored",
    gate: {
      state: "ready",
      passed: true,
      missing: [],
      otherMissing: [],
      blockNote: "",
      checks: gateChecks,
      okCount: 2,
      totalCount: 2,
    },
    scored: true,
    score: 82,
    recommendation: "GO",
    inCompare: true,
  },
  {
    id: "CS-1003",
    listingId: "L-2026",
    heatZoneId: "HZ-05",
    title: "中壢中原候選點",
    zoneLabel: "中壢中原 69",
    address: "中壢區中北路 XX 號 1F",
    modelVersion: "SiteScore v2.3",
    datasetSnapshotId: "FS-20260704-0600",
    stage: "needdata",
    gate: {
      state: "blocked",
      passed: false,
      missing: ["地址人工確認"],
      otherMissing: [],
      blockNote: "地址信心不足",
      checks: [
        gateChecks[0],
        { key: "geocode", label: "Geocode", state: "fail", note: "0.61" },
      ],
      okCount: 1,
      totalCount: 2,
    },
    scored: false,
    score: null,
    recommendation: null,
    inCompare: false,
  },
];

const scorecards: ScoreCard[] = [
  {
    id: "CS-1001",
    title: "信義松仁候選點",
    zoneLabel: "信義松仁 86",
    heatZoneId: "HZ-01",
    score: 82,
    recommendation: "GO",
    modelVersion: "SiteScore v2.3",
    datasetSnapshotId: "FS-20260704-0600",
    generatedAt: "今日 06:10",
    confidence: "中高",
    payback: "22 個月",
    revenuePath: { m1: 182, m3: 268, m6: 342, m12: 428 },
    band: { p10: "NT$356K", p50: "NT$428K", p90: "NT$512K" },
    subScores: { rentReasonableness: "合理", cannibalization: "低" },
    capex: "NT$1.6M",
    rentAssumption: "NT$58,000",
    drivers: ["夜間人流"],
    reasons: ["住宅與商辦混合"],
    risks: ["週末停車不易"],
    conditions: [],
    conditionTitle: "",
  },
  {
    id: "CS-1002",
    title: "板橋府中候選點",
    zoneLabel: "板橋府中 78",
    heatZoneId: "HZ-02",
    score: 76,
    recommendation: "WAIT",
    modelVersion: "SiteScore v2.3",
    datasetSnapshotId: "FS-20260703-0600",
    generatedAt: "昨日 16:42",
    confidence: "中",
    payback: "27 個月",
    revenuePath: { m1: 142, m3: 221, m6: 289, m12: 372 },
    band: { p10: "NT$308K", p50: "NT$372K", p90: "NT$431K" },
    subScores: { rentReasonableness: "偏高", cannibalization: "中" },
    capex: "NT$1.8M",
    rentAssumption: "NT$52,000",
    drivers: ["捷運通勤人流"],
    reasons: ["距捷運出口 80m"],
    risks: ["站前施工"],
    conditions: ["站前施工影響需於 Q4 前複評"],
    conditionTitle: "WAIT 通過條件",
  },
];

const compare: NetworkScoringCompare = {
  columns: [
    { id: "CS-1001", title: "信義松仁", priority: "#1", recommendation: "GO", score: 82, isBest: true },
    { id: "CS-1002", title: "板橋府中", priority: "#2", recommendation: "WAIT", score: 76, isBest: false },
  ],
  metrics: [
    {
      key: "score",
      label: "SiteScore",
      values: [
        { id: "CS-1001", text: "82 GO", isBest: true },
        { id: "CS-1002", text: "76 WAIT", isBest: false },
      ],
    },
  ],
  recommendation: {
    primary: {
      id: "CS-1001",
      title: "信義松仁",
      recommendation: "GO",
      score: 82,
      text: "優先送審",
      why: ["回本期最短"],
    },
    alternate: {
      id: "CS-1002",
      title: "板橋府中",
      recommendation: "WAIT",
      score: 76,
      text: "條件式備選",
    },
    avoid: null,
    priorityList: [
      { priority: "#1", id: "CS-1001", title: "信義松仁", score: 82, recommendation: "GO" },
      { priority: "#2", id: "CS-1002", title: "板橋府中", score: 76, recommendation: "WAIT" },
    ],
  },
  empty: false,
};

describe("Package 10 Network non-intake panels", () => {
  it("renders the dense bilingual shell and preserves machine-readable step states", () => {
    const onTabChange = vi.fn();
    render(
      <NetworkShell
        activeTab={1}
        onTabChange={onTabChange}
        steps={[
          { id: "find", label: "找區域", state: "completed", tabIndex: 0, summary: "區域已選定" },
          { id: "radar", label: "物件雷達", state: "current", tabIndex: 1, entityId: "L-2024", summary: "確認物件" },
          { id: "candidate", label: "候選點", state: "blocked", tabIndex: 2, summary: "需補地址" },
        ]}
        tabs={["找區域 / Find Areas", "物件雷達 / Listing Radar", "候選點 / Candidates"]}
      >
        <div>active panel</div>
      </NetworkShell>,
    );

    expect(screen.getByTestId("network-tab-1")).toHaveTextContent("物件雷達Listing Radar");
    expect(screen.getByTestId("network-step-find")).toHaveTextContent("completed");
    expect(screen.getByTestId("network-step-candidate")).toHaveTextContent("blocked");
    expect(screen.getByRole("status")).toHaveTextContent("需補地址");
    fireEvent.click(screen.getByTestId("network-step-find"));
    expect(onTabChange).toHaveBeenCalledWith(0);
  });

  it("renders the Candidate pipeline, data gate and existing score callbacks", () => {
    const onToggleCompare = vi.fn();
    render(
      <CandidatePanel
        candidates={candidates}
        fallbackRows={[]}
        onScore={vi.fn()}
        onScoreAll={vi.fn()}
        onToggleCompare={onToggleCompare}
      />,
    );

    const board = screen.getByTestId("network-candidate-table");
    expect(within(board).getByTestId("candidate-row-CS-1001")).toHaveTextContent("SiteScore GO 82");
    expect(within(board).getByTestId("candidate-gate-block-CS-1003")).toHaveTextContent("缺資料");
    fireEvent.click(screen.getByTestId("candidate-compare-CS-1001"));
    expect(onToggleCompare).toHaveBeenCalledWith("CS-1001");
  });

  it("scopes the board, counts, selection and batch run to one HeatZone", () => {
    const onScoreAll = vi.fn();
    const onClearZoneScope = vi.fn();
    const readyInZone: ScoringCandidate = {
      ...candidates[0],
      id: "CS-1004",
      recommendation: null,
      score: null,
      scored: false,
    };
    const { rerender } = render(
      <CandidatePanel
        candidates={[candidates[1], ...candidates, readyInZone]}
        fallbackRows={[]}
        onClearZoneScope={onClearZoneScope}
        onScoreAll={onScoreAll}
        zoneScope={{ id: "HZ-01", label: "信義松仁生活圈" }}
      />,
    );

    const board = screen.getByTestId("network-candidate-table");
    expect(within(board).getByTestId("candidate-row-CS-1001")).toBeInTheDocument();
    expect(within(board).getByTestId("candidate-row-CS-1004")).toBeInTheDocument();
    expect(within(board).queryByTestId("candidate-row-CS-1003")).toBeNull();
    // HZ-05's blocked candidate leads the input but must not be preselected.
    expect(screen.getByTestId("candidate-row-CS-1001")).toHaveAttribute("data-active", "true");
    expect(screen.getByTestId("candidate-zone-scope")).toHaveTextContent("本區：信義松仁生活圈（2）");
    expect(screen.getByRole("button", { name: /^缺資料/ })).toHaveTextContent("0");
    fireEvent.click(screen.getByTestId("candidate-score-all"));
    expect(onScoreAll).toHaveBeenCalledWith(["CS-1004"]);
    fireEvent.click(screen.getByTestId("candidate-zone-scope-clear"));
    expect(onClearZoneScope).toHaveBeenCalledTimes(1);

    rerender(
      <CandidatePanel
        candidates={candidates}
        fallbackRows={[]}
        onClearZoneScope={onClearZoneScope}
        onScoreAll={onScoreAll}
        zoneScope={{ id: "HZ-09", label: "空白區" }}
      />,
    );
    expect(screen.queryByTestId("network-candidate-table")).toBeNull();
    expect(screen.getByTestId("candidate-empty")).toHaveTextContent("空白區 尚無候選點。");
    expect(screen.getByTestId("candidate-score-all")).toBeDisabled();
  });

  it("renders the single SiteScore report and a dense batch table from the same API model", () => {
    render(
      <SiteScorePanel
        candidates={candidates}
        fallbackRows={[]}
        modelVersion="SiteScore v2.3"
        onRescore={vi.fn()}
        scorecards={scorecards}
      />,
    );

    expect(screen.getByTestId("sitescore-card-CS-1001")).toHaveTextContent("FS-20260704-0600");
    expect(screen.getByTestId("sitescore-conditions-CS-1002")).toHaveTextContent("站前施工");
    fireEvent.click(screen.getByRole("button", { name: "批次評分" }));
    expect(screen.getByTestId("sitescore-batch-table")).toHaveTextContent("82");
    expect(screen.getByTestId("sitescore-batch-table")).toHaveTextContent("76");
    const scroller = screen.getByRole("region", { name: /批次評分表/ });
    expect(scroller).toHaveAttribute("tabindex", "0");
    expect(scroller).toContainElement(screen.getByTestId("sitescore-batch-table"));
  });

  it("keeps comparison evidence and recommendation priority in one dense workspace", () => {
    render(<ComparePanel compare={compare} fallback={{ columns: [], metrics: [] }} />);

    expect(screen.getByTestId("network-compare-table")).toHaveTextContent("82 GO");
    expect(screen.getByTestId("compare-primary")).toHaveTextContent("回本期最短");
    expect(screen.getByLabelText("Candidate priority")).toHaveTextContent("#1信義松仁82");
  });

  it("names both comparison scrollers and lets the keyboard reach them", () => {
    const scoring = render(<ComparePanel compare={compare} fallback={{ columns: [], metrics: [] }} />);
    const candidateScroller = screen.getByRole("region", { name: /候選點比較表/ });
    expect(candidateScroller).toHaveAttribute("tabindex", "0");
    expect(candidateScroller).toContainElement(screen.getByTestId("network-compare-table"));
    scoring.unmount();

    render(<ComparePanel compare={null} fallback={{
      columns: [{ zoneId: "HZ-01", label: "信義松仁", rank: 1 }],
      metrics: [{ key: "score", label: "分數", values: [{ zoneId: "HZ-01", label: "86", isLeader: true }] }],
    } as unknown as ComponentProps<typeof ComparePanel>["fallback"]} />);
    const zoneScroller = screen.getByRole("region", { name: /熱區比較表/ });
    expect(zoneScroller).toHaveAttribute("tabindex", "0");
    expect(zoneScroller).toContainElement(screen.getByTestId("network-compare-table"));
  });

  it("exposes rebalance lights, the current step and the trend without relying on colour", () => {
    const row: RebalanceQueueRow = {
      id: "RB-801", storeId: "RB-801", storeName: "南港三重店", status: "avmready", statusLabel: "AVM Ready",
      summary: "低效門市重配", tone: "watch", netPlanScenarios: [], lightHistory: ["G", "A", "R"], trend: [62, 40, 18],
    };
    const callbacks = { onCompleteAvm: vi.fn(), onRequestAvm: vi.fn(), onSelectScenario: vi.fn(), onSolveNetPlan: vi.fn(), onSubmitReview: vi.fn() };
    const view = render(<RebalancePanel {...callbacks} rows={[row]} />);

    expect(within(screen.getByTestId("rebalance-card-RB-801")).getByLabelText("近 8 週四燈（左舊右新）：綠燈、黃燈、紅燈"))
      .toHaveAttribute("role", "img");
    expect(screen.getByRole("img", { name: "90 天營收趨勢，相對高度由舊到新：62、40、18" })).toBeInTheDocument();
    const steps = within(screen.getByRole("list", { name: "重配流程" })).getAllByRole("listitem");
    expect(steps).toHaveLength(5);
    expect(steps.filter((step) => step.getAttribute("aria-current") === "step")).toHaveLength(1);
    const current = steps.findIndex((step) => step.getAttribute("aria-current") === "step");
    expect(steps.map((step) => step.textContent!.includes("已完成"))).toEqual(steps.map((_, index) => index < current));

    view.rerender(<RebalancePanel {...callbacks} rows={[{ ...row, lightHistory: undefined, trend: undefined }]} />);
    expect(screen.getByLabelText("近 8 週四燈（左舊右新）：未提供")).toHaveAttribute("role", "img");
    expect(screen.getByRole("img", { name: "90 天營收趨勢：未提供" })).toBeInTheDocument();
  });

  it.each([
    ["loading", "true", () => new Promise<Response>(() => undefined)],
    ["error", "true", async () => Response.json({ detail: "unavailable" }, { status: 503 })],
    ["ready", "false", async () => Response.json({ detail: "unavailable" }, { status: 503 })],
  ] as const)("keeps one page h1 while a gated Network tab is %s", async (state, productionMode, transport) => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", productionMode);
    vi.stubGlobal("fetch", vi.fn(transport));
    try {
      for (const [tab, panel] of [["areas", "network-panel-find-areas"], ["candidates", "network-panel-candidates"],
        ["score", "network-panel-sitescore"], ["compare", "network-panel-compare"], ["review", "network-panel-review"],
        ["rebalance", "network-panel-rebalance"], ["composition", "heatzone-merge-split-panel"]] as const) {
        navigation.search = `ws=network&tab=${tab}`;
        window.history.replaceState(null, "", `/operator?${navigation.search}`);
        const view = render(<NetworkFindAreasWorkspace activeRoleId="expansion-manager" allowedTabIds={[...NETWORK_TAB_IDS]} />);
        if (state === "ready") {
          expect(await screen.findByTestId(panel)).toBeInTheDocument();
          expect(screen.queryByTestId("operator-data-unavailable")).toBeNull();
        } else {
          await waitFor(() => expect(screen.getByTestId("operator-data-unavailable")).toHaveAttribute("data-status", state));
          expect(within(screen.getByTestId("operator-data-unavailable")).getByRole("heading", { level: 3 })).toBeInTheDocument();
        }
        expect(screen.getAllByRole("heading", { level: 1 }).map((heading) => heading.textContent), tab).toEqual(["展店與店網"]);
        view.unmount();
      }
    } finally {
      vi.unstubAllEnvs();
      vi.unstubAllGlobals();
    }
  });

  it("uses the Package 10 review button colours and readable score and AVM text", () => {
    const css = readFileSync(resolve(process.cwd(), "features/operator/networkFindAreas.module.css"), "utf8");
    for (const [name, background, color, border] of [
      ["btnReturn", "#ffffff", "#3a4362", "#d6dce8"],
      ["btnReject", "#ffffff", "#b3261e", "#e7b7b2"],
    ]) {
      expect(css.match(new RegExp(`^\\.${name} \\{`, "gm"))).toHaveLength(1);
      expect(css).toMatch(new RegExp(`\\.${name} \\{\\s*background: ${background};\\s*color: ${color};\\s*border: 1px solid ${border};`));
    }
    // The AVM block only renders after a valuation; its captions sit on #e9f6f8.
    expect(css).not.toContain("#4a7c86");
    expect(css).toMatch(/\.rebalanceAvmHeader span:first-child \{[^}]*color: #135e6b;/);
    const areas = readFileSync(resolve(process.cwd(), "features/operator/network/findAreasPanel.module.css"), "utf8");
    expect(areas).toMatch(/\.bigScore\[data-tier="high"\] \{\s*color: #0b6774;/);
  });

  it("locks the canonical desktop, tablet and mobile layout breakpoints", () => {
    const css = readFileSync(
      resolve(process.cwd(), "features/operator/networkFindAreas.module.css"),
      "utf8",
    );

    expect(css).toContain("@media (min-width: 1160px)");
    expect(css).toContain("@media (min-width: 760px) and (max-width: 1159px)");
    expect(css).toContain("@media (max-width: 759px)");
    expect(css).toContain("grid-template-columns: 180px minmax(0, 1fr) 348px");
    expect(css).toContain("grid-template-columns: 250px minmax(0, 1fr)");
    expect(css).toContain("grid-template-columns: minmax(0, 1fr) 348px");
  });

  it("renders ListingRadarPanel listingsReadFailure gate at h3 so the page keeps a single h1", () => {
    const view = render(
      <ListingRadarPanel
        activeRoleId="expansion-manager"
        listings={[]}
        listingsReadFailure={{ kind: "server", httpStatus: 503, technicalDetail: "synthetic 503" }}
        rows={[]}
        sources={[]}
      />,
    );
    const gate = screen.getByTestId("operator-data-unavailable");
    expect(gate.querySelector("h1")).toBeNull();
    expect(gate.querySelector("h3")).toBeInTheDocument();
    view.unmount();
  });

  it("uses readable Gantt emptyClassText colour and responsive HeatZone merge-split classes", () => {
    const ganttCss = readFileSync(
      resolve(process.cwd(), "features/operator/network/planGanttChart.module.css"),
      "utf8",
    );
    expect(ganttCss).toMatch(/\.emptyClassText \{[^}]*color: #475569;/);
    expect(ganttCss).not.toMatch(/\.emptyClassText \{[^}]*#94a3b8/);

    const css = readFileSync(
      resolve(process.cwd(), "features/operator/networkFindAreas.module.css"),
      "utf8",
    );
    expect(css).toMatch(/\.mergeSplitLayout \{\s*display: grid;\s*grid-template-columns: 320px minmax\(0, 1fr\);/);
    expect(css).toMatch(/\.mergeSplitDetailActions \{[^}]*flex-wrap: wrap;/);
    const mobileBlock = css.slice(css.indexOf("@media (max-width: 759px)"));
    expect(mobileBlock).toMatch(/\.mergeSplitLayout \{\s*grid-template-columns: minmax\(0, 1fr\);/);
    expect(mobileBlock).toMatch(/\.mergeSplitMetricsGrid \{\s*grid-template-columns: repeat\(2, minmax\(0, 1fr\)\);/);
    expect(mobileBlock).toMatch(/\.mergeSplitDetailsGrid \{\s*grid-template-columns: minmax\(0, 1fr\);/);
  });

  it("keeps one base rule per stepper part and readable step marks", () => {
    const css = readFileSync(resolve(process.cwd(), "features/operator/networkFindAreas.module.css"), "utf8");
    expect(css.match(/^\.expansionStepper \{/gm)).toHaveLength(1);
    expect(css.match(/^\.expansionStepIndex \{/gm)).toHaveLength(1);
    for (const state of ["completed", "current"]) {
      expect(css).toMatch(new RegExp(`data-state="${state}"\\] \\.expansionStepIndex \\{[^}]*color: #ffffff;`));
    }
    expect(css).toMatch(/\.sourceCardHead \.toneBadge \{\s*flex: none;\s*white-space: nowrap;/);
  });
});
