import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { SiteScorePanel } from "./SiteScorePanel";
import type { ScoreCard } from "./networkScoringTypes";

afterEach(cleanup);

const CANDIDATE_ID = "cand-w13-opaque-id-001";

function baseCard(overrides: Partial<ScoreCard> = {}): ScoreCard {
  return {
    id: CANDIDATE_ID,
    title: "信義測試候選點",
    zoneLabel: "信義區",
    heatZoneId: "hz-xinyi",
    score: null,
    recommendation: "GO",
    modelVersion: "sitescore-prod-v1",
    reportId: "report-w13-001",
    reportVersion: 2,
    sitescoreRunId: "run-w13-001",
    datasetSnapshotId: "snap-w13-001",
    generatedAt: "2026-12-21T00:00:00Z",
    confidence: 0.9,
    confidenceStatus: "measured",
    payback: 24.5,
    revenuePath: {
      m1: { p10: 80000, p50: 100000, p90: 120000 },
      m3: { p10: 100000, p50: 130000, p90: 160000 },
      m6: { p10: 120000, p50: 150000, p90: 180000 },
      m12: { p10: 140000, p50: 170000, p90: 200000 },
    },
    band: { p10: 140000, p50: 170000, p90: 200000 },
    subScores: { rentReasonableness: 0.85, cannibalization: 0.1 },
    capex: "NT$5,546,000",
    rentAssumption: "月租 NT$40,000",
    drivers: ["physical_feasibility_passed", "site_economics_go"],
    reasons: ["physical_feasibility_passed"],
    risks: [],
    conditions: [],
    conditionTitle: "",
    ...overrides,
  };
}

describe("SiteScorePanel W13 readback", () => {
  it("renders v3, feasibility, economics, deterministic scenarios, provenance, and hides raw candidate id", () => {
    const card = baseCard({
      sitescoreV3: {
        documentId: "v3-doc-1",
        manifestId: "mf-w13-v1",
        contractVersion: "1.0.0",
        decision: "GO",
        readiness: "READY",
        availability: "AVAILABLE",
        components: {
          demand_score: 0.85,
          format_score: 0.9,
          ramp_score: 0.8,
          cannibalization_score: 0.1,
          economics_score: 0.9,
          policy_score: 1.0,
        },
        reasons: [],
        sourceMarketContextSha256: "a".repeat(64),
      },
      feasibility: {
        documentId: "feas-doc-1",
        contractVersion: "1.0.0",
        recommendation: "FEASIBLE",
        reasons: [],
        approvedSurveyIds: ["survey-w13-001"],
        bindingRecommendationAllowed: true,
        policyVersion: "physical-feasibility-gate-v3",
        sourceMarketContextId: "ctx-w13-1",
        sourceMarketContextSha256: "a".repeat(64),
      },
      economics: {
        status: "available",
        documentId: "econ-doc-1",
        formatCode: "ODAY_G2",
        formatVersion: "2.0.0-engineering",
        assumptionVersion: "ODAY_G2@2.0.0-engineering:abc123",
        recommendation: "GO",
        reasons: [],
        riskFactors: ["seasonal_sensitivity"],
        metrics: {
          levered_npv: 1250000,
          unlevered_npv: 950000,
          levered_irr: 0.24,
          average_monthly_ebitda: 120000,
          total_initial_cash_outlay: 2900000,
          simple_payback: { payback_months: 24.5, is_censored: false },
        },
        scenarios: {
          optimistic: { levered_npv: 1800000, simple_payback_months: 18.0, is_payback_censored: false },
          pessimistic: { levered_npv: -200000, simple_payback_months: null, is_payback_censored: true },
        },
        monthlySchedule: Array.from({ length: 60 }, (_, idx) => ({ month: idx + 1 })),
      },
      decisionProvenance: {
        manifest_id: "mf-w13-v1",
        market_context_sha256: "a".repeat(64),
        approved_survey_ids: ["survey-w13-001"],
        assumption_version: "ODAY_G2@2.0.0-engineering:abc123",
      },
      missingDataReasons: [],
    });

    const { container } = render(
      <SiteScorePanel candidates={[]} fallbackRows={[]} scorecards={[card]} />
    );

    expect(screen.getByTestId("sitescore-v3-section")).toHaveTextContent("mf-w13-v1");
    expect(screen.getByTestId("sitescore-v3-section")).toHaveTextContent("READY");
    expect(screen.getByTestId("sitescore-feasibility-section")).toHaveTextContent("survey-w13-001");
    expect(screen.getByTestId("sitescore-feasibility-section")).toHaveTextContent("physical-feasibility-gate-v3");
    const econ = screen.getByTestId("sitescore-economics-section");
    expect(econ).toHaveTextContent("60 個月");
    expect(econ).toHaveTextContent("24.5 個月");
    expect(econ).toHaveTextContent("確定性情境");
    expect(econ).toHaveTextContent("觀測窗內未回收（右截尾）");
    expect(econ).toHaveTextContent("seasonal_sensitivity");
    expect(screen.getByTestId("sitescore-provenance-section")).toHaveTextContent("a".repeat(64));
    expect(screen.queryByTestId("sitescore-missing-reasons-section")).toBeNull();
    expect(container).not.toHaveTextContent(CANDIDATE_ID);
  });

  it("puts the reason headings directly under the tab heading level", () => {
    render(<SiteScorePanel candidates={[]} scorecards={[baseCard()]} fallbackRows={[]} />);
    for (const name of ["支持原因", "主要風險"]) {
      expect(screen.getByRole("heading", { level: 3, name })).toBeInTheDocument();
    }
    expect(screen.queryAllByRole("heading", { level: 4 })).toHaveLength(0);
  });

  it("renders per-field missing data reasons and censored base payback cleanly", () => {
    const card = baseCard({
      recommendation: "INVESTIGATE",
      payback: null,
      economics: {
        status: "unavailable",
        errorCode: "MARKET_CONTEXT_MISSING",
        missingFields: ["emgi.site-market-context.v1", "utilities_spec"],
        metrics: {
          simple_payback: { payback_months: null, is_censored: true },
        },
      },
      missingDataReasons: [
        {
          domain: "market_context",
          field: "emgi.site-market-context.v1",
          code: "MARKET_CONTEXT_MISSING",
          reason: "Site market context document was not found.",
        },
        {
          domain: "sitescore_v3",
          field: "demand_score",
          code: "COMPONENT_SCORE_MISSING",
          reason: "SiteScore v3 component score 'demand_score' is missing or invalid.",
        },
      ],
    });

    render(<SiteScorePanel candidates={[]} fallbackRows={[]} scorecards={[card]} />);

    expect(screen.getByTestId("sitescore-economics-section")).toHaveTextContent("MARKET_CONTEXT_MISSING");
    expect(screen.getByTestId("sitescore-economics-section")).toHaveTextContent("utilities_spec");
    const missing = screen.getByTestId("sitescore-missing-reasons-section");
    expect(missing).toHaveTextContent("market_context.emgi.site-market-context.v1");
    expect(missing).toHaveTextContent("sitescore_v3.demand_score");
  });

  it("keeps legacy scorecards without W13 fields rendering without extra sections", () => {
    render(<SiteScorePanel candidates={[]} fallbackRows={[]} scorecards={[baseCard()]} />);

    expect(screen.getByTestId(`sitescore-card-${CANDIDATE_ID}`)).toBeVisible();
    expect(screen.queryByTestId("sitescore-v3-section")).toBeNull();
    expect(screen.queryByTestId("sitescore-feasibility-section")).toBeNull();
    expect(screen.queryByTestId("sitescore-economics-section")).toBeNull();
    expect(screen.queryByTestId("sitescore-provenance-section")).toBeNull();
    expect(screen.queryByTestId("sitescore-missing-reasons-section")).toBeNull();
  });
});
