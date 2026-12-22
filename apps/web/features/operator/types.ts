import type { WorkflowRecord } from "./storeOpsWorkflowRecords";
import type { OutcomeReviewRecord, ReplyReviewRecord } from "./storeOpsPersistedReviews";
import type { NativeStoreSummary } from "./storeOpsNativeSummary";

import type { NetworkListingReadResponse } from "@oday-plus/openapi-client";

export const OPERATOR_ROLE_IDS = [
  "opsLead",
  "supportLead",
  "facilitiesLead",
  "marketingManager",
  "expansionManager",
  "auditPm",
] as const;

export type OperatorRoleId = (typeof OPERATOR_ROLE_IDS)[number];

export const WORKSPACE_KEYS = ["today", "storeOps", "growth", "network", "govern"] as const;

export type WorkspaceKey = (typeof WORKSPACE_KEYS)[number];

export const ISSUE_STATUSES = [
  "new",
  "triaged",
  "assigned",
  "inprogress",
  "executed",
  "observing",
  "outcomeready",
  "closed",
  "waitingevidence",
  "waitingapproval",
  "escalated",
] as const;

export type IssueStatus = (typeof ISSUE_STATUSES)[number];

export const GROWTH_STATUSES = [
  "candidate",
  "draft",
  "pending",
  "approved",
  "scheduled",
  "running",
  "observing",
  "outcomeready",
  "effective",
  "ineffective",
  "closed",
] as const;

export type GrowthStatus = (typeof GROWTH_STATUSES)[number];

export const LISTING_STATUSES = [
  "new",
  "parsed",
  "geocoded",
  "watching",
  "contacted",
  "visit",
  "candidate",
  "scored",
  "duplicate",
  "hardfail",
  "archived",
  "expired",
] as const;

export type ListingStatus = (typeof LISTING_STATUSES)[number];

export const CANDIDATE_STATUSES = [
  "new",
  "scored",
  "SCORING_FAILED",
  "missingdata",
  "scoring",
  "wait",
  "ready",
  "pendingreview",
  "approved",
  "rejected",
  "blocked",
] as const;

export type CandidateStatus = (typeof CANDIDATE_STATUSES)[number];

export const SITE_REVIEW_STATUSES = ["pending", "approved", "returned", "rejected"] as const;

export type SiteReviewStatus = (typeof SITE_REVIEW_STATUSES)[number];

export const REBALANCE_STATUSES = [
  "watching",
  "avmrequested",
  "avmready",
  "netplanreview",
  "pendingapproval",
  "approved",
  "closed",
] as const;

export type RebalanceStatus = (typeof REBALANCE_STATUSES)[number];

export const APPROVAL_STATUSES = ["pending", "approved", "returned", "rejected", "cancelled"] as const;

export type ApprovalStatus = (typeof APPROVAL_STATUSES)[number];
export type ApprovalDecisionStatus = Extract<ApprovalStatus, "approved" | "returned" | "rejected">;

export type OperatorCapability =
  | "workspace:today"
  | "workspace:storeOps"
  | "workspace:growth"
  | "workspace:network"
  | "workspace:govern"
  | "issue:triage"
  | "issue:assign"
  | "issue:execute"
  | "issue:close"
  | "evidence:camera"
  | "review:reply"
  | "growth:draft"
  | "growth:submitApproval"
  | "network:sourceListings"
  | "network:scoreCandidate"
  | "network:submitReview"
  | "rebalance:submit"
  | "approval:decide"
  | "audit:read";

export type OperatorActionKey =
  | "issue.triage"
  | "issue.assign"
  | "issue.execute"
  | "issue.close"
  | "evidence.camera.open"
  | "review.reply"
  | "growth.draft"
  | "growth.submitApproval"
  | "network.sourceListings"
  | "network.scoreCandidate"
  | "network.submitReview"
  | "rebalance.submit"
  | "approval.decide"
  | "audit.read";

export type Severity = "low" | "medium" | "high" | "critical";
export type RiskLevel = "low" | "medium" | "high" | "critical";
export type EvidenceKind = "googleReview" | "csCase" | "camera" | "iot" | "payment" | "forecastOps" | "cleaning";
export type EvidencePolarity = "supporting" | "contrary" | "neutral";
export type ApprovalModule = "storeOps" | "growth" | "network" | "govern";
export type TargetType =
  | "issue"
  | "growthItem"
  | "listing"
  | "candidate"
  | "siteReview"
  | "rebalanceStore"
  | "approval";
export type AuditCategory = "workflow" | "approval" | "policy" | "evidence" | "adapter" | "system";

export type AuditMetadata = Record<string, string | number | boolean | null | undefined>;

export type OperatorRole = {
  id: OperatorRoleId;
  label: string;
  description: string;
  defaultWorkspace: WorkspaceKey;
  workspaces: WorkspaceKey[];
  capabilities: OperatorCapability[];
};

export type NavWorkspace = {
  id: WorkspaceKey;
  label: string;
  shortLabel: string;
  description: string;
  order: number;
  requiredCapability: OperatorCapability;
};

export const STORE_OPS_LIGHT_DIMENSIONS = ["demand", "operations", "staffing", "margin"] as const;
export type StoreOpsLightDimension = (typeof STORE_OPS_LIGHT_DIMENSIONS)[number];

export const OPERATIONAL_DIMENSION_KEYS = [
  "revenue",
  "unit_cost",
  "cs_topic",
  "equipment_downtime",
] as const;
export type OperationalDimensionKey = (typeof OPERATIONAL_DIMENSION_KEYS)[number];

export type OperationalDimensionDefinition = {
  key: OperationalDimensionKey;
  lightDimension: StoreOpsLightDimension;
  label: string;
  unit: string;
  metricKind?: "deviation" | "ratio";
  numeratorLabel?: string;
  numeratorUnit?: string;
  denominatorLabel: string;
  denominatorUnit?: string;
  metricValueLabel?: string;
  metricValueUnit?: "ratio";
  formulaLabel?: string;
  window: string;
  operator: "<=" | ">=";
  source: string;
};

export type IssueSourceRef = {
  kind: string;
  id: string;
  alertLevel?: string;
  dimension?: OperationalDimensionKey;
  lightDimension?: StoreOpsLightDimension;
};

export type StoreLightStatus = "green" | "yellow" | "red";
export type StoreHealthAvailabilityState = "available" | "degraded" | "unavailable";
export type StoreHealthSlotAvailability = {
  state: StoreHealthAvailabilityState;
  source: string | null;
  reasonCode?: string | null;
  message?: string | null;
  recordIds?: string[];
  dimension?: OperationalDimensionKey | null;
  label?: string | null;
  unit?: string | null;
  window?: string | null;
};
export type StoreHealthAvailability = {
  state: StoreHealthAvailabilityState;
  complete: boolean;
  lights: Record<StoreOpsLightDimension, StoreHealthSlotAvailability>;
  riskScore: StoreHealthSlotAvailability;
};
export type StoreOpsHealthAvailability = {
  state: StoreHealthAvailabilityState;
  complete: boolean;
  totalCount: number;
  coveredCount: number;
  unavailableCount: number;
  warningCount: number;
};

export type Store = {
  nativeSummary?: NativeStoreSummary;
  id: string;
  name: string;
  district: string;
  city: string;
  manager: string;
  lights: Record<StoreOpsLightDimension, StoreLightStatus | null>;
  riskScore: number | null;
  healthAvailability?: StoreHealthAvailability;
};

export type Issue = {
  id: string;
  title: string;
  storeId: string;
  storeName: string;
  status: IssueStatus;
  severity: Severity;
  source: EvidenceKind | "multiSignal";
  ownerRoleId: OperatorRoleId;
  ownerName: string;
  slaDueAt: string;
  createdAt: string;
  updatedAt: string;
  evidenceIds: string[];
  relatedApprovalId?: string;
  relatedGrowthId?: string;
  /** Optional source-provided before/after comparison; absence is not success. */
  outcomeMetrics?: Array<{ label: string; before: string; after: string }>;
  /** Native append-only saved manual reviews; not measured effect or delivery proof. */
  workflowRecords?: WorkflowRecord[];
  outcomeReviews?: OutcomeReviewRecord[];
  replyReviews?: ReplyReviewRecord[];
  sourceRef?: IssueSourceRef;
  summary: string;
};

export type EvidenceItem = {
  id: string;
  issueId: string;
  kind: EvidenceKind;
  title: string;
  sourceLabel: string;
  summary: string;
  polarity: EvidencePolarity;
  confidence: number | null;
  occurredAt: string;
  sourceRef?: IssueSourceRef;
  lockedReason?: string;
  /** Saved CameraPurpose fields; a missing lock reason is not an access receipt. */
  purpose?: string;
  cameraLocation?: string;
  timeWindow?: string;
  retentionHours?: number;
  /** Historical purpose receipt time, not an access grant or expiry. */
  purposeRecordedAt?: string;
  unlockedAt?: string;
  /** Optional source-provided payment metric; never derived from confidence. */
  paymentTrend?: {
    failureRate: number;
    baselineDeltaPp: number;
    baselineRelativeValue?: number;
    relativeValues: number[];
  };
};

export type Segment = {
  id: string;
  name: string;
  size: number;
  churnRisk: RiskLevel;
  primaryNeed: string;
  suggestedGrowthItemId?: string;
};

export type PriceOpsRecommendation = {
  id: string;
  title: string;
  storeIds: string[];
  expectedGrossMarginDelta: number;
  status: "draftable" | "inReview" | "applied" | "rejected";
  suggestedGrowthItemId?: string;
};

export type GrowthItem = {
  id: string;
  title: string;
  type: "opportunity" | "campaign" | "segmentDraft" | "priceOps";
  status: GrowthStatus;
  ownerRoleId: OperatorRoleId;
  storeIds: string[];
  segmentId?: string;
  priceOpsRecommendationId?: string;
  startAt?: string;
  endAt?: string;
  expectedImpact: string;
  conflictIds: string[];
  relatedApprovalId?: string;
};

export type HeatZoneLens = "demand" | "fit" | "competition" | "cannibalization" | "rent" | "traffic" | "unmet" | "confidence";

export type OperatorHeatZone = {
  id: string;
  label: string;
  rank: number | null;
  centroid: [number, number] | null;
  demandGap: number | null;
  competitionIndex: number | null;
  cannibalizationRisk: RiskLevel | null;
  rentBand: string;
  confidence: number | null;
  recommendedLens: HeatZoneLens;
  reasons: string[];
  risks: string[];
  nextStep: string;
  /** One shared projection of the recorded native result. */
  recordedMap?: import("./network/mapTypes").HeatZone;
};

export type ListingSource = {
  id: string;
  name: string;
  status: "connected" | "manualOnly" | "paused";
  complianceNote: string;
  lastSyncedAt?: string;
};

export type Listing = {
  id: string;
  sourceId: string;
  heatZoneId: string | null;
  address: string;
  status: ListingStatus;
  rentPerMonth: number;
  areaPing: number;
  geocodeConfidence: number | null;
  latitude?: number | null;
  longitude?: number | null;
  h3Index?: string | null;
  duplicateOfId?: string;
  /** Unknown checks must remain distinct from a recorded empty failure list. */
  hardRuleFailures: NetworkListingReadResponse["hardRuleFailures"];
  candidateId?: string;
  /** Actual producer revision; absent means versioned writes are unavailable. */
  version?: number | null;
  tenantId?: string | null;
  mergedIntoId?: string | null;
  hasLegalHold?: boolean | null;
  legalHold?: boolean | null;
};

export type Candidate = {
  id: string;
  listingId?: string;
  heatZoneId: string;
  title: string;
  address: string;
  latitude?: number | null;
  longitude?: number | null;
  geocodeConfidence?: number | null;
  h3Index?: string | null;
  status: CandidateStatus;
  score: number | null;
  confidence?: number | null;
  recommendation: "GO" | "WAIT" | "REJECT" | "INVESTIGATE" | null;
  modelVersion: string | null;
  datasetSnapshotId: string | null;
  missingData: string[];
  reviewId?: string | null;
};

export type SiteReview = {
  id: string;
  candidateId: string;
  status: SiteReviewStatus;
  requestedByRoleId: OperatorRoleId;
  reviewerRoleIds: OperatorRoleId[];
  requestedAt: string;
  decidedAt?: string;
  reasonRequired: boolean;
  reason?: string;
};

export type ConstraintClass =
  | "CAPITAL"
  | "LEASE"
  | "CONSTRUCTION"
  | "EQUIPMENT"
  | "LABOUR"
  | "COVERAGE"
  | "DILUTION"
  | "SEQUENCING";

export type NetPlanDiagnostic = {
  violated_constraint: string;
  affected_stores: string[];
  required_relaxation: string;
  business_impact: string;
  suggested_action: string;
};

/**
 * Lease data provenance of a lease-constrained NetPlan solve (ODP-FR-NET-002).
 * `simulatedDataOnly` means the lease hard constraints were validated on
 * SIMULATED pilot data only -- never real-data or live validation.
 */
export type NetPlanLeaseDataProvenance = {
  simulatedDataOnly: boolean;
  dataProvenance: string;
  validationNotice: string;
  evidenceSnapshotIds: string[];
};

export type NetPlanScenarioDetail = {
  id?: string;
  name: string;
  roi: string;
  roiPct?: number;
  score?: number;
  inv: string;
  investmentTwd?: number;
  payback: string;
  risk: string;
  time: string;
  isSystemRecommendation?: boolean;
  isStale?: boolean;
  isInfeasible?: boolean;
  diagnostics?: NetPlanDiagnostic[];
  leaseDataProvenance?: NetPlanLeaseDataProvenance | null;
  rationale?: string;
  modelVersion?: string;
  snapshotId?: string;
  solverVersion?: string;
  evidenceIds?: string[];
  selected?: boolean;
  policy_id?: string;
  policyId?: string;
  policy_version?: string;
  policyVersion?: string;
  binding_constraints?: string[];
  bindingConstraints?: string[];
  modelledConstraintClasses: ConstraintClass[];
  unmodelledConstraintClasses: ConstraintClass[];
  modelled_constraint_classes: ConstraintClass[];
  unmodelled_constraint_classes: ConstraintClass[];
  // How the submit gate's policy splits the unmodelled set. Optional on the
  // type because an older payload may omit it; a consumer that finds it absent
  // must treat every unmodelled class as blocking rather than guessing.
  blockedConstraintClasses?: ConstraintClass[];
  acknowledgeableConstraintClasses?: ConstraintClass[];
  disclosurePolicyVersionId?: string | null;
  disclosureUndeclared?: boolean;
  actions?: any[];
  selected_actions?: any[];
  dependencies?: any[];
};

export type RebalanceStore = {
  id: string;
  storeId: string;
  storeName: string;
  status: RebalanceStatus;
  statusLabel?: string;
  ownerRoleId?: OperatorRoleId | string;
  ownerName?: string;
  avmRequestId?: string;
  avmJob?: {
    id: string;
    status: string;
    requestedAt?: string;
    completedAt?: string;
    modelVersion?: string;
    snapshotId?: string;
    retryable?: boolean;
  };
  netPlanOptionId?: string;
  relatedApprovalId?: string;
  approvalStatus?: string;
  summary: string;
  healthNote?: string;
  monthlyRevenueLabel?: string;
  monthlyRevenueTwd?: number;
  utilizationLabel?: string;
  utilizationPct?: number;
  sourceIssueId?: string;
  lightHistory?: string[];
  trend?: number[];
  avmP10?: number;
  avmP50?: number;
  avmP90?: number;
  avmConf?: string;
  avmQualityScoreStatus?: string;
  avmQualityDisposition?: string;
  avmReserve?: string;
  avmModelVersion?: string;
  avmSnapshotId?: string;
  avmEvidenceId?: string;
  selectedScenarioId?: string;
  selectedScenarioOwner?: {
    actorRoleId: string;
    actorName: string;
    selectedAt: string;
  };
  selectedScenarioEvidenceId?: string;
  netPlanModelVersion?: string;
  netPlanSnapshotId?: string;
  relocationExecuted?: boolean;
  executionBoundary?: string;
  runtimeState?: {
    state: string;
    model?: string;
    retryable?: boolean;
    retryAfterSeconds?: number;
    recordedAt?: string;
  } | null;
  evidence?: Array<{
    id: string;
    kind: string;
    label: string;
    source: string;
  }>;
  netPlanScenarios?: NetPlanScenarioDetail[];
  netPlanJob?: { id: string; completedAt: string } | null;
};

export type Approval = {
  id: string;
  module: ApprovalModule;
  targetType: TargetType;
  targetId: string;
  title: string;
  status: ApprovalStatus;
  risk: RiskLevel;
  requestedByRoleId: OperatorRoleId;
  requiredRoleIds: OperatorRoleId[];
  requestedAt: string;
  decidedAt?: string;
  decidedByRoleId?: OperatorRoleId;
  decisionId?: string;
  reason?: string;
  systemRecommendation: string;
  modelVersion: string;
  datasetSnapshotId: string;
};

export type Decision = {
  id: string;
  module: ApprovalModule;
  targetType: TargetType;
  targetId: string;
  approvalId?: string;
  systemRecommendation: string;
  finalDecision: ApprovalDecisionStatus | "wait" | "go" | "override";
  reason: string;
  actorRoleId: OperatorRoleId;
  actorName: string;
  modelVersion: string;
  datasetSnapshotId: string;
  decidedAt: string;
};

export type AuditEvent = {
  id: string;
  occurredAt: string;
  actorRoleId: OperatorRoleId;
  actorName: string;
  category: AuditCategory;
  action: string;
  targetType: TargetType;
  targetId: string;
  message: string;
  metadata?: AuditMetadata;
};

export type OperatorState = {
  roleId: OperatorRoleId;
  selectedWorkspace: WorkspaceKey;
  selectedIssueId: string;
  selectedGrowthItemId: string;
  selectedHeatZoneId: string;
  selectedCandidateId: string;
  roles: OperatorRole[];
  navWorkspaces: NavWorkspace[];
  stores: Store[];
  issues: Issue[];
  evidence: EvidenceItem[];
  approvals: Approval[];
  decisions: Decision[];
  auditEvents: AuditEvent[];
  segments: Segment[];
  priceOpsRecommendations: PriceOpsRecommendation[];
  growthItems: GrowthItem[];
  heatZones: OperatorHeatZone[];
  listingSources: ListingSource[];
  listings: Listing[];
  candidates: Candidate[];
  siteReviews: SiteReview[];
  rebalanceStores: RebalanceStore[];
};

export type TransitionAuditInput = {
  actorRoleId: OperatorRoleId;
  actorName?: string;
  note?: string;
};

export type OperatorAction =
  | { type: "state/reset"; roleId?: OperatorRoleId }
  | { type: "role/switch"; roleId: OperatorRoleId }
  | { type: "workspace/select"; workspaceId: WorkspaceKey }
  | ({ type: "issue/transition"; issueId: string; status: IssueStatus } & TransitionAuditInput)
  | ({ type: "growth/transition"; growthItemId: string; status: GrowthStatus } & TransitionAuditInput)
  | ({ type: "listing/transition"; listingId: string; status: ListingStatus } & TransitionAuditInput)
  | ({ type: "candidate/transition"; candidateId: string; status: CandidateStatus } & TransitionAuditInput)
  | ({ type: "rebalance/transition"; rebalanceStoreId: string; status: RebalanceStatus } & TransitionAuditInput)
  | ({ type: "approval/decide"; approvalId: string; status: ApprovalDecisionStatus; reason?: string } & TransitionAuditInput)
  | ({ type: "siteReview/decide"; reviewId: string; status: SiteReviewStatus; reason?: string } & TransitionAuditInput)
  | ({ type: "audit/append"; event: Omit<AuditEvent, "id" | "occurredAt" | "actorName"> } & TransitionAuditInput);

export type OperatorStateListener = (state: OperatorState) => void;

export type OperatorConsoleAdapter = {
  loadState(roleId?: OperatorRoleId): Promise<OperatorState>;
  dispatch(action: OperatorAction): Promise<OperatorState>;
  resetState(roleId?: OperatorRoleId): Promise<OperatorState>;
  saveState(state: OperatorState): Promise<OperatorState>;
  subscribe(listener: OperatorStateListener): () => void;
};

export type ActionAvailability = {
  allowed: boolean;
  reason?: string;
  requiredCapability?: OperatorCapability;
};
