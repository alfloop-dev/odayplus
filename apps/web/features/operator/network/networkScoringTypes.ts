// Types for the R4 Network SiteScore scoring surface served by
// /api/v1/operator/network-scoring. They mirror NetworkScoringService's JSON
// so CandidatePanel / SiteScorePanel / ComparePanel can render the data-gate,
// scorecards, and Compare recommendation without re-deriving them client-side.

export type ScoreRecommendation = "GO" | "WAIT" | "REJECT" | "INVESTIGATE";

export type ScoringGateCheck = {
  key: string;
  label: string;
  state: "ok" | "warn" | "fail";
  note: string;
};

export type ScoringGate = {
  state: string;
  passed: boolean;
  missing: string[];
  otherMissing: string[];
  blockNote: string;
  checks: ScoringGateCheck[];
  okCount: number;
  totalCount: number;
};

export type CandidateReadField = {
  value: string | number | string[] | null;
  unit: string | null;
  availability: "recorded" | "unmeasured" | "denied" | "invalid";
  reason: string | null;
  provenance: {
    recordType: string;
    recordId: string;
    fieldPath: string;
    snapshotId: string | null;
    measurementStatus?: string;
  };
};

export type CandidateReadEvidence = {
  source: "canonical";
  candidateId: string;
  listingId: string;
  addressId: string;
  datasetSnapshotId: string | null;
  fields: Record<"address" | "geocode" | "rent" | "area" | "floor" | "hardRule" | "sourceConfidence", CandidateReadField>;
};

export type CurrentScoreAdmission = {
  candidateId: string;
  listingId: string;
  addressId: string;
  checkedAt: string | null;
  currentInputs: { state: "verified" | "blocked" | "unverified"; reasonCode: string | null };
  source: CurrentScoreAdmission["currentInputs"] & {
    jobId?: string; intakeId?: string; promotionDecisionId?: string;
  };
  pit: CurrentScoreAdmission["currentInputs"];
  model: CurrentScoreAdmission["currentInputs"];
};

// A future producer can supply these reads without turning model outcomes or
// comparison membership into a persisted human workflow state.
export type CandidateWorkflowStage = "scoring" | "shortlisted" | "pendingreview" | "approved" | "rejected" | "onhold";
export type CandidateWorkflowRead = {
  source: "canonical";
  candidateId: string;
  availability: "recorded" | "unavailable" | "denied" | "conflict";
  matches: boolean | null;
  producer: string;
  recordId: string | null;
  status: string | null;
  reason: string | null;
};

// Read identities derived from already authorized snapshots. A historical
// decision never replaces the latest report expectation or grants approval.
export type CandidateReviewReadTarget = {
  candidateId: string;
  listingId: string;
  reviewId: string;
  reportId: string;
  reportVersion: number;
  latestReportId: string | null;
  latestReportVersion: number | null;
  generation: number;
  relation: "current" | "historical";
};
export type CandidateNativeStage = "needdata" | "ready" | "scoring" | "evaluated" | "pendingreview" | "approved" | "rejected" | "onhold";
export type CandidateReadAvailability = "recorded" | "absent" | "unavailable" | "conflict";
export type CandidateDataReadinessRead = {
  availability: Exclude<CandidateReadAvailability, "absent">;
  state: string | null; passed: boolean | null; reason: string;
};
export type CandidateScoreReportRead = {
  availability: CandidateReadAvailability;
  reportId: string | null; reportVersion: number | null;
  sitescoreRunId: string | null; modelVersion: string | null; reason: string;
};
export type CandidateReviewDecisionRead = {
  availability: CandidateReadAvailability;
  decisionId: string | null; decisionVersion: number | null;
  status: string | null; networkAction: string | null; approvalId: string | null;
  reportId: string | null; reportVersion: number | null; reason: string;
};
export type CandidateNativeWorkflowRead = {
  candidateId: string;
  stage: CandidateNativeStage | null;
  availability: "recorded" | "unavailable" | "conflict";
  lifecycle: string | null;
  reason: string;
  review: CandidateReviewReadTarget | null;
  scoreJob?: import("./candidateScoreJobs").CandidateScoreJobRead;
  dataReadiness?: CandidateDataReadinessRead;
  scoreReport?: CandidateScoreReportRead;
  reviewDecision?: CandidateReviewDecisionRead;
};
export type CandidateNativeWorkflowReads = Readonly<Record<string, CandidateNativeWorkflowRead>>;

export type ScoringCandidate = {
  id: string;
  listingId?: string | null;
  heatZoneId: string;
  title: string;
  zoneLabel: string;
  address: string | null;
  district?: string;
  modelVersion: string | null;
  datasetSnapshotId: string;
  stage: string;
  canonicalSiteStatus?: string | null;
  gate: ScoringGate;
  scored: boolean;
  score: number | null;
  recommendation: ScoreRecommendation | null;
  reviewId?: string | null;
  inCompare: boolean;
  readEvidence?: CandidateReadEvidence;
  currentAdmission?: CurrentScoreAdmission;
  pipelineEvidence?: Partial<Record<CandidateWorkflowStage, CandidateWorkflowRead>>;
};

export type RevenueValue = number | { p10: number; p50: number; p90: number } | null;

export type SiteScoreV3Components = {
  demand_score: number;
  format_score: number;
  ramp_score: number;
  cannibalization_score: number;
  economics_score: number;
  policy_score: number;
};

export type SiteScoreV3Read = {
  documentId?: string | null;
  manifestId?: string | null;
  contractVersion?: string | null;
  decision?: string | null;
  readiness?: string | null;
  availability?: string | null;
  components?: SiteScoreV3Components | null;
  reasons?: string[];
  sourceMarketContextSha256?: string | null;
};

export type SiteFeasibilityRead = {
  documentId?: string | null;
  contractVersion?: string | null;
  recommendation?: string | null;
  reasons?: string[];
  approvedSurveyIds?: string[];
  bindingRecommendationAllowed?: boolean | null;
  policyVersion?: string | null;
  sourceMarketContextId?: string | null;
  sourceMarketContextSha256?: string | null;
};

export type SiteEconomicsScenarioRead = {
  scenario_name?: string;
  demand_multiplier?: number | null;
  levered_npv?: number | null;
  levered_irr?: number | null;
  simple_payback_months?: number | null;
  is_payback_censored?: boolean | null;
};

export type SiteEconomicsMetricsRead = {
  levered_npv?: number | null;
  unlevered_npv?: number | null;
  levered_irr?: number | null;
  average_monthly_ebitda?: number | null;
  total_initial_cash_outlay?: number | null;
  simple_payback?: {
    payback_months?: number | null;
    is_censored?: boolean | null;
  } | null;
};

export type SiteEconomicsRead = {
  status?: string | null;
  documentId?: string | null;
  formatCode?: string | null;
  formatVersion?: string | null;
  assumptionVersion?: string | null;
  engineVersion?: string | null;
  recommendation?: string | null;
  reasons?: string[];
  riskFactors?: string[];
  metrics?: SiteEconomicsMetricsRead | null;
  assumptions?: Record<string, unknown> | null;
  scenarios?: Record<string, SiteEconomicsScenarioRead> | null;
  monthlySchedule?: Array<Record<string, unknown>> | null;
  missingFields?: string[];
  errorCode?: string | null;
};

export type MissingDataReasonRead = {
  domain: string;
  field: string;
  code: string;
  reason: string;
};

export type ScoreCard = {
  id: string;
  title: string;
  zoneLabel: string;
  heatZoneId: string;
  score: number | null;
  recommendation: ScoreRecommendation;
  modelVersion: string;
  // Canonical reports carry immutable lineage; legacy visual fixtures omit it.
  reportId?: string;
  reportVersion?: number;
  sitescoreRunId?: string;
  datasetSnapshotId: string;
  generatedAt: string;
  confidence: string | number | null;
  confidenceStatus?: "measured" | "unmeasured";
  payback: string | number | null;
  revenuePath: { m1: RevenueValue; m3: RevenueValue; m6: RevenueValue; m12: RevenueValue };
  band: { p10: string | number; p50: string | number; p90: string | number };
  subScores: {
    rentReasonableness?: string | number | null;
    cannibalization?: string | number | null;
    competition?: string | number | null;
    demand?: string | number | null;
    poiFit?: string | number | null;
    access?: string | number | null;
  };
  capex: string | null;
  rentAssumption: string | null;
  drivers: string[];
  reasons: string[];
  risks: string[];
  conditions: string[];
  conditionTitle: string;
  reviewId?: string | null;
  sitescoreV3?: SiteScoreV3Read;
  feasibility?: SiteFeasibilityRead;
  economics?: SiteEconomicsRead;
  decisionProvenance?: Record<string, unknown>;
  missingDataReasons?: MissingDataReasonRead[];
};

export type BatchResultRow = {
  rank: number | null;
  priority: string | null;
  id: string;
  title: string;
  score: number | null;
  recommendation: ScoreRecommendation;
  m12P50: string | number;
  payback: string | number | null;
  cannibalization: string | number | null;
  inCompare: boolean;
};

export type CompareColumn = {
  id: string;
  title: string;
  priority: string | null;
  recommendation: ScoreRecommendation;
  score: number | null;
  isBest: boolean;
};

export type CompareMetric = {
  key: string;
  label: string;
  values: Array<{ id: string; text: string; isBest: boolean }>;
};

export type CompareRecommendationCard = {
  id: string;
  title: string;
  recommendation: ScoreRecommendation;
  score: number | null;
  text: string;
  why?: string[];
};

export type CompareRecommendation = {
  primary: CompareRecommendationCard;
  alternate: CompareRecommendationCard | null;
  avoid: CompareRecommendationCard | null;
  priorityList: Array<{
    priority: string;
    id: string;
    title: string;
    score: number | null;
    recommendation: ScoreRecommendation;
  }>;
};

export type NetworkScoringCompare = {
  columns: CompareColumn[];
  metrics: CompareMetric[];
  recommendation: CompareRecommendation | null;
  empty: boolean;
};

// Reviewed residual knowledge of the current 2.1.0 configuration: only the
// accepted engineering/fitout residual is known; the rest stays explicit null.
export type NetworkTargetFormatResidual = {
  equipment_salvage_ratio: null; fitout_salvage_ratio: number;
  recover_lease_deposit: null; decommissioning_and_reinstatement_cost: null;
};

// Read-only exact-version registry projection, never report assumptions or
// current scoring admission. Unknown measurements/policies remain explicit.
// 2.0.0 is retained read compatibility only, not a current-calculation fallback.
export type NetworkTargetFormat = {
  format_code: "ODAY_G2";
  format_name: string;
  package_total_untaxed: number;
  unallocated_package_cost: number;
  daily_operating_hours: number;
  machine_mix: { items: Array<{ quantity: number; machine_model: {
    model_id: string; machine_class: "COMBO"; capacity_kg: number;
    unit_capex: number; base_cycle_price: number; cycle_minutes: number;
    useful_life_months: number; residual_value_ratio: number;
    baseline_turns_per_day: number | null; water_liters_per_cycle: number | null;
    electricity_kwh_per_cycle: number | null; gas_kg_per_cycle: number | null;
    detergent_cost_per_cycle: number | null; monthly_maintenance_per_unit: number | null;
  } }> };
  capital_assets: Array<{
    asset_id: string; asset_kind: "PAYMENT_SYSTEM" | "KIOSK" | "VENDING" | "CAMERA_SYSTEM" | "FURNITURE";
    quantity: number; unit_capex: number; useful_life_months: number;
    residual_value_ratio: number; monthly_fixed_operating_cost: number | null;
  }>;
  fitout_spec: { base_fitout_cost: number; fitout_useful_life_months: number };
  utilities_spec: null; maintenance_spec: null; financing_spec: null; tax_spec: null;
  ramp_spec: null; seasonality_spec: null;
} & (
  | { format_version: "2.1.0"; residual_spec: NetworkTargetFormatResidual }
  | { format_version: "2.0.0"; residual_spec: null }
);

export type NetworkScoringSnapshot = {
  source?: "api" | "canonical" | "fixture";
  modelVersion: string | null;
  targetFormat?: NetworkTargetFormat | null;
  candidates: ScoringCandidate[];
  scorecards: ScoreCard[];
  batchResults: BatchResultRow[];
  compare: NetworkScoringCompare;
  compareSet: string[];
  counts?: { candidates: number; scored: number; gateBlocked: number };
  /** The signed-in principal's server-verified grants. A console persona is not
   * one: an executive may select expansion-manager without sitescore EXECUTE. */
  commandPermissions?: { execute: boolean };
};

export function recommendationTone(recommendation: ScoreRecommendation | null): "good" | "watch" | "risk" {
  if (recommendation === "GO") return "good";
  if (recommendation === "REJECT") return "risk";
  return "watch";
}

export type ScoreExecutionContext = {
  tenantId: string;
  candidateSiteId: string;
  reportId: string;
  reportVersion: number;
  jobVersion: number;
  originalJobId: string;
  predecessorJobId: string;
  activeExecutionRequest?: ScoreExecutionReceipt | null;
  /** Failed request the server will never retry because its sources were
   * re-released. Not covered by the context guard: check the receipt first. */
  supersededExecutionRequest?: unknown;
};

export type ScoreExecutionReceipt = {
  source: "canonical";
  created: boolean;
  executionRequestId: string;
  candidateSiteId: string;
  jobId: string;
  status: "QUEUED" | "RUNNING" | "RETRYING" | "SUCCEEDED" | "FAILED" | "DEAD_LETTER" | "CANCELLED";
  actualVersion: number;
  jobVersion: number | null;
  baseReportId: string;
  baseReportVersion: number;
  result: { report_id: string; report_version: number; sitescore_run_id: string; prediction_run_id: string; model_version: string } | null;
  lastError: { code: string; retryable: boolean } | null;
  correlationId: string;
};


/** The current accepted command; shared request GET keeps its original creator/correlation. */
export type ScoreExecutionCommandReceipt = {
  operation: "create" | "retry";
  actorSubjectId: string;
  tenantId: string;
  idempotencyKey: string;
  correlationId: string;
  executionRequestId: string;
  jobId: string;
};

export type ScoreExecutionCommandIntent = Pick<ScoreExecutionCommandReceipt,
  "operation" | "actorSubjectId" | "tenantId" | "idempotencyKey" | "correlationId">;
