/**
 * Growth workspace (營收成長) view model.
 *
 * Dual-mode: runtime API client + local/test fixture fallback.
 *
 * Read path  — fetchGrowthViewModel({ segmentId, itemId, draftId })
 *   1. Calls /api/v1/operator/growth/{freshness,segments,recommendations,actions}
 *      with Idempotency-Key and X-Correlation-Id.
 *   2. POC/local callers may fall back to embedded fixtures after an API error.
 *      Production callers fail closed and never expose those fixtures.
 *
 * Write path — apiClient.createGrowthDraft() / apiClient.writeGrowthOutcome()
 *   • POST /api/v1/operator/growth/actions           (create draft)
 *   • POST /api/v1/operator/growth/actions/{id}/outcome  (effectiveness writeback)
 *   Both carry Idempotency-Key + X-Correlation-Id headers and are idempotent.
 *
 * Synchronous buildGrowthViewModel() still works for SSR/testing contexts that
 * pass pre-fetched data directly.
 *
 * Fixture entities (task ODP-OC-FE-03, wire-up ODP-FIN-FE-001):
 *   - SEGMENTS                 分群 (GrowthSegment)
 *   - PRICEOPS_RECOMMENDATIONS PriceOps 建議 (PriceOpsRecommendation)
 *   - GROWTH_ITEMS             Growth Actions (GrowthItem)
 *
 * State vocabularies stay in the canonical English codes (domain-types §status);
 * the effectiveness gate below encodes the product rule that an ineffective
 * campaign must not be closed directly.
 */
import type {
  Confidence,
  DataStatus,
  DecisionStatus,
  EvidenceLevel,
  StatusTone,
} from "@oday-plus/domain-types";
// Value import: the causal threshold is shared with the backend gate in
// modules/opsboard/application/growth.py, so this view model must not restate it.
import { meetsCausalThreshold } from "@oday-plus/domain-types";
import { operatorSecurityHeaders } from "./operatorSecurityHeaders";
import {
  operatorFixturesAllowed,
  operatorLoadFailureFromError,
  operatorLoadFailureFromResponse,
  payloadContainsSeedData,
  type OperatorLoadFailure,
} from "./operatorDataMode";

export type ConfidenceLevel = Confidence["level"];

/** The three canonical create-entry draft types (Package 10 entry cards). */
export type GrowthKind = "offpeak" | "winback" | "priceops";

/** Additional read-only campaign categories present in the Package 10 workbench. */
export type GrowthActionKind = GrowthKind | "coupon" | "adlift";

/**
 * Growth lifecycle status.  Extends the canonical DecisionStatus with the
 * package 6 R4 states that the Growth workspace adds on top of the shared
 * decision vocabulary.
 */
export type GrowthStatus =
  | DecisionStatus
  | "PENDING_APPROVAL"
  | "SCHEDULED"
  | "RUNNING"
  | "INEFFECTIVE";

/** 分群 — a store/customer segment used to target growth actions. */
export type GrowthSegment = {
  id: string;
  name: string;
  storeId?: string;
  /** human-readable membership rule for the segment. */
  definition?: string | null;
  storeCount?: number | null;
  /** share of total revenue this segment represents. */
  revenueShare?: string | null;
  trend?: "up" | "flat" | "down" | null;
  /** one-line growth opportunity for scan-reading the table. */
  opportunity?: string | null;
  dataStatus?: DataStatus;
};

/** PriceOps 建議 — a pricing recommendation that can seed a growth draft. */
export type PriceOpsRecommendation = {
  id: string;
  segmentId: string;
  title: string;
  currentPrice: string;
  candidatePrice: string;
  planId?: string;
  itemId?: string;
  /** Percent only when provided with its denominator; canonical absolute ΔGM stays separate. */
  expectedIncrementalGrossMargin?: number;
  /** expected P50 revenue lift, percent. */
  expectedRevenueLift: number | null;
  /** expected P50 gross-margin lift, percent. */
  expectedMarginLift: number | null;
  constraintStatus: "PASS" | "SOFT_WARNING" | "HARD_CONSTRAINT_FAILED";
  constraintDetail: string;
  confidence?: ConfidenceLevel;
  /** PriceOps only ever hands over a recommendation, never an approved decision. */
  decisionStatus: Extract<DecisionStatus, "SYSTEM_RECOMMENDED" | "DRAFT">;
  /** Optional operational fields supplied by richer PriceOps projections. */
  store?: string;
  window?: string;
  expectedUtilization?: string;
  marginRisk?: string;
  rollbackCondition?: string;
  linkedActionId?: string;
};

/** Preserve canonical plan/item identity; never turn an absolute amount into a percentage. */
export function normalizePriceRecommendation(raw: PriceOpsRecommendation & {
  recommendedPrice?: number; storeId?: string; bindingConstraints?: string[]; riskLevel?: string;
}): PriceOpsRecommendation {
  const canonical = typeof raw.planId === "string" && typeof raw.itemId === "string";
  return {
    ...raw,
    currentPrice: String(raw.currentPrice ?? ""),
    candidatePrice: String(raw.candidatePrice ?? raw.recommendedPrice ?? ""),
    title: raw.title ?? `${raw.storeId ?? raw.itemId ?? raw.id} 定價建議`,
    store: raw.store ?? raw.storeId,
    marginRisk: raw.marginRisk ?? raw.riskLevel,
    constraintStatus: raw.constraintStatus === "HARD_CONSTRAINT_FAILED" ? "HARD_CONSTRAINT_FAILED"
      : raw.constraintStatus === "SOFT_WARNING" ? "SOFT_WARNING"
      : ["PASS", "SAFE"].includes(raw.constraintStatus) ? "PASS" : "HARD_CONSTRAINT_FAILED",
    constraintDetail: raw.constraintDetail ?? raw.bindingConstraints?.join("、") ?? "未提供",
    expectedRevenueLift: Number.isFinite(raw.expectedRevenueLift) ? raw.expectedRevenueLift : null,
    expectedMarginLift: Number.isFinite(raw.expectedMarginLift) ? raw.expectedMarginLift : null,
    decisionStatus: canonical ? "SYSTEM_RECOMMENDED" : raw.decisionStatus,
  };
}

/** Effectiveness verdict for an observed growth action. */
export type GrowthOutcome =
  | "PENDING" // observation window not matured yet
  | "EFFECTIVE" // met target lift with sufficient evidence
  | "INEFFECTIVE" // non-positive lift — cannot be closed directly
  | "INCONCLUSIVE"; // positive but under target, or evidence too weak

/** Candidate control decision read back from a persisted AdLift report. */
export type AdLiftControlCandidate = {
  store_id: string;
  status: "matched" | "degraded_matched" | "excluded" | "unmatched";
  reasons?: string[];
  pre_avg_revenue?: number | null;
  confounding_events?: string[];
  event_status?: string;
};

/** Pre-/post-matching balance summary read back from a persisted AdLift report. */
export type AdLiftMatchingBalance = {
  candidate_control_count: number;
  eligible_control_count: number;
  excluded_control_count: number;
  degraded_control_count: number;
  effective_control_count: number;
  pre_revenue_gap_before: number | null;
  pre_revenue_gap_after: number | null;
  standardized_mean_diff_before: number | null;
  standardized_mean_diff_after: number | null;
  context_match_rate?: number | null;
};

/** Persisted AdLift report/job and maturity readback linked to a Growth Action. */
export type GrowthAdLiftReadback = {
  status: "AVAILABLE" | "UNAVAILABLE";
  campaignId?: string | null;
  jobId?: string | null;
  jobStatus?: string | null;
  reportId?: string | null;
  reportVersion?: number | null;
  interventionId?: string | null;
  interventionStatus?: string | null;
  reportEndpoint?: string | null;
  jobEndpoint?: string | null;
  dataSource?: "SIMULATED" | "LIVE" | string;
  banditEnabled?: boolean;
  maturityStatus?: "MATURE" | "IMMATURE" | "UNAVAILABLE";
  observationMature?: boolean | null;
  outcomeQualified?: boolean | null;
  disqualificationReasons?: string[];
  mismatchReasons?: string[];
  auditEventId?: string | null;
  measurementMethod?: string | null;
  matchingMode?: string | null;
  treatmentStoreIds?: string[];
  controlStoreIds?: string[];
  effectiveControlCount?: number | null;
  preTrendStatus?: string | null;
  placeboStatus?: string | null;
  incrementalRevenue?: number | null;
  incrementalGrossMargin?: number | null;
  surfaceRevenue?: number | null;
  iromi?: number | null;
  evidenceLevel?: string | null;
  evidenceAssessable?: boolean | null;
  causalClaimAllowed?: boolean | null;
  recommendation?: string | null;
  uncertaintyReasons?: string[];
  matchingBalance?: AdLiftMatchingBalance | null;
  controlCandidates?: AdLiftControlCandidate[];
  sourceSnapshotIds?: string[];
  modelVersion?: string | null;
  featureVersion?: string | null;
  policyVersion?: string | null;
  generatedAt?: string | null;
};

/** Growth Action — a campaign/action with an intervention-style lifecycle. */
export type GrowthItem = {
  id: string;
  name: string;
  /** draft type / entry-card kind this action was created from. */
  kind?: GrowthActionKind;
  segmentId: string;
  /** PriceOps recommendation that seeded this draft, if any. */
  sourceRecommendationId?: string;
  /** Persisted AdLift campaign / job / native intervention links, when bound. */
  campaignId?: string | null;
  adliftJobId?: string | null;
  interventionId?: string | null;
  adliftReportId?: string | null;
  adliftReportVersion?: number | null;
  adlift?: GrowthAdLiftReadback | null;
  objective: string;
  status: GrowthStatus;
  observationWindow: string;
  observationWindowDays?: number;
  /** Canonical server clock/window readback; missing legacy anchors stay unknown. */
  observation?: {
    status: "MATURE" | "OBSERVING" | "UNAVAILABLE";
    startedAt: string | null;
    endsAt: string | null;
    days: number | null;
    observedAt: string;
  };
  /** target lift the action was approved against, percent. */
  targetLift: number;
  /** observed lift once the window matures; null while still observing. */
  observedLift: number | null;
  evidenceLevel: EvidenceLevel | null;
  rationale: string;
  rollbackPlan: string;
  store?: string;
  channel?: string;
  budget?: number;
  approvalId?: string | null;
  createdAt?: string;
  updatedAt?: string;
  audit: {
    decisionId: string;
    correlationId: string;
    modelVersion: string;
    policyVersion: string;
    featureSnapshotTime: string;
  };
};

/** Freshness / model-version metadata returned by /growth/freshness. */
export type GrowthFreshness = {
  status: DataStatus | "LIVE" | "EMPTY";
  updatedAt: string | null;
  modelVersion: string | null;
  policyVersion: string | string[];
  featureSnapshotTime: string | null;
  sourceSnapshotId: string | string[];
};

// ---------------------------------------------------------------------------
// Embedded fixture data (fallback when API is unreachable)
// ---------------------------------------------------------------------------

export const FIXTURE_FRESHNESS: GrowthFreshness = {
  status: "FRESH" as DataStatus,
  updatedAt: "2026-07-09 14:20",
  modelVersion: "growth-uplift-v1.4.0",
  policyVersion: "growth-policy-2026.07",
  featureSnapshotTime: "2026-07-09T06:00:00Z",
  sourceSnapshotId: "snap-growth-20260709-0600",
};

/**
 * @deprecated Use FIXTURE_FRESHNESS. The bare `freshness` export is kept for
 * existing imports that reference it directly.
 */
export const freshness = FIXTURE_FRESHNESS;

export const SEGMENTS: GrowthSegment[] = [
  {
    id: "seg-metro-dinner",
    name: "都會晚餐高潛力組",
    definition: "六都 · 晚餐時段營收占比 > 45% · 近 8 週交易量成長",
    storeCount: 42,
    revenueShare: "31.4%",
    trend: "up",
    opportunity: "晚餐客單價仍低於同商圈基準，具備定價上調空間。",
    dataStatus: "FRESH",
  },
  {
    id: "seg-suburb-lunch",
    name: "郊區午餐守成組",
    definition: "非六都 · 午餐時段營收占比 > 50% · 交易量持平",
    storeCount: 28,
    revenueShare: "18.7%",
    trend: "flat",
    opportunity: "午餐主力商品需求彈性高，調價風險大，優先觀察。",
    dataStatus: "FRESH",
  },
  {
    id: "seg-latenight-delivery",
    name: "宵夜外送流失組",
    definition: "外送占比 > 60% · 近 12 週宵夜時段營收下滑",
    storeCount: 17,
    revenueShare: "9.2%",
    trend: "down",
    opportunity: "外送費結構偏高，可測試小幅下調搭配廣告增量。",
    dataStatus: "LOW_CONFIDENCE",
  },
];

export const PRICEOPS_RECOMMENDATIONS: PriceOpsRecommendation[] = [
  {
    id: "rec-9001",
    segmentId: "seg-metro-dinner",
    title: "晚餐套餐 +3% 加權調價",
    currentPrice: "現行 NT$ 168 / 198 / 238",
    candidatePrice: "候選 NT$ 173 / 204 / 245",
    expectedRevenueLift: 2.1,
    expectedMarginLift: 2.8,
    constraintStatus: "PASS",
    constraintDetail: "硬限制通過；競品價差在政策範圍內。",
    confidence: "medium",
    decisionStatus: "SYSTEM_RECOMMENDED",
    store: "都會晚餐高潛力組",
    window: "晚餐時段",
    expectedUtilization: "依門市試算",
    marginRisk: "低",
    rollbackCondition: "14 天未達標即回滾",
    linkedActionId: "growth-7001",
  },
  {
    id: "rec-9002",
    segmentId: "seg-latenight-delivery",
    title: "宵夜外送費 -2% 試點",
    currentPrice: "現行外送費 NT$ 39",
    candidatePrice: "候選外送費 NT$ 38",
    expectedRevenueLift: 0.8,
    expectedMarginLift: 1.0,
    constraintStatus: "SOFT_WARNING",
    constraintDetail: "軟警告：可比樣本偏少，建議搭配對照組。",
    confidence: "low",
    decisionStatus: "SYSTEM_RECOMMENDED",
    store: "宵夜外送流失組",
    window: "宵夜時段",
    expectedUtilization: "待補樣本",
    marginRisk: "中",
    rollbackCondition: "營收低於基準即停止",
    linkedActionId: "growth-7002",
  },
  {
    id: "rec-9003",
    segmentId: "seg-suburb-lunch",
    title: "午餐主力商品 +9% 調價",
    currentPrice: "現行 NT$ 129 / 149",
    candidatePrice: "候選 NT$ 141 / 163",
    expectedRevenueLift: 1.1,
    expectedMarginLift: 1.4,
    constraintStatus: "HARD_CONSTRAINT_FAILED",
    constraintDetail: "HARD_CONSTRAINT_FAILED：max_delta_pct 6%、競品價差超出政策上限。",
    confidence: "low",
    decisionStatus: "SYSTEM_RECOMMENDED",
    store: "郊區午餐守成組",
    window: "午餐時段",
    expectedUtilization: "—",
    marginRisk: "高",
    rollbackCondition: "硬限制未解除，不可執行",
  },
];

export const GROWTH_ITEMS: GrowthItem[] = [
  {
    id: "growth-7001",
    name: "都會晚餐套餐調價活動",
    segmentId: "seg-metro-dinner",
    sourceRecommendationId: "rec-9001",
    objective: "晚餐時段營收 P50 +2.0%，毛利不低於現況。",
    status: "OUTCOME_READY",
    observationWindow: "2026-06-20 ~ 2026-07-04（14 天）",
    observation: { status: "MATURE", startedAt: "2026-06-20T00:00:00+00:00", endsAt: "2026-07-04T00:00:00+00:00", days: 14, observedAt: "2026-07-04T06:10:00+00:00" },
    targetLift: 2.0,
    observedLift: 2.6,
    evidenceLevel: "L3",
    rationale: "對照組配對通過 pre-trend 檢定；調價後晚餐營收顯著高於基準。",
    rollbackPlan: "回復價目表 pb-2026.06.19，30 分鐘內生效，觀察 48 小時。",
    store: "都會晚餐高潛力組",
    channel: "店內告示＋App 價格頁",
    budget: 0,
    audit: {
      decisionId: "dec-growth-7001",
      correlationId: "corr-growth-7001",
      modelVersion: "growth-uplift-v1.4.0",
      policyVersion: "growth-policy-2026.07",
      featureSnapshotTime: "2026-07-04T06:00:00Z",
    },
  },
  {
    id: "growth-7002",
    name: "宵夜外送費試點活動",
    segmentId: "seg-latenight-delivery",
    sourceRecommendationId: "rec-9002",
    objective: "宵夜外送訂單量 P50 +3.0%，營收不低於現況。",
    status: "OUTCOME_READY",
    observationWindow: "2026-06-18 ~ 2026-07-02（14 天）",
    observation: { status: "MATURE", startedAt: "2026-06-18T00:00:00+00:00", endsAt: "2026-07-02T00:00:00+00:00", days: 14, observedAt: "2026-07-02T06:10:00+00:00" },
    targetLift: 3.0,
    observedLift: -1.4,
    evidenceLevel: "L2",
    rationale: "下調外送費後訂單量未提升，宵夜營收較基準下滑。",
    rollbackPlan: "回復外送費結構 fs-2026.06.17，先 canary 12 小時再全量。",
    store: "宵夜外送流失組",
    channel: "App 首頁",
    budget: 18000,
    audit: {
      decisionId: "dec-growth-7002",
      correlationId: "corr-growth-7002",
      modelVersion: "growth-uplift-v1.4.0",
      policyVersion: "growth-policy-2026.07",
      featureSnapshotTime: "2026-07-02T06:00:00Z",
    },
  },
  {
    id: "growth-7003",
    name: "郊區午餐加價包觀察活動",
    segmentId: "seg-suburb-lunch",
    objective: "午餐加價包滲透率 P50 +1.5%，需求彈性可控。",
    status: "OUTCOME_READY",
    observationWindow: "2026-06-25 ~ 2026-07-09（14 天）",
    observation: { status: "MATURE", startedAt: "2026-06-25T00:00:00+00:00", endsAt: "2026-07-09T00:00:00+00:00", days: 14, observedAt: "2026-07-09T06:10:00+00:00" },
    targetLift: 1.5,
    observedLift: 0.6,
    evidenceLevel: "L1",
    rationale: "觀察期營收微幅上升但未達標，對照組樣本不足以判定因果。",
    rollbackPlan: "回復加價包設定 cfg-2026.06.24；維持既有午餐主力價。",
    store: "郊區午餐守成組",
    channel: "店內告示",
    budget: 12000,
    audit: {
      decisionId: "dec-growth-7003",
      correlationId: "corr-growth-7003",
      modelVersion: "growth-uplift-v1.4.0",
      policyVersion: "growth-policy-2026.07",
      featureSnapshotTime: "2026-07-09T06:00:00Z",
    },
  },
  {
    id: "growth-7004",
    name: "都會晚餐加點推薦活動",
    segmentId: "seg-metro-dinner",
    objective: "晚餐加點附加營收 P50 +2.5%。",
    status: "OBSERVING",
    observationWindow: "2026-07-05 ~ 2026-07-19（觀察中）",
    targetLift: 2.5,
    observedLift: null,
    evidenceLevel: null,
    rationale: "活動執行中，觀察窗尚未成熟，暫無成效判定。",
    rollbackPlan: "停用加點推薦模組設定 cfg-2026.07.05。",
    store: "都會晚餐高潛力組",
    channel: "App 首頁",
    budget: 8000,
    audit: {
      decisionId: "dec-growth-7004",
      correlationId: "corr-growth-7004",
      modelVersion: "growth-uplift-v1.4.0",
      policyVersion: "growth-policy-2026.07",
      featureSnapshotTime: "2026-07-09T06:00:00Z",
    },
  },
  {
    id: "growth-7005",
    name: "宵夜外送廣告增量草稿",
    segmentId: "seg-latenight-delivery",
    objective: "宵夜外送營收 P50 +2.0%，iROMI 為正。",
    status: "DRAFT",
    observationWindow: "尚未排程",
    targetLift: 2.0,
    observedLift: null,
    evidenceLevel: null,
    rationale: "草稿：待補齊對照組與 pre-trend 檢定後送審。",
    rollbackPlan: "草稿階段無執行，無需 rollback。",
    store: "宵夜外送流失組",
    channel: "LINE 推播",
    budget: 15000,
    audit: {
      decisionId: "draft-growth-7005",
      correlationId: "corr-growth-7005",
      modelVersion: "growth-uplift-v1.4.0",
      policyVersion: "growth-policy-2026.07",
      featureSnapshotTime: "2026-07-09T06:00:00Z",
    },
  },
];

// ---------------------------------------------------------------------------
// Runtime API client
// ---------------------------------------------------------------------------

const GROWTH_API_BASE = "/api/v1/operator/growth";

/** Generate a short idempotency key for browser-side requests. */
export function newIdempotencyKey(): string {
  return `ik-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`;
}

/** Generate a correlation ID for browser-side requests. */
function newCorrelationId(): string {
  return `corr-web-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`;
}

/**
 * One Growth transport for reads and writes. A reply keeps its Response so a
 * refused read can report the real status and canonical error envelope; a
 * request that never received a reply keeps its error. A reply whose body is
 * not JSON is unparsed (malformed); a reply whose body could not be read at
 * all (a dropped stream, an abort) keeps that transport error with its
 * response. A local abort after `timeoutMs` is reported as a timeout rather
 * than a generic abort.
 */
type GrowthTransportResult =
  | { kind: "reply"; response: Response; body: unknown; parsed: boolean }
  | { kind: "failed"; error: unknown; response?: Response };

async function growthRequest(
  path: string,
  options: RequestInit & { correlationId?: string; timeoutMs?: number; roleId?: string | null } = {},
): Promise<GrowthTransportResult> {
  const { correlationId, timeoutMs, roleId, ...fetchOptions } = options;
  const controller = timeoutMs ? new AbortController() : undefined;
  let timedOut = false;
  let response: Response | undefined;
  const timeout = timeoutMs
    ? setTimeout(() => { timedOut = true; controller?.abort(); }, timeoutMs)
    : undefined;
  try {
    const res = await fetch(`${GROWTH_API_BASE}${path}`, {
      ...fetchOptions,
      signal: controller?.signal ?? fetchOptions.signal,
      headers: {
        "Content-Type": "application/json",
        "X-Correlation-Id": correlationId ?? newCorrelationId(),
        ...operatorSecurityHeaders(roleId),
        ...(fetchOptions.headers ?? {}),
      },
    });
    if (!res.ok) return { kind: "reply", response: res, body: undefined, parsed: false };
    response = res;
    try {
      return { kind: "reply", response: res, body: await res.json(), parsed: true };
    } catch (error) {
      // Only a body that arrived but is not JSON is malformed; any other
      // failure to read it is a transport failure of this request.
      if (timedOut || !(error instanceof Error && error.name === "SyntaxError")) throw error;
      return { kind: "reply", response: res, body: undefined, parsed: false };
    }
  } catch (error) {
    if (!timedOut) return { kind: "failed", error, response };
    const timeoutError = new Error(`Growth ${path} timed out after ${timeoutMs}ms`);
    timeoutError.name = "TimeoutError";
    return { kind: "failed", error: timeoutError, response };
  } finally {
    if (timeout !== undefined) clearTimeout(timeout);
  }
}

/** Write contract: anything but a parsed 2xx body is an unconfirmed result (null). */
async function apiFetch<T>(
  path: string,
  options: RequestInit & { correlationId?: string; timeoutMs?: number; roleId?: string | null } = {},
): Promise<T | null> {
  const result = await growthRequest(path, options);
  if (result.kind !== "reply" || !result.response.ok || !result.parsed) return null;
  return result.body as T;
}

/** Create a Growth Action draft from one of the three entry cards. */
export async function createGrowthDraft(params: {
  name: string;
  segmentId: string;
  sourceRecommendationId?: string;
  campaignId?: string;
  adliftJobId?: string;
  interventionId?: string;
  adliftReportId?: string;
  adliftReportVersion?: number | null;
  objective: string;
  targetLift: number;
  kind?: GrowthKind;
  store?: string;
  channel?: string;
  budget?: number;
  observationWindow?: string;
  observationWindowDays?: number;
  rationale?: string;
  rollbackPlan?: string;
  idempotencyKey?: string;
  roleId?: string | null;
}): Promise<{
  id: string;
  status: string;
  kind: string;
  correlationId: string;
  campaignId?: string | null;
  adliftJobId?: string | null;
  interventionId?: string | null;
  adliftReportId?: string | null;
  adliftReportVersion?: number | null;
} | null> {
  const idempotencyKey = params.idempotencyKey ?? newIdempotencyKey();
  const correlationId = newCorrelationId();
  const payload: Record<string, unknown> = {
    name: params.name,
    segmentId: params.segmentId,
    sourceRecommendationId: params.sourceRecommendationId,
    objective: params.objective,
    targetLift: params.targetLift,
    kind: params.kind ?? "offpeak",
    store: params.store ?? "全品牌",
    channel: params.channel ?? "LINE 推播",
    budget: params.budget ?? 0,
    observationWindow: params.observationWindow,
    observationWindowDays: params.observationWindowDays ?? 14,
    rationale: params.rationale ?? "",
    rollbackPlan: params.rollbackPlan ?? "",
  };
  const trimmedCampaign = params.campaignId?.trim();
  const trimmedJob = params.adliftJobId?.trim();
  const trimmedIntervention = params.interventionId?.trim();
  const trimmedReport = params.adliftReportId?.trim();
  if (trimmedCampaign) payload.campaignId = trimmedCampaign;
  if (trimmedJob) payload.adliftJobId = trimmedJob;
  if (trimmedIntervention) payload.interventionId = trimmedIntervention;
  if (trimmedReport) payload.adliftReportId = trimmedReport;
  if (typeof params.adliftReportVersion === "number" && Number.isInteger(params.adliftReportVersion) && params.adliftReportVersion >= 1) {
    payload.adliftReportVersion = params.adliftReportVersion;
  }
  const result = await apiFetch<{
    id: string;
    status: string;
    kind: string;
    correlation_id: string;
    campaignId?: string | null;
    adliftJobId?: string | null;
    interventionId?: string | null;
    adliftReportId?: string | null;
    adliftReportVersion?: number | null;
  }>("/actions", {
    method: "POST",
    timeoutMs: 20_000,
    correlationId,
    roleId: params.roleId,
    headers: {
      "Idempotency-Key": idempotencyKey,
    },
    body: JSON.stringify(payload),
  });
  if (!result || typeof result.id !== "string" || !result.id.trim() || result.status !== "DRAFT" || result.kind !== (params.kind ?? "offpeak")) return null;
  return {
    id: result.id,
    status: result.status,
    kind: result.kind,
    correlationId: result.correlation_id,
    campaignId: result.campaignId ?? null,
    adliftJobId: result.adliftJobId ?? null,
    interventionId: result.interventionId ?? null,
    adliftReportId: result.adliftReportId ?? null,
    adliftReportVersion: result.adliftReportVersion ?? null,
  };
}

/** A single conflict-gate check returned by the server. */
export type ConflictCheck = {
  id: "overlap" | "priceops" | "budget" | "fatigue" | "approval";
  label: string;
  level: "ok" | "warn" | "fail";
  note: string;
};

/** Server conflict-gate result for a draft payload. */
export type ConflictResult = {
  checks: ConflictCheck[];
  /** true when any check is `fail` — the builder must not submit. */
  blocked: boolean;
  reasons: string[];
};

/** A Govern approval item created when a Growth draft is submitted. */
export type GrowthApproval = {
  id: string;
  module: string;
  kind: string;
  ref: string;
  title: string;
  requester: string;
  approver: string;
  risk: string;
  status: "pending" | "approved" | "rejected";
  evidence: string[];
  reason: string;
  decidedBy: string;
  decidedAt: string;
};

/** Run the five server-side conflict checks for a draft payload. */
export async function checkGrowthConflicts(params: {
  kind: GrowthKind;
  store: string;
  observationWindow: string;
  channel: string;
  budget: number;
  excludeActionId?: string;
  roleId?: string | null;
}): Promise<ConflictResult | null> {
  return apiFetch<ConflictResult>("/conflicts/check", {
    method: "POST",
    correlationId: newCorrelationId(),
    roleId: params.roleId,
    body: JSON.stringify({
      kind: params.kind,
      store: params.store,
      observationWindow: params.observationWindow,
      channel: params.channel,
      budget: params.budget,
      excludeActionId: params.excludeActionId,
    }),
  });
}

/** Submit a DRAFT Growth Action for approval; creates a Govern item. */
export async function submitGrowthForApproval(params: {
  actionId: string;
  idempotencyKey?: string;
  roleId?: string | null;
}): Promise<{ actionId: string; status: string; approval: GrowthApproval; correlationId: string } | null> {
  const correlationId = newCorrelationId();
  const result = await apiFetch<{
    id: string;
    status: string;
    approval: GrowthApproval;
    correlation_id: string;
  }>(`/actions/${params.actionId}/submit`, {
    method: "POST",
    timeoutMs: 20_000,
    correlationId,
    roleId: params.roleId,
    headers: { "Idempotency-Key": params.idempotencyKey ?? newIdempotencyKey() },
    body: JSON.stringify({}),
  });
  if (!result || result.id !== params.actionId || result.status !== "PENDING_APPROVAL" || !result.approval?.id || result.approval.ref !== params.actionId || result.approval.module !== "Growth" || result.approval.status !== "pending") return null;
  return {
    actionId: result.id,
    status: result.status,
    approval: result.approval,
    correlationId: result.correlation_id,
  };
}

/** Approve or reject a Growth approval; advances the linked Growth state. */
export async function resolveGrowthApproval(params: {
  approvalId: string;
  idempotencyKey?: string;
  decision: "approved" | "rejected";
  reason?: string;
  roleId?: string | null;
}): Promise<{ approvalId: string; growthStatus: string; correlationId: string } | null> {
  const correlationId = newCorrelationId();
  const result = await apiFetch<{
    id: string;
    growthStatus: string;
    status: string;
    correlation_id: string;
  }>(`/approvals/${params.approvalId}/decision`, {
    method: "POST",
    timeoutMs: 20_000,
    correlationId,
    roleId: params.roleId,
    headers: { "Idempotency-Key": params.idempotencyKey ?? newIdempotencyKey() },
    body: JSON.stringify({ decision: params.decision, reason: params.reason ?? "" }),
  });
  if (!result || result.id !== params.approvalId || result.status !== params.decision || result.growthStatus !== (params.decision === "approved" ? "APPROVED" : "DRAFT")) return null;
  return {
    approvalId: result.id,
    growthStatus: result.growthStatus,
    correlationId: result.correlation_id,
  };
}

/** Advance a Growth Action through the server-owned lifecycle. */
export async function transitionGrowthAction(params: {
  actionId: string;
  idempotencyKey?: string;
  targetStatus: GrowthStatus;
  campaignId?: string;
  adliftJobId?: string;
  interventionId?: string;
  adliftReportId?: string;
  adliftReportVersion?: number | null;
  roleId?: string | null;
}): Promise<{ actionId: string; status: GrowthStatus; correlationId: string } | null> {
  const correlationId = newCorrelationId();
  const body: Record<string, unknown> = { targetStatus: params.targetStatus };
  if (params.campaignId?.trim()) body.campaignId = params.campaignId.trim();
  if (params.adliftJobId?.trim()) body.adliftJobId = params.adliftJobId.trim();
  if (params.interventionId?.trim()) body.interventionId = params.interventionId.trim();
  if (params.adliftReportId?.trim()) body.adliftReportId = params.adliftReportId.trim();
  if (typeof params.adliftReportVersion === "number" && Number.isInteger(params.adliftReportVersion) && params.adliftReportVersion >= 1) {
    body.adliftReportVersion = params.adliftReportVersion;
  }
  const result = await apiFetch<{
    id: string;
    status: GrowthStatus;
    correlation_id: string;
  }>(`/actions/${params.actionId}/transition`, {
    method: "POST",
    timeoutMs: 20_000,
    correlationId,
    roleId: params.roleId,
    headers: { "Idempotency-Key": params.idempotencyKey ?? newIdempotencyKey() },
    body: JSON.stringify(body),
  });
  if (!result || result.id !== params.actionId || result.status !== params.targetStatus) return null;
  return {
    actionId: result.id,
    status: result.status,
    correlationId: result.correlation_id,
  };
}

/** Write back effectiveness verdict for a Growth Action. */
export async function writeGrowthOutcome(params: {
  actionId: string;
  outcome: GrowthOutcome;
  requiredAction: CloseoutRequiredAction;
  observedLift?: number | null;
  evidenceLevel?: EvidenceLevel | null;
  rationale?: string;
  idempotencyKey?: string;
  roleId?: string | null;
}): Promise<{ actionId: string; outcome: string; correlationId: string } | null> {
  const idempotencyKey = params.idempotencyKey ?? newIdempotencyKey();
  const correlationId = newCorrelationId();
  const result = await apiFetch<{
    id: string;
    growth_outcome: string;
    correlation_id: string;
  }>(`/actions/${params.actionId}/outcome`, {
    method: "POST",
    correlationId,
    roleId: params.roleId,
    headers: {
      "Idempotency-Key": idempotencyKey,
    },
    body: JSON.stringify({
      outcome: params.outcome,
      requiredAction: params.requiredAction,
      observedLift: params.observedLift ?? null,
      evidenceLevel: params.evidenceLevel ?? null,
      rationale: params.rationale ?? "",
    }),
  });
  if (!result) return null;
  return {
    actionId: result.id,
    outcome: result.growth_outcome,
    correlationId: result.correlation_id,
  };
}

/** Bundled API client for Growth workspace write operations. */
export const growthApiClient = {
  createGrowthDraft,
  writeGrowthOutcome,
  checkGrowthConflicts,
  submitGrowthForApproval,
  resolveGrowthApproval,
  transitionGrowthAction,
};

// ---------------------------------------------------------------------------
// Create-entry cards + five-step builder model (Package 10)
// ---------------------------------------------------------------------------

/** The three create-entry cards shown at the top of the Growth workspace. */
export type GrowthEntryCard = {
  kind: GrowthKind;
  title: string;
  en: string;
  desc: string;
  /** accent dot color (design token). */
  dot: string;
};

export const GROWTH_ENTRY_CARDS: GrowthEntryCard[] = [
  {
    kind: "offpeak",
    title: "建立離峰促銷",
    en: "Off-peak Promotion",
    desc: "平日 10:00–14:00 · 離峰使用者／附近會員 · 洗烘組合 9 折",
    dot: "#12909F",
  },
  {
    kind: "winback",
    title: "建立會員召回",
    en: "Member Winback",
    desc: "60 天未回訪會員 · LINE 推播＋折抵券",
    dot: "#2E3A97",
  },
  {
    kind: "priceops",
    title: "建立 PriceOps 測試",
    en: "PriceOps Test",
    desc: "尖峰／離峰價格彈性測試 · 含回滾條件",
    dot: "#8A6BC7",
  },
];

/** The five builder steps: setup → audience/time → impact → risk/conflict → approval. */
export const BUILDER_STEPS: string[] = [
  "基本設定",
  "客群／時段",
  "預估效益",
  "風險／衝突",
  "送核准",
];

export const growthKindLabel: Record<GrowthKind, string> = {
  offpeak: "離峰促銷 Off-peak Promotion",
  winback: "會員召回 Member Winback",
  priceops: "PriceOps 測試",
};

/** Draft form the five-step builder collects and submits. */
export type GrowthBuilderForm = {
  kind: GrowthKind;
  name: string;
  segmentId: string;
  objective: string;
  store: string;
  observationWindow: string;
  channel: string;
  targetLift: string;
  budget: string;
  rationale: string;
  rollbackPlan: string;
  sourceRecommendationId?: string;
  campaignId?: string;
  adliftJobId?: string;
  interventionId?: string;
  adliftReportId?: string;
  adliftReportVersion?: number | null;
};

/** Per-kind builder presets that prefill each entry card's draft. */
export const GROWTH_KIND_PRESETS: Record<GrowthKind, GrowthBuilderForm> = {
  offpeak: {
    kind: "offpeak",
    name: "平日離峰洗烘組合促銷",
    segmentId: "seg-metro-dinner",
    objective: "提升離峰設備利用率",
    store: "Oday 信義松仁店",
    observationWindow: "平日 10:00–14:00",
    channel: "LINE 推播",
    targetLift: "2.0",
    budget: "10000",
    rationale: "洗烘組合 9 折／點數加倍，鎖定離峰使用者與附近會員。",
    rollbackPlan: "14 天未達標即回復原價目表。",
  },
  winback: {
    kind: "winback",
    name: "60 天未回訪會員召回",
    segmentId: "seg-latenight-delivery",
    objective: "提升沉睡會員回訪率",
    store: "全品牌",
    observationWindow: "核准後 3 日內推播",
    channel: "LINE 推播",
    targetLift: "3.0",
    budget: "18000",
    rationale: "對 60 天未回訪會員推播 NT$50 折抵券，30 天觀察回訪。",
    rollbackPlan: "核銷率低於門檻即停止推播。",
  },
  priceops: {
    kind: "priceops",
    name: "尖峰／離峰價格測試",
    segmentId: "seg-metro-dinner",
    objective: "尖峰／離峰價格彈性測試",
    store: "Oday 信義松仁店",
    observationWindow: "平日 10:00–14:00",
    channel: "店內告示＋App 價格頁",
    targetLift: "2.0",
    budget: "0",
    rationale: "離峰折扣 -15% 測試需求彈性，含回滾條件。",
    rollbackPlan: "14 天未達標即回滾至原價。",
  },
};

/** Tone for a conflict-check level. */
export const conflictLevelTone: Record<ConflictCheck["level"], StatusTone> = {
  ok: "green",
  warn: "orange",
  fail: "red",
};

// ---------------------------------------------------------------------------
// Runtime data fetch with local/test fixture support
// ---------------------------------------------------------------------------

/** Growth read sections that can fail on their own without hiding verified data. */
export type GrowthSectionKey = "recommendations" | "actions";

export type GrowthApiData = {
  freshness: GrowthFreshness | null;
  segments: GrowthSegment[];
  recommendations: PriceOpsRecommendation[];
  items: GrowthItem[];
  /** true when data came from the live API; false when falling back to fixtures */
  fromApi: boolean;
  availability: "ready" | "fixture" | "seed" | "empty" | "error";
  error?: string;
  /** Actual read failure (status, correlation, time) behind an `error` result. */
  failure?: OperatorLoadFailure;
  /**
   * Sections whose own read failed while the required reads succeeded. Their
   * arrays are empty because they are unread, not because the API said so.
   */
  sectionFailures?: Partial<Record<GrowthSectionKey, OperatorLoadFailure>>;
};

type GrowthRead<T> =
  | { ok: true; body: T; raw: unknown; response: Response }
  | { ok: false; failure: OperatorLoadFailure; raw?: unknown };

/** A 2xx reply that cannot be used as verified data, with its actual status, correlation and time. */
function unusableReplyFailure(response: Response, label: string, correlationId: string, reason: string): OperatorLoadFailure {
  return {
    correlationId: response.headers?.get?.("x-correlation-id") ?? correlationId,
    httpStatus: response.status,
    kind: "unknown",
    occurredAt: new Date().toISOString(),
    technicalDetail: `${label} returned ${response.status} ${reason}`,
  };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function hasId(value: unknown, field: string): boolean {
  return isRecord(value) && typeof value[field] === "string" && (value[field] as string).trim().length > 0;
}

const isText = (value: unknown): value is string => typeof value === "string";
const isFiniteNumber = (value: unknown): value is number => typeof value === "number" && Number.isFinite(value);
const isTextOrNumber = (value: unknown) => isText(value) || isFiniteNumber(value);
const isTextList = (value: unknown) => Array.isArray(value) && value.every(isText);
/** Legal null/absent optional fields stay accepted; only a present value of the wrong type is malformed. */
const optional = (check: (value: unknown) => boolean) => (value: unknown) =>
  value === undefined || value === null || check(value);
const fieldsMatch = (row: Record<string, unknown>, fields: Record<string, (value: unknown) => boolean>) =>
  Object.entries(fields).every(([field, check]) => check(row[field]));

/**
 * Status plus the fields the existing header renders. The canonical payload
 * may carry a null updatedAt and null modelVersion; neither is filled in.
 */
function isFreshnessBody(body: unknown): body is GrowthFreshness {
  return hasId(body, "status") && isRecord(body) &&
    fieldsMatch(body, { updatedAt: optional(isText), modelVersion: optional(isText) });
}

/** Identity plus every segment field the existing selection, builder and segment cards render. */
function isSegmentRow(row: unknown): boolean {
  return hasId(row, "id") && isRecord(row) && isText(row.name) &&
    fieldsMatch(row, {
      storeId: optional(isText), definition: optional(isText), storeCount: optional(isFiniteNumber),
      revenueShare: optional(isText), trend: optional(isText), opportunity: optional(isText),
      dataStatus: optional(isText),
    });
}

const OBSERVATION_STATUSES = new Set(["MATURE", "OBSERVING", "UNAVAILABLE"]);

/**
 * The server-recorded observation window: an UNAVAILABLE clock carries null
 * anchors, a recorded one carries typed times and a day count. Absent anchors
 * stay unknown and keep the window immature; they are never filled in.
 */
function isObservationWindow(value: unknown): boolean {
  return isRecord(value) && isText(value.status) && OBSERVATION_STATUSES.has(value.status) &&
    fieldsMatch(value, {
      startedAt: optional(isText), endsAt: optional(isText),
      days: optional(isFiniteNumber), observedAt: optional(isText),
    });
}

const AD_LIFT_STATUSES = new Set(["AVAILABLE", "UNAVAILABLE"]);
const AD_LIFT_MATURITY_STATUSES = new Set(["MATURE", "IMMATURE", "UNAVAILABLE"]);
const isBoolean = (value: unknown): value is boolean => typeof value === "boolean";

function isAdLiftReadback(value: unknown): boolean {
  return isRecord(value) && isText(value.status) && AD_LIFT_STATUSES.has(value.status) &&
    fieldsMatch(value, {
      campaignId: optional(isText),
      jobId: optional(isText),
      jobStatus: optional(isText),
      reportId: optional(isText),
      reportVersion: optional(isFiniteNumber),
      interventionId: optional(isText),
      maturityStatus: optional((v) => isText(v) && AD_LIFT_MATURITY_STATUSES.has(v)),
      observationMature: optional(isBoolean),
      outcomeQualified: optional(isBoolean),
      disqualificationReasons: optional(isTextList),
      mismatchReasons: optional(isTextList),
      effectiveControlCount: optional(isFiniteNumber),
      preTrendStatus: optional(isText),
      placeboStatus: optional(isText),
      incrementalRevenue: optional(isFiniteNumber),
      incrementalGrossMargin: optional(isFiniteNumber),
      iromi: optional(isFiniteNumber),
      evidenceLevel: optional(isText),
      evidenceAssessable: optional(isBoolean),
      causalClaimAllowed: optional(isBoolean),
      uncertaintyReasons: optional(isTextList),
      controlStoreIds: optional(isTextList),
      treatmentStoreIds: optional(isTextList),
      sourceSnapshotIds: optional(isTextList),
      banditEnabled: optional(isBoolean),
    });
}

/** Fields the existing action list, detail, closeout and kind classification read from each row. */
function isActionRow(row: unknown): row is GrowthItem {
  return hasId(row, "id") && hasId(row, "segmentId") && hasId(row, "status") &&
    isRecord(row) && isText(row.name) && hasId(row.audit, "decisionId") &&
    fieldsMatch(row, {
      kind: optional(isText), sourceRecommendationId: optional(isText),
      campaignId: optional(isText), adliftJobId: optional(isText), interventionId: optional(isText),
      adliftReportId: optional(isText), adliftReportVersion: optional(isFiniteNumber),
      adlift: optional(isAdLiftReadback),
      objective: optional(isText), observationWindow: optional(isText),
      rationale: optional(isText), rollbackPlan: optional(isText),
      store: optional(isText), channel: optional(isText), evidenceLevel: optional(isText),
      // A target is required; an observed lift is required and null only while unobserved.
      targetLift: isFiniteNumber, observedLift: (value) => value === null || isFiniteNumber(value),
      budget: optional(isFiniteNumber), approvalId: optional(isText),
      observation: optional(isObservationWindow),
    }) &&
    fieldsMatch(row.audit as Record<string, unknown>, {
      modelVersion: optional(isText), featureSnapshotTime: optional(isText),
      policyVersion: optional((value) => isText(value) || isTextList(value)),
    });
}

/** Fields normalizePriceRecommendation and the existing PriceOps table read from each row. */
function isRecommendationRow(row: unknown): boolean {
  return hasId(row, "id") && hasId(row, "segmentId") && isRecord(row) &&
    fieldsMatch(row, {
      title: optional(isText), planId: optional(isText), itemId: optional(isText),
      currentPrice: optional(isTextOrNumber), candidatePrice: optional(isTextOrNumber),
      recommendedPrice: optional(isTextOrNumber), constraintStatus: optional(isText),
      constraintDetail: optional(isText), bindingConstraints: optional(isTextList),
      decisionStatus: optional(isText), store: optional(isText), storeId: optional(isText),
      window: optional(isText), expectedUtilization: optional(isText), marginRisk: optional(isText),
      riskLevel: optional(isText), rollbackCondition: optional(isText), linkedActionId: optional(isText),
      confidence: optional(isText),
    });
}

/** A list reply is verified only when every row is usable; one bad row makes the whole read malformed. */
function parseList<T>(isRow: (row: unknown) => boolean, normalize: (row: never) => T = (row) => row) {
  return (body: unknown): { items: T[] } | null =>
    isRecord(body) && Array.isArray(body.items) && body.items.every(isRow)
      ? { items: body.items.map((row) => normalize(row as never)) }
      : null;
}

/**
 * Read one Growth endpoint through the shared transport. A refused reply keeps
 * its actual status and envelope; a 2xx reply that does not parse into usable
 * rows (including a row its normalizer cannot read) is a malformed read of that
 * endpoint with the actual status, correlation and time, never an empty one.
 */
async function readGrowth<T>(
  label: string,
  path: string,
  correlationId: string,
  parse: (body: unknown) => T | null,
  roleId?: string | null,
): Promise<GrowthRead<T>> {
  const result = await growthRequest(path, {
    correlationId,
    roleId,
    headers: { "X-Correlation-Id": correlationId },
  });
  if (result.kind === "failed") {
    const failure = operatorLoadFailureFromError(result.error, label, correlationId);
    // A body that failed mid-read still had a reply: keep its actual status and correlation.
    return {
      ok: false,
      failure: result.response
        ? {
            ...failure,
            correlationId: result.response.headers?.get?.("x-correlation-id") ?? correlationId,
            httpStatus: result.response.status,
          }
        : failure,
    };
  }
  if (!result.response.ok) {
    return { ok: false, failure: await operatorLoadFailureFromResponse(result.response, label, correlationId) };
  }
  let body: T | null = null;
  if (result.parsed) {
    try {
      body = parse(result.body);
    } catch {
      body = null;
    }
  }
  if (body === null) {
    return {
      ok: false,
      ...(result.parsed ? { raw: result.body } : {}),
      failure: unusableReplyFailure(result.response, label, correlationId, "without a valid Growth payload"),
    };
  }
  return { ok: true, body, raw: result.body, response: result.response };
}

/**
 * A canonical snapshot only returns recommendations and actions of visible
 * segments. Rows outside the verified segment list mean the independent reads
 * straddled a source or scope change, so that section is an inconsistent read
 * (retryable) and none of its rows is offered for a mutation.
 */
function withinVisibleSegments<T extends { segmentId: string }>(
  read: GrowthRead<{ items: T[] }>,
  visibleSegmentIds: ReadonlySet<string>,
  label: string,
  correlationId: string,
): GrowthRead<{ items: T[] }> {
  if (!read.ok || read.body.items.every((row) => visibleSegmentIds.has(row.segmentId))) return read;
  return {
    ok: false,
    raw: read.raw,
    failure: unusableReplyFailure(read.response, label, correlationId, "rows outside the visible segments"),
  };
}

function unavailableGrowthData(
  availability: "seed" | "empty" | "error",
  error: string,
  failure?: OperatorLoadFailure,
): GrowthApiData {
  return {
    freshness: null,
    segments: [],
    recommendations: [],
    items: [],
    fromApi: false,
    availability,
    error,
    ...(failure ? { failure } : {}),
  };
}

/**
 * Fetch all Growth workspace data from /api/v1/operator/growth/*.
 *
 * Production classifies each read: an authentication or permission refusal
 * or a 503 source/scope unavailability on any read, or a failed
 * freshness/segment read, closes the whole workspace with that read's actual
 * failure. Seed/fixture payloads are rejected. Empty recommendation or action
 * lists are verified data (a canonical plan without an optimization has no
 * recommendation yet); any other failed recommendation or action read,
 * including rows outside the visible segments, is isolated to that section. Local and test callers may retain
 * the embedded fixture fallback whenever a read is incomplete.
 *
 * Called from server components (Next.js server-side fetch) or from
 * client-side hooks when live refresh is needed.
 */
export async function fetchGrowthApiData(params: {
  segmentId?: string;
} = {}, options: {
  allowFixtureFallback?: boolean;
  roleId?: string | null;
} = {}): Promise<GrowthApiData> {
  const allowFixtureFallback =
    options.allowFixtureFallback ?? operatorFixturesAllowed();
  const correlationId = newCorrelationId();
  const segmentQuery = params.segmentId
    ? `?segment_id=${encodeURIComponent(params.segmentId)}`
    : "";

  try {
    const [freshnessRes, segmentsRes, recommendationsReply, actionsReply] = await Promise.all([
      readGrowth("growth freshness", "/freshness", correlationId,
        (body) => (isFreshnessBody(body) ? body : null), options.roleId),
      readGrowth("growth segments", "/segments", correlationId, parseList<GrowthSegment>(isSegmentRow), options.roleId),
      readGrowth("growth recommendations", `/recommendations${segmentQuery}`, correlationId,
        parseList(isRecommendationRow, normalizePriceRecommendation), options.roleId),
      readGrowth("growth actions", `/actions${segmentQuery}`, correlationId, parseList<GrowthItem>(isActionRow), options.roleId),
    ]);
    const visibleSegmentIds = new Set(segmentsRes.ok ? segmentsRes.body.items.map((segment) => segment.id) : []);
    const recommendationsRes = withinVisibleSegments(recommendationsReply, visibleSegmentIds, "growth recommendations", correlationId);
    const actionsRes = withinVisibleSegments(actionsReply, visibleSegmentIds, "growth actions", correlationId);
    const reads = [freshnessRes, segmentsRes, recommendationsRes, actionsRes];
    const failures = reads.flatMap((read) => (read.ok ? [] : [read.failure]));
    // Seed/fixture markers are checked on every 2xx reply, including malformed ones.
    const replies = reads.flatMap((read) => (read.raw === undefined ? [] : [read.raw]));

    if (!allowFixtureFallback) {
      // Identity and permission refusals are authoritative for the whole workspace.
      const authFailure =
        failures.find((failure) => failure.kind === "unauthenticated") ??
        failures.find((failure) => failure.kind === "forbidden");
      if (authFailure) {
        return unavailableGrowthData("error", authFailure.technicalDetail ?? authFailure.kind, authFailure);
      }
      // A 503 is the canonical refusal of an unavailable source, scope owner or
      // identity dependency (API and Web BFF alike). Every Growth read shares
      // that boundary, so one section reporting it closes the whole workspace
      // and no write is offered on the other, seemingly verified reads.
      const sourceFailure = failures.find((failure) => failure.httpStatus === 503);
      if (sourceFailure) {
        return unavailableGrowthData("error", sourceFailure.technicalDetail ?? sourceFailure.kind, sourceFailure);
      }
      // Freshness and segments define the source and every draft target.
      const requiredFailure = !freshnessRes.ok ? freshnessRes.failure : !segmentsRes.ok ? segmentsRes.failure : null;
      if (requiredFailure) {
        return unavailableGrowthData("error", requiredFailure.technicalDetail ?? requiredFailure.kind, requiredFailure);
      }
    }

    if (payloadContainsSeedData(replies)) {
      if (!allowFixtureFallback) {
        return unavailableGrowthData("seed", "Growth API returned seed, fixture, or mock data.");
      }
    } else if (freshnessRes.ok && segmentsRes.ok && (!allowFixtureFallback || failures.length === 0)) {
      const segments = segmentsRes.body.items;
      const recommendations = recommendationsRes.ok ? recommendationsRes.body.items : [];
      const items = actionsRes.ok ? actionsRes.body.items : [];
      const sectionFailures: Partial<Record<GrowthSectionKey, OperatorLoadFailure>> = {
        ...(recommendationsRes.ok ? {} : { recommendations: recommendationsRes.failure }),
        ...(actionsRes.ok ? {} : { actions: actionsRes.failure }),
      };
      const verifiedAllEmpty = failures.length === 0 &&
        segments.length === 0 && recommendations.length === 0 && items.length === 0;
      if (verifiedAllEmpty && !allowFixtureFallback) {
        return unavailableGrowthData("empty", "Growth API returned no visible segment, recommendation, or action in the current scope.");
      }
      if (!verifiedAllEmpty) {
        return {
          freshness: freshnessRes.body,
          segments,
          recommendations,
          items,
          fromApi: true,
          availability: "ready",
          ...(failures.length > 0 ? { sectionFailures } : {}),
        };
      }
    }
  } catch (error) {
    if (!allowFixtureFallback) {
      const failure = operatorLoadFailureFromError(error, "growth workspace", correlationId);
      return unavailableGrowthData("error", failure.technicalDetail ?? failure.kind, failure);
    }
  }

  const recommendations = params.segmentId
    ? PRICEOPS_RECOMMENDATIONS.filter((r) => r.segmentId === params.segmentId)
    : PRICEOPS_RECOMMENDATIONS;
  const items = params.segmentId
    ? GROWTH_ITEMS.filter((i) => i.segmentId === params.segmentId)
    : GROWTH_ITEMS;

  return {
    freshness: FIXTURE_FRESHNESS,
    segments: SEGMENTS,
    recommendations,
    items,
    fromApi: false,
    availability: "fixture",
  };
}

// ---------------------------------------------------------------------------
// Domain logic (pure, unchanged from ODP-OC-FE-03)
// ---------------------------------------------------------------------------

/** Statuses whose observation window has matured enough to judge an outcome. */
const OUTCOME_STAGES: GrowthStatus[] = ["OUTCOME_READY", "CLOSED"];

/**
 * 成效判斷 — classify the observed effectiveness of a growth action.
 *
 * Rules (deterministic, evidence-aware):
 *   - window not matured / no observation → PENDING
 *   - non-positive observed lift          → INEFFECTIVE
 *   - evidence below CAUSAL_MIN_EVIDENCE, or never rated at all, or positive
 *     but below target                    → INCONCLUSIVE
 *   - met target with adequate evidence   → EFFECTIVE
 */
export function hasMatureGrowthObservation(item: GrowthItem): boolean {
  const window = item.observation;
  if (!window || window.status !== "MATURE" || !Number.isInteger(window.days)
      || window.days === null || window.days < 1 || window.days > 365
      || !window.startedAt || !window.endsAt) return false;
  const start = Date.parse(window.startedAt);
  const end = Date.parse(window.endsAt);
  const observed = Date.parse(window.observedAt);
  return Number.isFinite(start) && Number.isFinite(end) && Number.isFinite(observed)
    && end - start === window.days * 86_400_000 && observed >= end;
}

/**
 * Read persisted AdLift report and/or job receipt from the EXISTING AdLift API
 * endpoints (`/api/v1/adlift/reports/{campaignId}` and
 * `/api/v1/adlift/incrementality-jobs/{jobId}`). Never returns demo fixtures.
 */
export async function fetchAdLiftReadbackForAction(params: {
  campaignId?: string | null;
  jobId?: string | null;
  interventionId?: string | null;
  reportId?: string | null;
  reportVersion?: number | null;
  roleId?: string | null;
  correlationId?: string;
}): Promise<GrowthAdLiftReadback> {
  const campaignId = params.campaignId?.trim() || null;
  const jobId = params.jobId?.trim() || null;
  const pinnedReportId = params.reportId?.trim() || null;
  const pinnedReportVersion =
    typeof params.reportVersion === "number" && Number.isInteger(params.reportVersion) && params.reportVersion >= 1
      ? params.reportVersion
      : null;
  const correlationId = params.correlationId ?? newCorrelationId();
  const headers = {
    "Content-Type": "application/json",
    "X-Correlation-Id": correlationId,
    ...operatorSecurityHeaders(params.roleId),
  };

  let reportJson: Record<string, unknown> | null = null;
  let jobJson: Record<string, unknown> | null = null;
  let jobStatus: string | null = null;

  const requests: Promise<void>[] = [];
  if (campaignId) {
    requests.push(
      fetch(`/api/v1/adlift/reports/${encodeURIComponent(campaignId)}`, { method: "GET", headers })
        .then(async (res) => {
          if (!res.ok) return;
          const body = await res.json();
          if (isRecord(body) && typeof body.report_id === "string") {
            reportJson = body;
          }
        })
        .catch(() => {}),
    );
  }
  if (jobId) {
    requests.push(
      fetch(`/api/v1/adlift/incrementality-jobs/${encodeURIComponent(jobId)}`, { method: "GET", headers })
        .then(async (res) => {
          if (!res.ok) return;
          const body = await res.json();
          if (isRecord(body)) {
            jobJson = body;
            jobStatus = typeof body.status === "string" ? body.status : "succeeded";
          }
        })
        .catch(() => {}),
    );
  }
  await Promise.all(requests);

  const jobReports = jobJson && Array.isArray((jobJson as Record<string, unknown>).reports)
    ? ((jobJson as Record<string, unknown>).reports as unknown[]).filter(isRecord)
    : [];
  const matchedJobReport = campaignId
    ? jobReports.find((r) => r.campaign_id === campaignId) ?? null
    : jobReports.length === 1
      ? jobReports[0]
      : null;

  const mismatchReasons: string[] = [];
  if (jobJson) {
    if (campaignId && !matchedJobReport) {
      mismatchReasons.push("job_campaign_mismatch");
    } else if (!campaignId && jobReports.length !== 1) {
      mismatchReasons.push("job_campaign_ambiguous");
    }
  }
  const reportObj = reportJson as Record<string, unknown> | null;
  if (reportObj && campaignId && reportObj.campaign_id !== campaignId) {
    mismatchReasons.push("report_campaign_mismatch");
  }
  if (reportObj && matchedJobReport) {
    if (reportObj.campaign_id !== matchedJobReport.campaign_id) {
      mismatchReasons.push("report_campaign_mismatch");
    }
    if (
      reportObj.report_id !== matchedJobReport.report_id ||
      reportObj.report_version !== matchedJobReport.report_version
    ) {
      mismatchReasons.push("report_version_mismatch");
    }
  }
  const candidateReport = (reportObj ?? matchedJobReport) as Record<string, unknown> | null;
  if (candidateReport) {
    if (pinnedReportId && candidateReport.report_id !== pinnedReportId) {
      mismatchReasons.push("report_version_mismatch");
    }
    if (pinnedReportVersion !== null && candidateReport.report_version !== pinnedReportVersion) {
      mismatchReasons.push("report_version_mismatch");
    }
  }

  const effectiveReport = mismatchReasons.length > 0 ? null : candidateReport;
  const resolvedCampaignId = campaignId ?? (effectiveReport && typeof effectiveReport.campaign_id === "string" ? effectiveReport.campaign_id : null);

  if (mismatchReasons.length > 0 || (!effectiveReport && !jobJson)) {
    return {
      status: "UNAVAILABLE",
      campaignId: resolvedCampaignId,
      jobId,
      jobStatus: null,
      reportId: null,
      reportVersion: null,
      interventionId: params.interventionId ?? null,
      reportEndpoint: resolvedCampaignId && mismatchReasons.length === 0 ? `/api/v1/adlift/reports/${resolvedCampaignId}` : null,
      jobEndpoint: jobId && mismatchReasons.length === 0 ? `/api/v1/adlift/incrementality-jobs/${jobId}` : null,
      dataSource: "SIMULATED",
      banditEnabled: false,
      maturityStatus: "UNAVAILABLE",
      observationMature: null,
      outcomeQualified: mismatchReasons.length > 0 ? false : null,
      causalClaimAllowed: mismatchReasons.length > 0 ? false : null,
      disqualificationReasons: mismatchReasons,
      mismatchReasons,
    };
  }

  const controlIds = effectiveReport && Array.isArray(effectiveReport.control_store_ids)
    ? effectiveReport.control_store_ids.filter(isText)
    : [];
  const placebo = effectiveReport && isRecord(effectiveReport.placebo_test) ? effectiveReport.placebo_test : null;
  const effCount = effectiveReport && isFiniteNumber(effectiveReport.effective_control_count)
    ? effectiveReport.effective_control_count
    : controlIds.length;

  return {
    status: "AVAILABLE",
    campaignId: resolvedCampaignId,
    jobId,
    jobStatus,
    reportId: effectiveReport && isText(effectiveReport.report_id) ? effectiveReport.report_id : null,
    reportVersion: effectiveReport && isFiniteNumber(effectiveReport.report_version) ? effectiveReport.report_version : null,
    interventionId: params.interventionId ?? null,
    reportEndpoint: resolvedCampaignId ? `/api/v1/adlift/reports/${resolvedCampaignId}` : null,
    jobEndpoint: jobId ? `/api/v1/adlift/incrementality-jobs/${jobId}` : null,
    dataSource: "SIMULATED",
    banditEnabled: false,
    maturityStatus: "UNAVAILABLE",
    observationMature: null,
    outcomeQualified: null,
    disqualificationReasons: [],
    measurementMethod: effectiveReport && isText(effectiveReport.measurement_method) ? effectiveReport.measurement_method : null,
    matchingMode: effectiveReport && isText(effectiveReport.matching_mode) ? effectiveReport.matching_mode : null,
    treatmentStoreIds: effectiveReport && Array.isArray(effectiveReport.treatment_store_ids)
      ? effectiveReport.treatment_store_ids.filter(isText)
      : [],
    controlStoreIds: controlIds,
    effectiveControlCount: effCount,
    preTrendStatus: effectiveReport && isText(effectiveReport.pre_trend_status) ? effectiveReport.pre_trend_status : null,
    placeboStatus: placebo && isText(placebo.status) ? placebo.status : null,
    incrementalRevenue: effectiveReport && isFiniteNumber(effectiveReport.incremental_revenue) ? effectiveReport.incremental_revenue : null,
    incrementalGrossMargin: effectiveReport && isFiniteNumber(effectiveReport.incremental_gross_margin) ? effectiveReport.incremental_gross_margin : null,
    surfaceRevenue: effectiveReport && isFiniteNumber(effectiveReport.surface_revenue) ? effectiveReport.surface_revenue : null,
    iromi: effectiveReport && isFiniteNumber(effectiveReport.iromi) ? effectiveReport.iromi : null,
    evidenceLevel: effectiveReport && isText(effectiveReport.evidence_level) ? effectiveReport.evidence_level : null,
    evidenceAssessable: effectiveReport && isBoolean(effectiveReport.evidence_assessable) ? effectiveReport.evidence_assessable : null,
    causalClaimAllowed: effectiveReport && isBoolean(effectiveReport.causal_claim_allowed) ? effectiveReport.causal_claim_allowed : null,
    recommendation: effectiveReport && isText(effectiveReport.recommendation) ? effectiveReport.recommendation : null,
    uncertaintyReasons: effectiveReport && Array.isArray(effectiveReport.uncertainty_reasons)
      ? effectiveReport.uncertainty_reasons.filter(isText)
      : [],
    matchingBalance: effectiveReport && isRecord(effectiveReport.matching_balance)
      ? (effectiveReport.matching_balance as unknown as AdLiftMatchingBalance)
      : null,
    controlCandidates: effectiveReport && Array.isArray(effectiveReport.control_candidates)
      ? (effectiveReport.control_candidates as unknown as AdLiftControlCandidate[])
      : [],
    sourceSnapshotIds: effectiveReport && Array.isArray(effectiveReport.source_snapshot_ids)
      ? effectiveReport.source_snapshot_ids.filter(isText)
      : [],
    modelVersion: effectiveReport && isText(effectiveReport.model_version) ? effectiveReport.model_version : null,
    featureVersion: effectiveReport && isText(effectiveReport.feature_version) ? effectiveReport.feature_version : null,
    policyVersion: effectiveReport && isText(effectiveReport.policy_version) ? effectiveReport.policy_version : null,
    generatedAt: effectiveReport && isText(effectiveReport.generated_at) ? effectiveReport.generated_at : null,
  };
}

export function judgeEffectiveness(item: GrowthItem): GrowthOutcome {
  if (item.adlift) {
    if (item.adlift.maturityStatus !== "MATURE" || item.adlift.observationMature === false) {
      return "PENDING";
    }
    if (
      item.adlift.status !== "AVAILABLE" ||
      (item.adlift.effectiveControlCount ?? 0) <= 0 ||
      item.adlift.causalClaimAllowed === false ||
      (item.adlift.uncertaintyReasons?.length ?? 0) > 0 ||
      item.adlift.outcomeQualified === false
    ) {
      return "INCONCLUSIVE";
    }
  }
  if (!hasMatureGrowthObservation(item) || !OUTCOME_STAGES.includes(item.status) || item.observedLift === null) {
    return "PENDING";
  }
  if (item.observedLift <= 0) {
    return "INEFFECTIVE";
  }
  if (!meetsCausalThreshold(item.evidenceLevel) || item.observedLift < item.targetLift) {
    return "INCONCLUSIVE";
  }
  return "EFFECTIVE";
}

export type CloseoutRequiredAction =
  | "CLOSE"
  | "ROLLBACK"
  | "CONTINUE_OBSERVATION"
  | "STRENGTHEN_EVIDENCE";

export type CloseoutGate = {
  outcome: GrowthOutcome;
  canClose: boolean;
  requiredAction: CloseoutRequiredAction;
  reason: string;
};

/**
 * Closeout gate — encodes the product rule 「無效活動不可直接結案」.
 *
 * Only an EFFECTIVE, matured action may be closed directly. Ineffective actions
 * must be rolled back / revised first; pending or inconclusive actions must keep
 * observing or strengthen evidence before any closeout is allowed.
 */
export function closeoutGate(item: GrowthItem): CloseoutGate {
  if (item.adlift) {
    if (item.adlift.mismatchReasons?.length) {
      return {
        outcome: "INCONCLUSIVE",
        canClose: false,
        requiredAction: "STRENGTHEN_EVIDENCE",
        reason: "AdLift 綁定識別或版本不一致，已拒絕宣稱有效或結案。",
      };
    }
    if (item.adlift.maturityStatus !== "MATURE" || item.adlift.observationMature === false) {
      return {
        outcome: "PENDING",
        canClose: false,
        requiredAction: "CONTINUE_OBSERVATION",
        reason: "觀察窗尚未成熟，無法判定成效，不可結案。",
      };
    }
    if (item.adlift.status !== "AVAILABLE") {
      return {
        outcome: "INCONCLUSIVE",
        canClose: false,
        requiredAction: "STRENGTHEN_EVIDENCE",
        reason: "尚未取得已保存的 AdLift 報表／工作收據，不可宣稱有效或結案。",
      };
    }
    if ((item.adlift.effectiveControlCount ?? 0) <= 0) {
      return {
        outcome: "INCONCLUSIVE",
        canClose: false,
        requiredAction: "STRENGTHEN_EVIDENCE",
        reason: "缺乏有效對照店，不得宣稱有效因果效果或直接結案。",
      };
    }
    if ((item.adlift.uncertaintyReasons?.length ?? 0) > 0) {
      return {
        outcome: "INCONCLUSIVE",
        canClose: false,
        requiredAction: "STRENGTHEN_EVIDENCE",
        reason: "對照情境存在未知事件不確定性，需補強證據，不可直接結案。",
      };
    }
    if (item.adlift.causalClaimAllowed === false || item.adlift.outcomeQualified === false) {
      return {
        outcome: "INCONCLUSIVE",
        canClose: false,
        requiredAction: "STRENGTHEN_EVIDENCE",
        reason: "因果可信度或結果資格不足（未達 L3 或有混雜事件），不可直接結案。",
      };
    }
  }
  const outcome = judgeEffectiveness(item);
  switch (outcome) {
    case "EFFECTIVE":
      return {
        outcome,
        canClose: true,
        requiredAction: "CLOSE",
        reason: "達標且證據充足，可結案並回寫 Label Registry。",
      };
    case "INEFFECTIVE":
      return {
        outcome,
        canClose: false,
        requiredAction: "ROLLBACK",
        reason: "活動無效：必須先執行 rollback 或修正方案，無效活動不可直接結案。",
      };
    case "INCONCLUSIVE":
      return {
        outcome,
        canClose: false,
        requiredAction: "STRENGTHEN_EVIDENCE",
        reason: "未達標或證據不足，需補強對照組/延長觀察後再判定，不可直接結案。",
      };
    default:
      return {
        outcome,
        canClose: false,
        requiredAction: "CONTINUE_OBSERVATION",
        reason: "觀察窗尚未成熟，無法判定成效，不可結案。",
      };
  }
}

export const outcomeLabel: Record<GrowthOutcome, string> = {
  PENDING: "觀察中",
  EFFECTIVE: "有效",
  INEFFECTIVE: "無效",
  INCONCLUSIVE: "待判定",
};

export const outcomeTone: Record<GrowthOutcome, StatusTone> = {
  PENDING: "blue",
  EFFECTIVE: "green",
  INEFFECTIVE: "red",
  INCONCLUSIVE: "orange",
};

export const constraintTone: Record<
  PriceOpsRecommendation["constraintStatus"],
  StatusTone
> = {
  PASS: "green",
  SOFT_WARNING: "orange",
  HARD_CONSTRAINT_FAILED: "red",
};

export const trendLabel: Record<NonNullable<GrowthSegment["trend"]>, string> = {
  up: "↑ 成長",
  flat: "→ 持平",
  down: "↓ 下滑",
};

export const trendTone: Record<NonNullable<GrowthSegment["trend"]>, StatusTone> = {
  up: "green",
  flat: "gray",
  down: "red",
};

export const confidenceTone: Record<ConfidenceLevel, StatusTone> = {
  high: "green",
  medium: "blue",
  low: "orange",
};

/** Format a signed percent for lift display (P50 convention). */
export function formatLift(value: number | null): string {
  if (value === null) {
    return "—（觀察中）";
  }
  const sign = value > 0 ? "+" : "";
  return `${sign}${value.toFixed(1)}%`;
}

export function matchesGrowthStatusFilter(status: string, filter?: string): boolean {
  if (!filter) return true;
  const normalized = status.toUpperCase();
  if (filter === "candidate") return normalized === "SYSTEM_RECOMMENDED";
  if (filter === "draft") return normalized === "DRAFT";
  if (filter === "pending") return normalized === "PENDING_APPROVAL";
  if (filter === "run") return ["APPROVED", "SCHEDULED", "RUNNING", "EXECUTED", "OBSERVING"].includes(normalized);
  if (filter === "out") return ["OUTCOME_READY", "INEFFECTIVE", "CLOSED"].includes(normalized);
  return true;
}

/** Existing display classification for actions predating explicit entry kinds. */
export function growthItemKind(item: GrowthItem): GrowthActionKind {
  if (item.kind) return item.kind;
  if (item.sourceRecommendationId) return "priceops";
  if (item.name.includes("AdLift") || item.name.includes("廣告")) return "adlift";
  if (item.name.includes("優惠券")) return "coupon";
  if (item.name.includes("召回")) return "winback";
  return "offpeak";
}

export type GrowthViewModel = {
  segments: GrowthSegment[];
  recommendations: PriceOpsRecommendation[];
  items: GrowthItem[];
  selectedSegment: GrowthSegment | null;
  selectedItem: GrowthItem | null;
  selectedItemGate: CloseoutGate | null;
  draftRecommendation: PriceOpsRecommendation | null;
  summary: {
    segmentCount: number;
    activeCount: number;
    effectiveCount: number;
    blockedCloseoutCount: number;
  };
  /** Metadata about whether data came from the live API or fixtures. */
  dataSource: "api" | "fixture";
};

/**
 * Build the workspace view model from URL-synced selection params and
 * pre-fetched API data.
 *
 * When called without `apiData`, falls back to embedded fixtures (backwards
 * compatible with existing synchronous callers and tests).
 */
export function buildGrowthViewModel(
  params: {
    segmentId?: string;
    itemId?: string;
    draftId?: string;
    kindFilter?: string;
    statusFilter?: string;
  },
  apiData?: GrowthApiData,
): GrowthViewModel {
  const allSegments = apiData?.segments ?? SEGMENTS;
  const allItems = apiData?.items ?? GROWTH_ITEMS;
  const allRecommendations = apiData?.recommendations ?? PRICEOPS_RECOMMENDATIONS;

  const selectedSegment =
    allSegments.find((segment) => segment.id === params.segmentId) ?? null;

  const recommendations = params.segmentId
    ? allRecommendations.filter((rec) => selectedSegment && rec.segmentId === selectedSegment.id)
    : allRecommendations;

  const items = params.segmentId
    ? allItems.filter((item) => selectedSegment && item.segmentId === selectedSegment.id)
    : allItems;

  const selectedItem = params.itemId
    ? items.find((item) => item.id === params.itemId) ?? null
    : items.find((item) =>
        (!params.kindFilter || growthItemKind(item) === params.kindFilter) &&
        matchesGrowthStatusFilter(item.status, params.statusFilter),
      ) ?? null;

  const draftRecommendation = params.draftId
    ? recommendations.find((rec) => rec.id === params.draftId) ?? null
    : null;

  const activeStatuses: GrowthStatus[] = [
    "APPROVED",
    "EXECUTED",
    "OBSERVING",
    "OUTCOME_READY",
  ];

  return {
    segments: allSegments,
    recommendations,
    items,
    selectedSegment,
    selectedItem,
    selectedItemGate: selectedItem ? closeoutGate(selectedItem) : null,
    draftRecommendation,
    dataSource: apiData?.fromApi ? "api" : "fixture",
    summary: {
      segmentCount: allSegments.length,
      activeCount: allItems.filter((item) =>
        activeStatuses.includes(item.status),
      ).length,
      effectiveCount: allItems.filter(
        (item) => judgeEffectiveness(item) === "EFFECTIVE",
      ).length,
      blockedCloseoutCount: allItems.filter((item) => {
        const gate = closeoutGate(item);
        return item.status === "OUTCOME_READY" && !gate.canClose;
      }).length,
    },
  };
}
