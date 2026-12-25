/**
 * @oday-plus/openapi-client
 *
 * Typed client for the ODay Plus FastAPI backend (apps/api/oday_api). It has no
 * runtime dependencies beyond the platform `fetch`, so it runs inside Next.js
 * server components, client components, the Playwright test runner, or plain
 * Node.
 *
 * Client-component use (ODP-OC-R5-011): pass identity through
 * `defaultHeaders` and a same-origin `baseUrl` so the request goes through
 * the web app's /api/v1 rewrite. Never embed a credential here — the console
 * derives its headers from the active operator role.
 *
 * Type provenance (ODP-PGAP-API-001)
 * ----------------------------------
 * `./generated/types` is generated from `openapi.json`, which is exported from
 * the live app. It is re-exported wholesale below and is the source of truth
 * for request DTOs, the error envelope, and the versioned path map. Never edit
 * it; run `delivery_toolchain/openapi/generate_client.py`.
 *
 * Two categories of type are still hand-written here:
 *
 * 1. **Narrowings.** A few request DTOs are declared more strictly than the
 *    server's schema admits, because a Pydantic field default renders as
 *    `optional` even where the server rejects the request at runtime without
 *    it — `riskAcknowledged` is the sharp case. These shadow their generated
 *    namesakes and are pinned by the `AssertAssignable` checks below, so a
 *    server-side shape change breaks the build rather than the caller.
 *
 * 2. **Response DTOs.** Every route is annotated `-> dict[str, Any]`, so the
 *    artifact describes all 156 success responses as `additionalProperties:
 *    true` — there is no response shape to generate from. Those types remain
 *    hand-written and are defined directly in `src/index.ts`.
 *    Declaring `response_model=` per route is the fix and is
 *    tracked as a follow-up; it cannot be applied mechanically, because
 *    `response_model` filters the response to the declared fields and an
 *    incomplete model would silently drop data the console renders.
 */

// Generated first: local declarations below intentionally shadow their
// generated namesakes (ES module semantics), which is how the narrowings win.
export * from "./generated/types";
export * as AssistedListingIntakeV1 from "./generated/assisted_listing_intake";

import type {
  AVMCasePayload as GeneratedAVMCasePayload,
  IntakeCorrectPayload as GeneratedIntakeCorrectPayload,
  IntakeDecidePayload as GeneratedIntakeDecidePayload,
  IntakePromotePayload as GeneratedIntakePromotePayload,
  IntakeSubmitPayload as GeneratedIntakeSubmitPayload,
  NetworkListingActorPayload as GeneratedNetworkListingActorPayload,
  NetworkListingMergePayload as GeneratedNetworkListingMergePayload,
  NetworkListingReadResponse,
  ErrorEnvelope,
  ReasonCommand,
  AssignmentTransferRequest,
  AssignmentTransferTargetPage,
  AssignmentState,
  AssignmentReceipt,
  AssignmentRequest,
  SlaPauseRequest,
  SlaReceipt,
  JobDeliveryState,
  JobReceipt,
  JobStatus,
  PromotionDecisionReceipt,
  PromotionRequest,
  RetryRequest,
  ReviewDecisionRequest,
} from "./generated/types";

export type { ErrorEnvelope, JobDeliveryState, JobReceipt, JobStatus };

export type HealthResponse = {
  status: string;
  service: string;
  version?: string;
  time?: string;
  correlation_id?: string;
};

/** Standard list envelope returned by the collection endpoints. */
export type ListResponse<T> = {
  items: T[];
  count: number;
};

export type AvmCase = {
  case_id: string;
  store_id: string;
  status: string;
  created_by: string;
  created_at: string;
  valuation_input?: Record<string, unknown>;
  status_history?: Array<Record<string, unknown>>;
};

export type CreateAvmCaseInput = {
  store_id: string;
  gm_ttm: number;
  forecast_gm_next_12m: number;
  asset_book_value: number;
  equipment_fair_value: number;
  equipment_depreciation_basis?: string | null;
  equipment_original_cost?: number | null;
  asset_book_value_includes_equipment?: boolean | null;
  useful_life_months?: number | null;
  residual_value_ratio?: number | null;
  depreciation_method?: string | null;
  depreciation_effective_date?: string | null;
  asset_in_service_date?: string | null;
  lease_liability?: number;
  working_capital?: number;
  comparable_multiples?: number[];
  liquidity_discount?: number;
  quality_score?: number | null;
  source_snapshot_ids?: string[];
  prediction_origin_time?: string | null;
  created_by: string;
  idempotency_key?: string | null;
};

export type AuditEvent = {
  event_id: string;
  event_type: string;
  actor: string;
  action: string;
  resource: string;
  outcome: string;
  result?: string;
  correlation_id: string;
  job_id?: string | null;
  metadata?: Record<string, unknown>;
  occurred_at: string;
};

export type AuditEventsResponse = {
  events: AuditEvent[];
};

export type InterventionSummary = {
  intervention_id: string;
  status?: string;
  [key: string]: unknown;
};

export type AdliftReport = {
  campaign_id?: string;
  [key: string]: unknown;
};

export type ForecastAlert = {
  alert_id: string;
  store_id: string;
  alert_level: "green" | "yellow" | "orange" | "red" | string;
  alert_reason_code?: string;
  evidence_json?: Record<string, unknown>;
  opened_at?: string;
  closed_at?: string | null;
  status: string;
  acknowledged_by?: string | null;
  acknowledged_at?: string | null;
  acknowledgement_note?: string | null;
  [key: string]: unknown;
};

export type ForecastBand = {
  horizon: string;
  p10: number;
  p50: number;
  p90: number;
  [key: string]: unknown;
};

/** One turning-point output; `value === null` means unobserved, never zero. */
export type ForecastTurningPointOutput = {
  output_kind: "heuristic_index" | "calibrated_probability";
  value: number | null;
  calibration_status: "calibrated" | "uncalibrated";
  unobserved_reason: string | null;
  method: string | null;
  event_definition: Record<string, unknown>;
  label_maturity_window_days: number;
  label_matures_at: string;
  denominator: Record<string, unknown>;
  calibration_limitations: string[];
  calibration_evidence: Record<string, unknown> | null;
  as_of: string;
  as_of_source: string;
  forecast_output_binding: Record<string, unknown>;
};

export type ForecastOutputSummary = {
  forecast_output_id: string;
  forecast_version: number;
  store_id: string;
  prediction_run_id: string;
  p10: number;
  p50: number;
  p90: number;
  w4: ForecastBand;
  w8: ForecastBand;
  w12: ForecastBand;
  w24: ForecastBand;
  trajectory_class: string;
  turning_point_index: ForecastTurningPointOutput;
  turning_point_calibrated_probability: ForecastTurningPointOutput;
  output_binding: Record<string, unknown>;
  sitescore_gap_ratio: number;
  actual_revenue: number;
  sitescore_baseline_p50?: number | null;
  model_version: string;
  engine_name: string;
  model_name: string;
  feature_version: string;
  policy_version: string;
  prediction_origin_time: string;
  scored_at: string;
  source_snapshot_ids: string[];
  [key: string]: unknown;
};

export type PricePlanSummary = {
  plan_id: string;
  tenant_id: string;
  status: string;
  items: unknown[];
  created_at: string;
  correlation_id: string;
  [key: string]: unknown;
};

export type SourceFreshnessEvidence = {
  provider_id: string;
  source_snapshot_id: string;
  data_status: string;
  provider_observed_at?: string | null;
  ingested_at?: string | null;
  freshness_sla_seconds: number;
  correlation_id: string;
  quality_flags?: string[];
  [key: string]: unknown;
};

export type ExternalDataFreshnessResponse = {
  freshness: SourceFreshnessEvidence[];
  correlation_id?: string;
};


// ---------------------------------------------------------------------------
// Expansion, SiteScore, NetPlan, LearningHub types (from dev)
// ---------------------------------------------------------------------------

/**
 * Raw heatzone score row returned by GET /heatzones.
 * Score producer fields mirror the baseline and V3 to_dict() responses.
 * V3 may abstain, leaving the overall score null.
 */
export type HeatZoneScore = {
  /** Entity identity used by candidate heat_zone_id relationships. */
  heat_zone_id: string;
  /** Geometry identity; baseline and V3 entities may share a cell. */
  h3_index: string;
  score: number | null;
  priority_rank: number;
  unmet_demand_score: number;
  /** Older producer aliases, when present. */
  rank?: number;
  unmet_demand?: number;
  format_fit_score?: number;
  cannibalization_risk_score?: number;
  rent_feasibility_score?: number;
  listing_availability_score?: number;
  model_version?: string;
  execution_mode?: string;
  is_shadow?: boolean;
  abstained?: boolean;
  feature_version?: string;
  source_snapshot_ids?: string[];
  confidence: number | null;
  state: string;
  [key: string]: unknown;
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

/**
 * A NetPlan scenario as served by `GET /netplan/scenarios` (the list/compare
 * endpoint). Mirrors `NetPlanScenario.to_dict()` in
 * modules/netplan/domain/planning.py — only the always-present summary fields
 * are typed; the full solve/execution/outcome detail lives on the
 * `/netplan/scenarios/{id}` response and is left open via the index signature.
 */
export type NetPlanScenarioSummary = {
  scenario_id: string;
  scenario_name?: string;
  planning_horizon?: string;
  status?: string;
  solver_version?: string;
  model_version?: string;
  correlation_id?: string;
  modelled_constraint_classes: ConstraintClass[];
  unmodelled_constraint_classes: ConstraintClass[];
  [key: string]: unknown;
};

export type NetPlanScenarioDetail = {
  id: string;
  name?: string;
  score?: number;
  expectedGrossMargin?: number;
  investmentTwd?: number;
  risk?: number;
  capacityDelta?: number;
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
  solverStatus?: string;
  solverVersion?: string;
  isSystemRecommendation?: boolean;
  isStale?: boolean;
  isInfeasible?: boolean;
  [key: string]: unknown;
};

/**
 * Candidate site card returned by GET /listings/candidates.
 * Shape mirrors CandidateSiteDraft.to_card_dict().
 */
export type CandidateSiteCard = {
  candidateSiteId: string;
  listingId?: string | null;
  address: string;
  geocodeConfidence: number | null;
  latitude: number | null;
  longitude: number | null;
  h3Index: string | null;
  score: number | null;
  recommendation: string | null;
  modelVersion: string | null;
  datasetSnapshotId: string | null;
  reviewId?: string | null;
  siteStatus: string;
  rent: number;
  area: number;
  frontage?: number | null;
  floor?: string | null;
  parkingOrTemporaryStop?: boolean;
  feasibilityFlags: string[];
  heatZone: string;
  listingSource?: string | null;
  status: string;
  [key: string]: unknown;
};

/**
 * Site score report summary returned by GET /sitescore/reports.
 * Shape mirrors SiteScoreReport.to_summary_dict().
 */
export type SiteScoreReportSummary = {
  candidateSiteId: string;
  reportVersion: number;
  recommendation: string;
  /**
   * The scoring figure, which stays numeric even when the site abstained:
   * an unmeasured site is scored with the widest band and the lowest
   * recommendation tier rather than dropped. Read confidenceStatus before
   * presenting this as a measurement -- "unmeasured" means the 0 below was
   * never measured, and the canonical Prediction this report produced
   * carries null rather than 0.
   */
  confidence: number;
  confidenceStatus: "measured" | "unmeasured";
  modelVersion: string;
  featureSnapshotTime: string;
  cannibalizationRisk: string;
  [key: string]: unknown;
};

/**
 * A model release decision as served by `GET /learninghub/releases` (the
 * Learning Hub release/rollback log the UI binds to). Mirrors
 * `ModelReleaseDecision.to_dict()` in
 * modules/learninghub/application/release.py — only the always-present summary
 * fields are typed; the full success/fail criteria detail is left open via the
 * index signature.
 */
export type ModelReleaseSummary = {
  release_id: string;
  model_name?: string;
  from_version?: string | null;
  to_version?: string;
  release_type?: string;
  approval_id?: string;
  monitoring_window?: string;
  rollback_target?: string | null;
  approved_by?: string;
  created_at?: string;
  audit_event_id?: string | null;
  [key: string]: unknown;
};

export type ModelVersionSummary = {
  model_name: string;
  version: string;
  artifact_uri: string;
  dataset_snapshot_id: string;
  feature_schema_version: string;
  label_version: string;
  metrics: Record<string, number>;
  stage: string;
  aliases: string[];
  run_id?: string | null;
  git_sha?: string | null;
  approved_by?: string | null;
  approved_at?: string | null;
  [key: string]: unknown;
};

// ---------------------------------------------------------------------------
// Operator Console R4 DTOs (ODP-OC-R4-001)
// ---------------------------------------------------------------------------

// --- Product shell types (ODP-PGAP-SHELL-001) ---

/** Where a shell payload came from and who it was built for. */
export type ShellMeta = {
  generatedAt: string;
  correlationId?: string | null;
  source: string;
  role?: { id: string; label: string };
  allowedWorkspaces?: string[];
  isAdmin?: boolean;
  [key: string]: unknown;
};

export type ShellSeverity = "critical" | "warning" | "info";
export type ShellSlaState = "breached" | "at-risk" | "on-track" | "none";

export type ShellEntryPoint = {
  key: string;
  label: string;
  href: string;
  workspace: string;
  description: string;
};

export type ShellTask = {
  taskId: string;
  id: string;
  title: string;
  status: string;
  owner?: string;
  meta?: string;
  time?: string;
  tone?: string;
  workspace?: string;
  severity: ShellSeverity;
  slaState: ShellSlaState;
  slaDueAt: string | null;
  assigneeId: string | null;
  assigneeName: string | null;
  assignedAt: string | null;
  assignedToMe: boolean;
  deepLink: { workspace: string; entityId: string; tab: string };
  sourceHref: string;
};

export type ShellNotification = {
  notificationId: string;
  title: string;
  detail: string;
  severity: ShellSeverity;
  acknowledged: boolean;
  acknowledgedAt: string | null;
  acknowledgedBy: string | null;
  sourceHref: string;
};

export type ShellFreshnessRow = {
  source: string;
  label: string;
  generatedAt: string;
  records: number;
  state: string;
};

export type ShellHomeResponse = {
  meta: ShellMeta;
  status: {
    headline: string;
    openTasks: number;
    slaBreached: number;
    slaAtRisk: number;
    pendingApprovals: number;
    unacknowledgedNotifications: number;
    tone: string;
  };
  tasks: ShellTask[];
  approvals: Array<{ id: string; title: string; status: string; meta?: string; tone?: string }>;
  decisions: Array<{ id: string; title: string; status: string; meta?: string; tone?: string }>;
  freshness: ShellFreshnessRow[];
  entryPoints: ShellEntryPoint[];
  notifications: ShellNotification[];
  kpis: Array<{ label: string; value: string; delta?: string; meta?: string; tone?: string }>;
};

export type ShellTaskFilters = {
  sla?: string;
  assignee?: string;
  status?: string;
  taskId?: string;
};

export type ShellAction = {
  key: string;
  label: string;
  allowed: boolean;
  reason: string | null;
};

export type ShellTasksResponse = {
  meta: ShellMeta;
  items: ShellTask[];
  count: number;
  total: number;
  facets: {
    sla: Record<string, number>;
    status: Record<string, number>;
    assignee: Record<string, number>;
  };
  actions: ShellAction[];
  assignableRoles: Array<{ id: string; label: string }>;
};

export type ShellTaskAssignRequest = {
  assigneeId: string;
  assigneeName?: string;
  slaDueAt?: string | null;
};

/** Every shell write echoes its audit event and whether it was a replay. */
export type ShellWriteResponse = {
  auditEvent: {
    id: string;
    auditEventId: string;
    occurredAt: string;
    actorRoleId: string;
    action: string;
    message: string;
    metadata: Record<string, unknown>;
  };
  correlationId?: string | null;
  idempotentReplay: boolean;
  [key: string]: unknown;
};

export type ShellTaskAssignResponse = ShellWriteResponse & {
  assignment: {
    taskId: string;
    assigneeId: string;
    assigneeName: string;
    slaDueAt: string | null;
    updatedAt: string;
    updatedBy: string;
  };
};

export type ShellPreferences = {
  channels: Record<string, boolean>;
  severityFloor: string;
  digest: string;
};

export type ShellPreferencesResponse = {
  roleId: string;
  preferences: ShellPreferences;
  isDefault: boolean;
  severityLevels: string[];
};

export type ShellPreferencesWriteResponse = ShellWriteResponse & {
  roleId: string;
  preferences: ShellPreferences;
};

export type ShellNotificationsResponse = {
  meta: ShellMeta;
  items: ShellNotification[];
  count: number;
  unacknowledged: number;
  facets: { severity: Record<string, number> };
  preferences: ShellPreferences;
};

export type ShellSearchResult = {
  id: string;
  entityId: string;
  label: string;
  description: string;
  workspace: string;
  kind: "entity" | "workspace";
  href: string;
};

export type ShellSearchCommand = {
  id: string;
  label: string;
  description: string;
  href: string;
  kind: "command";
};

export type ShellSearchResponse = {
  meta: ShellMeta;
  items: ShellSearchResult[];
  count: number;
  total: number;
  commands: ShellSearchCommand[];
};

export type ShellAdminRoleRow = {
  roleId: string;
  label: string;
  subtitle: string;
  allowedWorkspaces: string[];
  overridden: boolean;
  updatedAt: string | null;
  updatedBy: string | null;
};

export type ShellAdminResponse = {
  meta: ShellMeta;
  roles: ShellAdminRoleRow[];
  workspaces: Array<{ id: string; label: string }>;
  auditFeed: Array<{
    id: string;
    occurredAt: string;
    actorRoleId: string;
    action: string;
    message: string;
  }>;
};

export type ShellSettingsResponse = {
  meta: ShellMeta;
  scope: string;
  values: Record<string, string>;
  isDefault: boolean;
  updatedAt: string | null;
  updatedBy: string | null;
  options: Record<string, string[]>;
};

export type ShellSettingsWriteResponse = ShellWriteResponse & {
  scope: string;
  values: Record<string, string>;
};

/** The franchisee projection — deliberately narrower than the operator task. */
export type ShellFranchiseeTask = {
  id: string;
  title: string;
  status: string;
  time?: string;
};

export type ShellFranchiseeReportAttachment = {
  id: string;
  filename: string;
  fileType: string;
  sizeBytes: number;
  sha256: string;
};

export type ShellFranchiseeReportAttachmentInput = {
  filename: string;
  fileType: string;
  contentBase64: string;
};

export type ShellFranchiseeReport = {
  reportId: string;
  category: string;
  message: string;
  status: string;
  createdAt: string;
  storeId: string;
  attachments?: ShellFranchiseeReportAttachment[];
};

export type ShellFranchiseeMeta = ShellMeta & {
  scope?: {
    subjectId?: string;
    storeId?: string;
  };
  viewport?: string;
};

export type ShellFranchiseeResponse = {
  meta: ShellFranchiseeMeta;
  store: { id: string; label: string };
  tasks: ShellFranchiseeTask[];
  notifications: Array<{
    notificationId: string;
    title: string;
    detail: string;
    severity: ShellSeverity;
    acknowledged: boolean;
  }>;
  reports: ShellFranchiseeReport[];
  reportCategories: string[];
};

export type ShellFranchiseeReportResponse = ShellWriteResponse & {
  report: ShellFranchiseeReport;
};

/** Work-queue item shape returned by GET /operator/issues. */
export type OperatorWorkQueueItem = {
  id: string;
  title: string;
  description?: string;
  meta?: string;
  owner?: string;
  status: string;
  time?: string;
  tone?: string;
  workspace?: string;
  [key: string]: unknown;
};

/** Approval item shape returned by GET /operator/approvals. */
export type OperatorApprovalItem = {
  id: string;
  title: string;
  meta?: string;
  status: string;
  cta?: string;
  tone?: string;
  [key: string]: unknown;
};

/** Full bootstrap/today response shape. */
export type OperatorBootstrapResponse = {
  kpis: Array<{ label: string; value: string; delta?: string; meta?: string; tone?: string }>;
  workQueue: OperatorWorkQueueItem[];
  decisions: OperatorApprovalItem[];
  riskRows?: Array<{ label: string; score?: number | null; signal?: string; tone?: string }>;
  auditFeed?: Array<{ actor: string; category: string; detail: string; time: string; auditEventId?: string }>;
  notifications?: Array<{ title: string; detail: string; tone?: string }>;
  [key: string]: unknown;
};

/** Valid action types for issue lifecycle transitions. */
export type OperatorIssueActionType = "triage" | "assign" | "actions" | "outcome";

/** Request body for POST /operator/issues/{id}/{action_type}. */
export type OperatorIssueTransitionRequest = {
  actorRoleId: string;
  actorName?: string;
  issueId?: string;
  status?: string;
  note?: string;
};

/** Response from POST /operator/issues/{id}/{action_type}. */
export type OperatorIssueTransitionResponse = {
  issueId: string;
  newStatus: string;
  auditEventId: string;
  correlationId?: string | null;
};

/** Request body for POST /operator/approvals/{id}/decision. */
export type OperatorApprovalDecisionRequest = {
  actorRoleId: string;
  actorName?: string;
  status: "approved" | "returned" | "rejected";
  /** Required. Must be non-empty for all approval decisions. */
  reason: string;
};

/** Response from POST /operator/approvals/{id}/decision. */
export type OperatorApprovalDecisionResponse = {
  approvalId: string;
  newStatus: string;
  auditEventId: string;
  correlationId?: string | null;
};

/** Request body for POST /operator/evidence/{id}/purpose. */
export type OperatorEvidencePurposeRequest = {
  actorRoleId: string;
  actorName?: string;
  purpose: string;
  cameraLocation?: string;
  timeWindow?: string;
  /** Must not exceed 72 (policy ceiling). */
  retentionHours?: number;
  /** Must be true for camera evidence kinds. */
  privacyAcknowledged?: boolean;
  auditNote?: string;
};

/** Response from POST /operator/evidence/{id}/purpose. */
export type OperatorEvidencePurposeResponse = {
  evidenceId: string;
  purpose: string;
  auditEventId: string;
  correlationId?: string | null;
};

/** Env keys checked, in priority order, when resolving the API base URL. */
export const API_BASE_URL_ENV_KEYS = [
  "ODP_API_BASE_URL",
  "NEXT_PUBLIC_ODP_API_BASE_URL",
] as const;

const DEFAULT_TIMEOUT_MS = 5000;
const CORRELATION_ID_HEADER = "x-correlation-id";

function readProcessEnv(): Record<string, string | undefined> {
  if (typeof process !== "undefined" && process.env) {
    return process.env as Record<string, string | undefined>;
  }
  return {};
}

/**
 * Resolve the backend base URL from the environment. Returns `null` when no
 * base URL is configured so callers can fall back to bundled fixture data
 * instead of throwing (the product must still render without a backend).
 */
export function resolveApiBaseUrl(
  env: Record<string, string | undefined> = readProcessEnv(),
): string | null {
  for (const key of API_BASE_URL_ENV_KEYS) {
    const value = env[key];
    if (value && value.trim()) {
      return value.trim().replace(/\/+$/, "");
    }
  }
  return null;
}

/**
 * FastAPI rejects a request from one of two layers, and each shapes `detail`
 * differently: a route handler raising HTTPException produces a plain string,
 * while Pydantic body validation produces an array of field errors. Callers
 * must handle both, so the union is explicit rather than `any`.
 */
export type ApiValidationIssue = {
  loc?: Array<string | number>;
  msg?: string;
  type?: string;
};

export type ApiErrorBody = {
  /**
   * Legacy detail, exactly as the route produced it. Retained indefinitely:
   * some routes return an object whose fields callers branch on (the
   * rebalance `state` retry flag, the scoring gate's `missing` list).
   */
  detail?: string | ApiValidationIssue[] | Record<string, unknown>;
  /** The structured envelope (ODP-PGAP-API-001). Present on every error. */
  error?: ErrorEnvelope;
};

export class OdpApiError extends Error {
  readonly status: number;
  readonly url: string;
  readonly correlationId?: string;
  /** Parsed response body, when the server sent JSON. */
  readonly body?: ApiErrorBody;
  /**
   * Server-supplied reason, flattened to a single string. The backend writes
   * operator-facing zh-TW copy here (policy refusals, reason-required, role
   * denials), so the UI must render this rather than invent its own message.
   */
  readonly detail?: string;
  /**
   * The structured envelope. Prefer this over `detail` in new code: `code` is
   * stable and branchable, whereas `detail` is prose that changes with copy
   * edits and cannot be safely matched on.
   */
  readonly envelope?: ErrorEnvelope;
  /** Stable machine-readable code, e.g. "forbidden", "idempotency_conflict". */
  readonly code?: string;
  /** What the server says the caller should do next; safe to surface as-is. */
  readonly nextAction?: string;

  constructor(
    message: string,
    options: {
      status: number;
      url: string;
      correlationId?: string;
      body?: ApiErrorBody;
    },
  ) {
    super(message);
    this.name = "OdpApiError";
    this.status = options.status;
    this.url = options.url;
    this.body = options.body;
    this.envelope = options.body?.error;
    this.code = this.envelope?.code;
    this.nextAction = this.envelope?.next_action;
    // Envelope first, then the header, then the caller's own id: the envelope
    // is the value the server recorded against the audit event.
    this.correlationId = this.envelope?.correlation_id ?? options.correlationId ?? undefined;
    // The envelope's message is already the flattened text, so prefer it and
    // fall back to flattening `detail` for any endpoint not yet behind the
    // handlers (and for older servers during a rollout).
    this.detail = this.envelope?.message ?? flattenApiDetail(options.body?.detail);
  }
}

/**
 * Reduce a legacy `detail` to displayable text.
 *
 * Prefer `OdpApiError.envelope.message`; this remains for the fallback path.
 * An object `detail` yields its `message` field when it has one — the routes
 * that send objects put the operator-facing copy there.
 */
export function flattenApiDetail(
  detail: string | ApiValidationIssue[] | Record<string, unknown> | undefined,
): string | undefined {
  if (typeof detail === "string") return detail || undefined;
  if (!Array.isArray(detail)) {
    const message = detail?.["message"];
    return typeof message === "string" && message ? message : undefined;
  }
  const parts = detail
    .map((issue) => {
      const field = (issue.loc ?? [])
        .filter((segment) => segment !== "body")
        .join(".");
      return field && issue.msg ? `${field}: ${issue.msg}` : (issue.msg ?? "");
    })
    .filter(Boolean);
  return parts.length ? parts.join("; ") : undefined;
}

export type OdpApiClientOptions = {
  baseUrl: string;
  /** Override the fetch implementation (defaults to the platform `fetch`). */
  fetchImpl?: typeof fetch;
  /** Per-request timeout in milliseconds. */
  timeoutMs?: number;
  defaultHeaders?: Record<string, string>;
};

type RequestOptions = {
  method?: string;
  body?: unknown;
  correlationId?: string;
  idempotencyKey?: string;
  ifMatch?: string;
  ifActorMatch?: string;
  query?: Record<string, string | undefined>;
};

export class OdpApiClient {
  readonly baseUrl: string;
  private readonly fetchImpl: typeof fetch;
  private readonly timeoutMs: number;
  private readonly defaultHeaders: Record<string, string>;

  constructor(options: OdpApiClientOptions) {
    this.baseUrl = options.baseUrl.replace(/\/+$/, "");
    // `fetch` must stay bound to its global. Storing a bare reference and
    // calling it as a method (this.fetchImpl(...)) throws "Illegal invocation"
    // in browsers, where the implementation requires a Window/WorkerGlobalScope
    // receiver — the request never leaves the page.
    this.fetchImpl = options.fetchImpl ?? globalThis.fetch.bind(globalThis);
    this.timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;
    this.defaultHeaders = options.defaultHeaders ?? {};
    if (typeof this.fetchImpl !== "function") {
      throw new Error("OdpApiClient requires a fetch implementation");
    }
  }

  public async request<T>(path: string, options: RequestOptions = {}): Promise<T> {
    const { value } = await this.requestWithMeta<T>(path, options);
    return value;
  }

  /**
   * Like `request`, but also surfaces the response headers. The assisted-intake
   * promotion saga needs `Idempotency-Replayed` to tell the operator whether
   * the server answered from a prior durable receipt (a replay must be labeled,
   * not silently presented as a fresh write — handoff §8.8).
   */
  private async requestWithMeta<T>(
    path: string,
    options: RequestOptions = {},
  ): Promise<{ value: T; headers: Headers }> {
    const query = options.query
      ? Object.entries(options.query)
          .filter(([, value]) => value !== undefined && value !== "")
          .map(([key, value]) => `${encodeURIComponent(key)}=${encodeURIComponent(String(value))}`)
          .join("&")
      : "";
    const normalizedPath =
      this.baseUrl.endsWith("/api/v1") && path.startsWith("/api/v1/")
        ? path.slice("/api/v1".length)
        : path;
    const url = `${this.baseUrl}${normalizedPath}${query ? `?${query}` : ""}`;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), this.timeoutMs);
    try {
      const response = await this.fetchImpl(url, {
        method: options.method ?? "GET",
        signal: controller.signal,
        // The backend is the source of truth — never serve a stale cached
        // copy, otherwise a backend state change would not reach the UI.
        cache: "no-store",
        // defaultHeaders carry the caller's identity (subject/roles/tenant) and
        // are spread FIRST: a per-request correlation or idempotency key is
        // more specific than a client-construction default and must win, and
        // content-type must not be overridable at all.
        headers: {
          accept: "application/json",
          ...this.defaultHeaders,
          ...(options.body !== undefined ? { "content-type": "application/json" } : {}),
          ...(options.correlationId ? { [CORRELATION_ID_HEADER]: options.correlationId } : {}),
          ...(options.idempotencyKey ? { "Idempotency-Key": options.idempotencyKey } : {}),
          ...(options.ifMatch ? { "If-Match": options.ifMatch } : {}),
          ...(options.ifActorMatch ? { "If-Actor-Match": options.ifActorMatch } : {}),
        },
        body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
      });
      if (!response.ok) {
        // Read the body before throwing — the server's `detail` is the only
        // place the operator-facing refusal reason exists.
        let body: ApiErrorBody | undefined;
        try {
          body = (await response.json()) as ApiErrorBody;
        } catch {
          body = undefined;
        }
        throw new OdpApiError(`ODay API ${response.status} for ${path}`, {
          status: response.status,
          url,
          correlationId: response.headers.get(CORRELATION_ID_HEADER) ?? options.correlationId,
          body,
        });
      }
      return { value: (await response.json()) as T, headers: response.headers };
    } finally {
      clearTimeout(timer);
    }
  }

  health(): Promise<HealthResponse> {
    return this.request<HealthResponse>("/platform/health");
  }

  listAvmCases(): Promise<ListResponse<AvmCase>> {
    return this.request<ListResponse<AvmCase>>("/avm/cases");
  }

  createAvmCase(
    input: CreateAvmCaseInput,
    options: { correlationId?: string } = {},
  ): Promise<AvmCase & { created?: boolean; correlation_id?: string }> {
    return this.request("/avm/cases", {
      method: "POST",
      body: input,
      correlationId: options.correlationId,
    });
  }

  listAuditEvents(
    options: { correlationId?: string } = {},
  ): Promise<AuditEventsResponse> {
    return this.request<AuditEventsResponse>("/audit/events", {
      query: { correlation_id: options.correlationId },
    });
  }

  listInterventions(): Promise<ListResponse<InterventionSummary>> {
    return this.request<ListResponse<InterventionSummary>>("/interventions");
  }

  listAdliftReports(): Promise<ListResponse<AdliftReport>> {
    return this.request<ListResponse<AdliftReport>>("/adlift/reports");
  }

  listForecastAlerts(
    options: { level?: string } = {},
  ): Promise<ListResponse<ForecastAlert>> {
    return this.request<ListResponse<ForecastAlert>>("/forecastops/alerts", {
      query: { level: options.level },
    });
  }

  listForecasts(): Promise<ListResponse<ForecastOutputSummary>> {
    return this.request<ListResponse<ForecastOutputSummary>>("/forecastops/forecasts");
  }

  listPriceOpsPlans(
    options: {
      tenantId?: string;
      status?: string;
      limit?: number;
      offset?: number;
      sort?: string;
      order?: "asc" | "desc";
    } = {},
  ): Promise<ListResponse<PricePlanSummary>> {
    return this.request<ListResponse<PricePlanSummary>>("/priceops/plans", {
      query: {
        tenant_id: options.tenantId,
        status: options.status,
        limit: options.limit === undefined ? undefined : String(options.limit),
        offset: options.offset === undefined ? undefined : String(options.offset),
        sort: options.sort,
        order: options.order,
      },
    });
  }

  listExternalDataFreshness(): Promise<ExternalDataFreshnessResponse> {
    return this.request<ExternalDataFreshnessResponse>("/external-data/freshness");
  }


  /**
   * List heatzone scores from the most recent batch scoring run.
   * Returns an empty `items` array when no scoring job has been run yet.
   * Corresponds to GET /api/v1/heatzones (also available through the Web BFF).
   */
  listHeatzones(options: { limit?: number } = {}): Promise<ListResponse<HeatZoneScore>> {
    return this.request<ListResponse<HeatZoneScore>>("/api/v1/heatzones", {
      query: options.limit !== undefined ? { limit: String(options.limit) } : undefined,
    });
  }

  /**
   * List candidate sites that have passed hard-rule checks.
   * Corresponds to GET /api/v1/listings/candidates.
   */
  listCandidates(): Promise<{ candidates: CandidateSiteCard[] }> {
    return this.request<{ candidates: CandidateSiteCard[] }>("/api/v1/listings/candidates");
  }

  /**
   * List the latest SiteScore report per candidate site.
   * Corresponds to GET /api/v1/sitescore/reports.
   */
  listSiteScoreReports(): Promise<ListResponse<SiteScoreReportSummary>> {
    return this.request<ListResponse<SiteScoreReportSummary>>("/api/v1/sitescore/reports");
  }

  listNetplanScenarios(): Promise<ListResponse<NetPlanScenarioSummary>> {
    return this.request<ListResponse<NetPlanScenarioSummary>>("/netplan/scenarios");
  }

  listLearningReleases(
    options: { modelName?: string } = {},
  ): Promise<ListResponse<ModelReleaseSummary>> {
    return this.request<ListResponse<ModelReleaseSummary>>("/learninghub/releases", {
      query: { model_name: options.modelName },
    });
  }

  listLearningModels(): Promise<ListResponse<ModelVersionSummary>> {
    return this.request<ListResponse<ModelVersionSummary>>("/learninghub/models");
  }

  // ---------------------------------------------------------------------------
  // Operator Console — R4 typed contracts (ODP-OC-R4-001)
  // ---------------------------------------------------------------------------

  /** Fetch the full operator bootstrap/today payload. */
  getOperatorBootstrap(): Promise<OperatorBootstrapResponse> {
    return this.request<OperatorBootstrapResponse>("/api/v1/operator/bootstrap");
  }

  /** Fetch today operational snapshot (alias of bootstrap for FE compat). */
  getOperatorToday(): Promise<OperatorBootstrapResponse> {
    return this.request<OperatorBootstrapResponse>("/api/v1/operator/today");
  }

  /** List current work-queue issues. */
  listOperatorIssues(): Promise<ListResponse<OperatorWorkQueueItem>> {
    return this.request<ListResponse<OperatorWorkQueueItem>>("/api/v1/operator/issues");
  }

  /**
   * Transition an issue through its lifecycle.
   *
   * actionType: "triage" | "assign" | "actions" | "outcome"
   * Requires actorRoleId + actorName in payload.
   * Idempotency-Key header is sent when idempotencyKey is provided.
   */
  transitionOperatorIssue(
    issueId: string,
    actionType: OperatorIssueActionType,
    payload: OperatorIssueTransitionRequest,
    options: { correlationId?: string; idempotencyKey?: string } = {},
  ): Promise<OperatorIssueTransitionResponse> {
    return this.request<OperatorIssueTransitionResponse>(
      `/api/v1/operator/issues/${issueId}/${actionType}`,
      {
        method: "POST",
        body: payload,
        correlationId: options.correlationId,
        idempotencyKey: options.idempotencyKey,
      },
    );
  }

  /** List current pending approval decisions. */
  listOperatorApprovals(): Promise<ListResponse<OperatorApprovalItem>> {
    return this.request<ListResponse<OperatorApprovalItem>>("/api/v1/operator/approvals");
  }

  /**
   * Record an approval decision.
   *
   * status: "approved" | "returned" | "rejected"
   * reason is required and must be non-empty.
   * Idempotency-Key header is sent when idempotencyKey is provided.
   */
  decideOperatorApproval(
    approvalId: string,
    payload: OperatorApprovalDecisionRequest,
    options: { correlationId?: string; idempotencyKey?: string } = {},
  ): Promise<OperatorApprovalDecisionResponse> {
    return this.request<OperatorApprovalDecisionResponse>(
      `/api/v1/operator/approvals/${approvalId}/decision`,
      {
        method: "POST",
        body: payload,
        correlationId: options.correlationId,
        idempotencyKey: options.idempotencyKey,
      },
    );
  }

  /**
   * Unlock a locked evidence item by declaring its access purpose.
   *
   * privacyAcknowledged must be true for camera evidence.
   * retentionHours must not exceed 72 (policy ceiling).
   * Idempotency-Key header is sent when idempotencyKey is provided.
   */
  confirmOperatorEvidencePurpose(
    evidenceId: string,
    payload: OperatorEvidencePurposeRequest,
    options: { correlationId?: string; idempotencyKey?: string } = {},
  ): Promise<OperatorEvidencePurposeResponse> {
    return this.request<OperatorEvidencePurposeResponse>(
      `/api/v1/operator/evidence/${evidenceId}/purpose`,
      {
        method: "POST",
        body: payload,
        correlationId: options.correlationId,
        idempotencyKey: options.idempotencyKey,
      },
    );
  }

  /**
   * Reset the in-memory operator state to the canonical R4 seed.
   * Idempotent — used by integration tests and dev-environment setup.
   */
  resetOperatorSeed(
    options: { correlationId?: string } = {},
  ): Promise<{ status: string; message: string; correlation_id?: string }> {
    return this.request("/api/v1/operator/seed/reset", {
      method: "POST",
      correlationId: options.correlationId,
    });
  }

  // --- Product shell API methods (ODP-PGAP-SHELL-001) ---

  /** Aggregated first screen: status, tasks, approvals, decisions, freshness. */
  getShellHome(): Promise<ShellHomeResponse> {
    return this.request<ShellHomeResponse>("/api/v1/operator/shell/home");
  }

  /** Task Center list. Filters are server-applied; facets describe the unfiltered set. */
  getShellTasks(filters: ShellTaskFilters = {}): Promise<ShellTasksResponse> {
    return this.request<ShellTasksResponse>("/api/v1/operator/shell/tasks", {
      query: {
        sla: filters.sla,
        assignee: filters.assignee,
        status: filters.status,
        taskId: filters.taskId,
      },
    });
  }

  /**
   * Assign a task. `idempotencyKey` must be minted once per logical assignment
   * and retained across retries, or a retry will be applied twice.
   */
  assignShellTask(
    taskId: string,
    body: ShellTaskAssignRequest,
    options: { correlationId?: string; idempotencyKey?: string } = {},
  ): Promise<ShellTaskAssignResponse> {
    return this.request<ShellTaskAssignResponse>(
      `/api/v1/operator/shell/tasks/${encodeURIComponent(taskId)}/assignment`,
      {
        method: "POST",
        body,
        correlationId: options.correlationId,
        idempotencyKey: options.idempotencyKey,
      },
    );
  }

  /** Durable notification inbox for the acting role. */
  getShellNotifications(
    filters: { severity?: string; acknowledged?: boolean } = {},
  ): Promise<ShellNotificationsResponse> {
    return this.request<ShellNotificationsResponse>("/api/v1/operator/shell/notifications", {
      query: {
        severity: filters.severity,
        acknowledged:
          filters.acknowledged === undefined ? undefined : String(filters.acknowledged),
      },
    });
  }

  /** Acknowledge one notification for the acting role. */
  acknowledgeShellNotification(
    notificationId: string,
    options: { correlationId?: string; idempotencyKey?: string } = {},
  ): Promise<ShellWriteResponse> {
    return this.request<ShellWriteResponse>(
      `/api/v1/operator/shell/notifications/${encodeURIComponent(notificationId)}/acknowledgement`,
      {
        method: "POST",
        correlationId: options.correlationId,
        idempotencyKey: options.idempotencyKey,
      },
    );
  }

  getShellNotificationPreferences(): Promise<ShellPreferencesResponse> {
    return this.request<ShellPreferencesResponse>(
      "/api/v1/operator/shell/notifications/preferences",
    );
  }

  updateShellNotificationPreferences(
    body: ShellPreferences,
    options: { correlationId?: string; idempotencyKey?: string } = {},
  ): Promise<ShellPreferencesWriteResponse> {
    return this.request<ShellPreferencesWriteResponse>(
      "/api/v1/operator/shell/notifications/preferences",
      {
        method: "PUT",
        body,
        correlationId: options.correlationId,
        idempotencyKey: options.idempotencyKey,
      },
    );
  }

  /** Authorized cross-domain search + keyboard commands. */
  searchShell(query: string, options: { limit?: number } = {}): Promise<ShellSearchResponse> {
    return this.request<ShellSearchResponse>("/api/v1/operator/shell/search", {
      query: { q: query, limit: options.limit ? String(options.limit) : undefined },
    });
  }

  /** Role/workspace administration view. 403 for non-admin roles. */
  getShellAdmin(): Promise<ShellAdminResponse> {
    return this.request<ShellAdminResponse>("/api/v1/operator/shell/admin");
  }

  /** High-risk governed write: override a role's workspace grants. */
  updateShellRoleWorkspaces(
    roleId: string,
    body: { allowedWorkspaces: string[] },
    options: { correlationId?: string; idempotencyKey?: string } = {},
  ): Promise<ShellWriteResponse> {
    return this.request<ShellWriteResponse>(
      `/api/v1/operator/shell/admin/roles/${encodeURIComponent(roleId)}/workspaces`,
      {
        method: "PUT",
        body,
        correlationId: options.correlationId,
        idempotencyKey: options.idempotencyKey,
      },
    );
  }

  getShellSettings(): Promise<ShellSettingsResponse> {
    return this.request<ShellSettingsResponse>("/api/v1/operator/shell/settings");
  }

  updateShellSettings(
    values: Record<string, string>,
    options: { correlationId?: string; idempotencyKey?: string } = {},
  ): Promise<ShellSettingsWriteResponse> {
    return this.request<ShellSettingsWriteResponse>("/api/v1/operator/shell/settings", {
      method: "PUT",
      body: { values },
      correlationId: options.correlationId,
      idempotencyKey: options.idempotencyKey,
    });
  }

  /** Franchisee-scoped view. A separate resource from the operator console. */
  getShellFranchisee(storeId?: string): Promise<ShellFranchiseeResponse> {
    return this.request<ShellFranchiseeResponse>("/api/v1/operator/shell/franchisee", {
      query: { storeId },
    });
  }

  acknowledgeShellFranchiseeNotification(
    body: { notificationId: string; storeId?: string },
    options: { correlationId?: string; idempotencyKey?: string } = {},
  ): Promise<ShellWriteResponse> {
    return this.request<ShellWriteResponse>("/api/v1/operator/shell/franchisee/acknowledgement", {
      method: "POST",
      body,
      correlationId: options.correlationId,
      idempotencyKey: options.idempotencyKey,
    });
  }

  submitShellFranchiseeReport(
    body: {
      category: string;
      message: string;
      storeId?: string;
      attachments?: ShellFranchiseeReportAttachmentInput[];
    },
    options: { correlationId?: string; idempotencyKey?: string; ifActorMatch?: string } = {},
  ): Promise<ShellFranchiseeReportResponse> {
    return this.request<ShellFranchiseeReportResponse>(
      "/api/v1/operator/shell/franchisee/reports",
      {
        method: "POST",
        body,
        correlationId: options.correlationId,
        idempotencyKey: options.idempotencyKey,
        ifActorMatch: options.ifActorMatch,
      },
    );
  }

  // --- Network Listing Radar & Assisted Intake API methods ---

  getNetworkListings(
    options: { selectedHeatZoneId?: string; lens?: string; correlationId?: string } = {},
  ): Promise<NetworkListingRadarSnapshot> {
    const query: Record<string, string> = {};
    if (options.selectedHeatZoneId) query.selectedHeatZoneId = options.selectedHeatZoneId;
    if (options.lens) query.lens = options.lens;
    return this.request<NetworkListingRadarSnapshot>("/api/v1/operator/network-listings", {
      query,
      correlationId: options.correlationId,
    });
  }

  resetNetworkListings(
    options: { correlationId?: string } = {},
  ): Promise<NetworkListingRadarSnapshot> {
    return this.request<NetworkListingRadarSnapshot>("/api/v1/operator/network-listings/reset", {
      method: "POST",
      correlationId: options.correlationId,
    });
  }

  convertListing(
    listingId: string,
    payload: NetworkListingActorPayload,
    options: { correlationId?: string; idempotencyKey?: string } = {},
  ): Promise<ConvertListingResponse> {
    return this.request<ConvertListingResponse>(`/api/v1/operator/network-listings/listings/${encodeURIComponent(listingId)}/convert`, {
      method: "POST",
      body: payload,
      correlationId: options.correlationId,
      idempotencyKey: options.idempotencyKey,
    });
  }

  mergeListing(
    listingId: string,
    payload: NetworkListingMergePayload,
    options: { correlationId?: string; idempotencyKey?: string; ifMatch?: string; ifActorMatch?: string } = {},
  ): Promise<MergeListingResponse> {
    return this.request<MergeListingResponse>(`/api/v1/operator/network-listings/listings/${encodeURIComponent(listingId)}/merge`, {
      method: "POST",
      body: payload,
      correlationId: options.correlationId,
      idempotencyKey: options.idempotencyKey,
      ifMatch: options.ifMatch,
      ifActorMatch: options.ifActorMatch,
    });
  }

  archiveListing(
    listingId: string,
    payload: NetworkListingArchivePayload,
    options: { correlationId?: string; idempotencyKey?: string; ifMatch?: string; ifActorMatch?: string } = {},
  ): Promise<ArchiveListingResponse> {
    return this.request<ArchiveListingResponse>(`/api/v1/operator/network-listings/listings/${encodeURIComponent(listingId)}/archive`, {
      method: "POST",
      body: payload,
      correlationId: options.correlationId,
      idempotencyKey: options.idempotencyKey,
      ifMatch: options.ifMatch,
      ifActorMatch: options.ifActorMatch,
    });
  }

  submitIntake(
    payload: IntakeSubmitPayload,
    options: { correlationId?: string; idempotencyKey?: string } = {},
  ): Promise<AssistedIntake> {
    return this.request<AssistedIntake>("/api/v1/operator/network-listings/intake/submit", {
      method: "POST",
      body: payload,
      correlationId: options.correlationId,
      idempotencyKey: options.idempotencyKey,
    });
  }

  listIntakes(options: IntakeInboxQuery = {}): Promise<IntakeInboxPage> {
    const query: Record<string, string> = {};
    for (const [key, value] of Object.entries(options)) {
      if (value !== undefined && value !== null && value !== "") query[key] = String(value);
    }
    return this.request<IntakeInboxPage>("/api/v1/operator/network-listings/intake", {
      query,
    });
  }

  getIntake(intakeId: string): Promise<AssistedIntake> {
    return this.request<AssistedIntake>(`/api/v1/operator/network-listings/intake/${intakeId}`);
  }

  correctIntake(
    intakeId: string,
    payload: IntakeCorrectPayload,
    options: { correlationId?: string; idempotencyKey?: string; ifMatch?: string } = {},
  ): Promise<AssistedIntake> {
    return this.request<AssistedIntake>(`/api/v1/operator/network-listings/intake/${intakeId}/correct`, {
      method: "POST",
      body: payload,
      correlationId: options.correlationId,
      idempotencyKey: options.idempotencyKey,
      ifMatch: options.ifMatch,
    });
  }

  decideIntake(
    intakeId: string,
    payload: IntakeDecidePayload,
    options: { correlationId?: string; idempotencyKey?: string; ifMatch?: string } = {},
  ): Promise<AssistedIntake> {
    return this.request<AssistedIntake>(`/api/v1/operator/network-listings/intake/${intakeId}/decide`, {
      method: "POST",
      body: payload,
      correlationId: options.correlationId,
      idempotencyKey: options.idempotencyKey,
      ifMatch: options.ifMatch,
    });
  }

  retryIntake(
    intakeId: string,
    payload: NetworkListingActorPayload,
    options: { correlationId?: string; idempotencyKey?: string } = {},
  ): Promise<AssistedIntake> {
    return this.request<AssistedIntake>(`/api/v1/operator/network-listings/intake/${intakeId}/retry`, {
      method: "POST",
      body: payload,
      correlationId: options.correlationId,
      idempotencyKey: options.idempotencyKey,
    });
  }

  promoteIntake(
    intakeId: string,
    payload: IntakePromotePayload,
    options: { correlationId?: string; idempotencyKey?: string } = {},
  ): Promise<ConvertListingResponse> {
    return this.request<ConvertListingResponse>(`/api/v1/operator/network-listings/intake/${intakeId}/promote`, {
      method: "POST",
      body: payload,
      correlationId: options.correlationId,
      idempotencyKey: options.idempotencyKey,
    });
  }

  assignIntake(
    intakeId: string,
    payload: AssignmentRequest,
    options: { correlationId?: string; idempotencyKey?: string; ifMatch?: string } = {},
  ): Promise<AssignmentReceipt> {
    return this.request<AssignmentReceipt>(`/api/v1/intakes/${intakeId}/assignment`, {
      method: "PUT",
      body: payload,
      correlationId: options.correlationId,
      idempotencyKey: options.idempotencyKey,
      ifMatch: options.ifMatch,
    });
  }

  claimAssignment(
    assignmentId: string,
    payload: ReasonCommand,
    options: { correlationId?: string; idempotencyKey?: string; ifMatch?: string } = {},
  ): Promise<AssignmentReceipt> {
    return this.request<AssignmentReceipt>(`/api/v1/assignments/${assignmentId}/actions/claim`, {
      method: "POST",
      body: payload,
      correlationId: options.correlationId,
      idempotencyKey: options.idempotencyKey,
      ifMatch: options.ifMatch,
    });
  }

  listAssignmentTransferTargets(
    assignmentId: string,
    options: { correlationId?: string } = {},
  ): Promise<AssignmentTransferTargetPage> {
    return this.request<AssignmentTransferTargetPage>(
      `/api/v1/assignments/${encodeURIComponent(assignmentId)}/transfer-targets`,
      { method: "GET", correlationId: options.correlationId },
    );
  }

  transferAssignment(
    assignmentId: string,
    payload: AssignmentTransferRequest,
    options: { correlationId?: string; idempotencyKey?: string; ifMatch?: string } = {},
  ): Promise<AssignmentReceipt> {
    return this.request<AssignmentReceipt>(`/api/v1/assignments/${assignmentId}/actions/transfer`, {
      method: "POST",
      body: payload,
      correlationId: options.correlationId,
      idempotencyKey: options.idempotencyKey,
      ifMatch: options.ifMatch,
    });
  }

  completeAssignment(
    assignmentId: string,
    payload: ReasonCommand,
    options: { correlationId?: string; idempotencyKey?: string; ifMatch?: string } = {},
  ): Promise<AssignmentReceipt> {
    return this.request<AssignmentReceipt>(`/api/v1/assignments/${assignmentId}/actions/complete`, {
      method: "POST",
      body: payload,
      correlationId: options.correlationId,
      idempotencyKey: options.idempotencyKey,
      ifMatch: options.ifMatch,
    });
  }

  pauseSla(
    slaInstanceId: string,
    payload: SlaPauseRequest,
    options: { correlationId?: string; idempotencyKey?: string; ifMatch?: string } = {},
  ): Promise<SlaReceipt> {
    return this.request<SlaReceipt>(`/api/v1/sla-instances/${slaInstanceId}/actions/pause`, {
      method: "POST",
      body: payload,
      correlationId: options.correlationId,
      idempotencyKey: options.idempotencyKey,
      ifMatch: options.ifMatch,
    });
  }

  resumeSla(
    slaInstanceId: string,
    payload: ReasonCommand,
    options: { correlationId?: string; idempotencyKey?: string; ifMatch?: string } = {},
  ): Promise<SlaReceipt> {
    return this.request<SlaReceipt>(`/api/v1/sla-instances/${slaInstanceId}/actions/resume`, {
      method: "POST",
      body: payload,
      correlationId: options.correlationId,
      idempotencyKey: options.idempotencyKey,
      ifMatch: options.ifMatch,
    });
  }

  // -------------------------------------------------------------------------
  // Candidate promotion saga (ODP-INTAKE-UX-PROMOTION-001). These are the v1
  // assisted-intake contract routes (docs/api/openapi/
  // ODAY_PLUS_ASSISTED_LISTING_INTAKE_V1.yaml). Every write is a high-impact
  // mutation: Idempotency-Key and If-Match are REQUIRED, not optional, and the
  // response envelope carries `idempotencyReplayed` so the UI can label a
  // durable-receipt replay instead of presenting it as a fresh write.
  // -------------------------------------------------------------------------

  /** POST /api/v1/intakes/{intake_id}/promotion-requests (202). */
  async requestCandidatePromotion(
    intakeId: string,
    payload: PromotionRequest,
    options: { correlationId?: string; idempotencyKey: string; ifMatch: string },
  ): Promise<{ receipt: PromotionDecisionReceipt; idempotencyReplayed: boolean }> {
    const { value, headers } = await this.requestWithMeta<PromotionDecisionReceipt>(
      `/api/v1/intakes/${intakeId}/promotion-requests`,
      {
        method: "POST",
        body: payload,
        correlationId: options.correlationId,
        idempotencyKey: options.idempotencyKey,
        ifMatch: options.ifMatch,
      },
    );
    return { receipt: value, idempotencyReplayed: headers.get("Idempotency-Replayed") === "true" };
  }

  /** GET /api/v1/promotion-decisions/{promotion_decision_id} — lost-response recovery lookup. */
  getPromotionDecision(
    promotionDecisionId: string,
    options: { correlationId?: string } = {},
  ): Promise<PromotionDecisionReceipt> {
    return this.request<PromotionDecisionReceipt>(
      `/api/v1/promotion-decisions/${promotionDecisionId}`,
      { correlationId: options.correlationId },
    );
  }

  /** GET /api/v1/intakes/{intake_id}/promotion-decision — durable reload recovery. */
  getIntakePromotionDecision(
    intakeId: string,
    options: { correlationId?: string } = {},
  ): Promise<PromotionDecisionReceipt> {
    return this.request<PromotionDecisionReceipt>(
      `/api/v1/intakes/${intakeId}/promotion-decision`,
      { correlationId: options.correlationId },
    );
  }

  /** POST /api/v1/promotion-decisions/{id}/actions/review — independent second-actor decision. */
  async reviewPromotionDecision(
    promotionDecisionId: string,
    payload: ReviewDecisionRequest,
    options: { correlationId?: string; idempotencyKey: string; ifMatch: string },
  ): Promise<{ receipt: PromotionDecisionReceipt; idempotencyReplayed: boolean }> {
    const { value, headers } = await this.requestWithMeta<PromotionDecisionReceipt>(
      `/api/v1/promotion-decisions/${promotionDecisionId}/actions/review`,
      {
        method: "POST",
        body: payload,
        correlationId: options.correlationId,
        idempotencyKey: options.idempotencyKey,
        ifMatch: options.ifMatch,
      },
    );
    return { receipt: value, idempotencyReplayed: headers.get("Idempotency-Replayed") === "true" };
  }

  /** POST /api/v1/jobs/{job_id}/retry (202) — replay from a durable checkpoint. */
  async retryJob(
    jobId: string,
    payload: RetryRequest,
    options: { correlationId?: string; idempotencyKey: string; ifMatch: string },
  ): Promise<{ receipt: JobReceipt; idempotencyReplayed: boolean }> {
    const { value, headers } = await this.requestWithMeta<JobReceipt>(
      `/api/v1/jobs/${jobId}/retry`,
      {
        method: "POST",
        body: payload,
        correlationId: options.correlationId,
        idempotencyKey: options.idempotencyKey,
        ifMatch: options.ifMatch,
      },
    );
    return { receipt: value, idempotencyReplayed: headers.get("Idempotency-Replayed") === "true" };
  }

  /** GET /api/v1/jobs/{job_id}/receipt — authoritative durable job receipt. */
  async getJobReceipt(jobId: string): Promise<JobReceipt> {
    return this.request<JobReceipt>(`/api/v1/jobs/${jobId}/receipt`);
  }

  getAvmCase(caseId: string): Promise<AvmCase> {
    return this.request<AvmCase>(`/avm/cases/${caseId}`);
  }

  getAvmCaseReport(caseId: string): Promise<any> {
    return this.request<any>(`/avm/cases/${caseId}/report`);
  }

  getAvmCaseDataRoom(caseId: string): Promise<any> {
    return this.request<any>(`/avm/cases/${caseId}/dataroom`);
  }
}

// ---------------------------------------------------------------------------
// Assisted listing intake contract (ODP-OC-R5-011)
//
// These mirror modules/external_data/application/assisted_intake.py. The wire
// format carries `policyLabel` and `matchResult.outcomeLabel` inline but has
// NO `stageLabel`, so the stage labels below are the single shared source of
// truth for TypeScript callers instead of being re-typed per surface.
// ---------------------------------------------------------------------------

/** assisted_intake.INTAKE_STAGES */
export type IntakeStage =
  | "SUBMITTED"
  | "CHECKING_IDENTITY"
  | "CHECKING_SOURCE_POLICY"
  | "AWAITING_ASSISTED_ENTRY"
  | "RETRIEVING"
  | "PARSING"
  | "MATCHING"
  | "NEEDS_REVIEW"
  | "READY"
  | "QUARANTINED"
  | "FAILED";

export const INTAKE_STAGES: readonly IntakeStage[] = [
  "SUBMITTED",
  "CHECKING_IDENTITY",
  "CHECKING_SOURCE_POLICY",
  "AWAITING_ASSISTED_ENTRY",
  "RETRIEVING",
  "PARSING",
  "MATCHING",
  "NEEDS_REVIEW",
  "READY",
  "QUARANTINED",
  "FAILED",
] as const;

/** assisted_intake.STAGE_LABEL */
export const INTAKE_STAGE_LABEL: Record<IntakeStage, string> = {
  SUBMITTED: "已送出",
  CHECKING_IDENTITY: "識別檢查",
  CHECKING_SOURCE_POLICY: "來源政策",
  AWAITING_ASSISTED_ENTRY: "待人工補錄",
  RETRIEVING: "擷取中",
  PARSING: "解析中",
  MATCHING: "比對中",
  NEEDS_REVIEW: "待人工覆核",
  READY: "可決策",
  QUARANTINED: "已隔離",
  FAILED: "處理失敗",
};

/** assisted_intake.TERMINAL_STAGES */
export const TERMINAL_INTAKE_STAGES: readonly IntakeStage[] = [
  "NEEDS_REVIEW",
  "READY",
  "QUARANTINED",
  "FAILED",
  "AWAITING_ASSISTED_ENTRY",
] as const;

/** assisted_intake.SOURCE_POLICY_STATES */
export type SourcePolicyState =
  | "APPROVED_RETRIEVAL"
  | "ASSISTED_ENTRY_ONLY"
  | "AUTH_REQUIRED"
  | "SOURCE_BLOCKED"
  | "POLICY_UNKNOWN";

/** assisted_intake.SOURCE_POLICY_LABEL */
export const SOURCE_POLICY_LABEL: Record<SourcePolicyState, string> = {
  APPROVED_RETRIEVAL: "已核准擷取",
  ASSISTED_ENTRY_ONLY: "僅人工補錄",
  AUTH_REQUIRED: "需授權帳號",
  SOURCE_BLOCKED: "來源封鎖",
  POLICY_UNKNOWN: "政策未知",
};

/** assisted_intake.MATCH_OUTCOMES */
export type MatchOutcome =
  | "NEW"
  | "EXACT_DUPLICATE"
  | "REVISION"
  | "POSSIBLE_MATCH"
  | "QUARANTINED";

/** assisted_intake.MATCH_OUTCOME_LABEL */
export const MATCH_OUTCOME_LABEL: Record<MatchOutcome, string> = {
  NEW: "新物件",
  EXACT_DUPLICATE: "完全重複",
  REVISION: "版本更新",
  POSSIBLE_MATCH: "疑似重複",
  QUARANTINED: "已隔離",
};

/**
 * assisted_intake.IDENTITY_FIELDS — correcting any of these requires a reason
 * (the server returns 422 without one), so the dialog must demand it up front.
 */
export const INTAKE_IDENTITY_FIELDS = [
  "providerListingId",
  "address",
  "rent",
  "areaPing",
] as const;

/** assisted_intake.CORRECTABLE_FIELDS */
export const INTAKE_CORRECTABLE_FIELDS = [
  ...INTAKE_IDENTITY_FIELDS,
  "floor",
  "listingType",
  "listingStatus",
] as const;

export type IntakeCorrectableField = (typeof INTAKE_CORRECTABLE_FIELDS)[number];

/** assisted_intake.ASSISTED_ENTRY_REQUIRED_FIELDS */
export const ASSISTED_ENTRY_REQUIRED_FIELDS = ["address", "rent", "areaPing"] as const;

/** Accepted by NetworkListingService.decide_intake. */
export type IntakeDecideAction =
  | "create"
  | "revise"
  | "duplicate"
  | "quarantine"
  | "reject";

export type IntakeFieldValue = string | number | boolean | null;

export type IntakeFieldCell = {
  key: string;
  label: string;
  sourceValue: IntakeFieldValue;
  normalizedValue: IntakeFieldValue;
  correctedValue: IntakeFieldValue;
  correctionReason: string | null;
  identity: boolean;
  lowConfidence: boolean;
  masked?: boolean;
  mask_reason_code?: string;
};

export type MatchSignalDto = {
  key: string;
  label: string;
  agrees: boolean;
  detail: string;
};

export type MatchResultDto = {
  /** Resource reads may retain only part of the recorded match evidence. */
  outcome?: MatchOutcome | null;
  outcomeLabel?: string | null;
  confidence?: number | null;
  targetListingId?: string | null;
  agreeingSignals?: MatchSignalDto[] | null;
  contradictingSignals?: MatchSignalDto[] | null;
  summary?: string | null;
};

/**
 * Written by decide/correct/promote/merge so the audit trail keeps the
 * before/after values and the risk disclosure made at the point of decision.
 */
export type IntakeAuditMetadata = {
  beforeAfter?: Record<string, { before?: IntakeFieldValue; after?: IntakeFieldValue }>;
  /** The caller-supplied text the operator was shown and accepted. */
  riskSummary?: string;
  /** True only when the operator explicitly acknowledged `riskSummary`. */
  riskAcknowledged?: boolean;
  /**
   * Server-derived description of what the write actually did. Kept separate
   * from `riskSummary` so it is never mistaken for acknowledged text.
   */
  effectSummary?: string;
  [key: string]: unknown;
};

export type IntakeAuditEvent = {
  id: string;
  occurredAt: string;
  actorRoleId: string;
  actorName: string;
  action: string;
  targetId: string;
  message: string;
  correlationId: string | null;
  metadata?: IntakeAuditMetadata;
};

export type IntakeFailure = {
  code: string;
  summary: string;
  nextAction: string;
  retryable: boolean;
};

export type AssistedIntake = {
  id: string;
  originalUrl: string | null;
  canonicalUrl: string | null;
  submitter: string | null;
  owner: string | null;
  submittedBy?: string | null;
  ownerSubjectId?: string | null;
  assignedAreaId?: string | null;
  submittedAt?: string | null;
  updatedAt?: string | null;
  lastObservedAt?: string | null;
  masked?: boolean;
  restricted?: boolean | null;
  heatZoneId: string | null;
  intakeMethod?: "URL" | "MANUAL" | "CSV" | "APPROVED_FEED";
  stage: IntakeStage;
  sourceId: string | null;
  policy: SourcePolicyState;
  policyLabel: string | null;
  policyReason: string | null;
  rawSnapshot: Record<string, unknown> | null;
  snapshotId: string | null;
  capturedAt: string | null;
  parserVersion: string | null;
  correlationId: string | null;
  parsedFields: Record<string, IntakeFieldCell>;
  matchResult: MatchResultDto | null;
  auditEvents: IntakeAuditEvent[];
  idempotencyKey?: string | null;
  failure?: IntakeFailure | null;
  /**
   * Whether the retry command accepts this case from this caller now. List and
   * detail reads supply it; `null` means its job could not be read, and command
   * receipts omit it. An active cutover is not included: the command states it.
   */
  retryAvailable?: boolean | null;
  version: number;
  assignmentId?: string | null;
  assignmentVersion?: number | null;
  assignmentStatus?: AssignmentState | null;
  slaInstanceId?: string | null;
  slaVersion?: number | null;
  slaState?: string | null;
  slaReceipt?: string | null;
  dueAt?: string | null;
};

export type IntakeInboxQuery = {
  selectedHeatZoneId?: string;
  page?: number;
  pageSize?: number;
  search?: string;
  savedView?: string;
  intakeMethod?: string;
  intakeStage?: string;
  matchOutcome?: string;
  slaState?: string;
  sourceId?: string;
  submittedBy?: string;
  ownerId?: string;
  assignmentStatus?: AssignmentState;
  assignedAreaId?: string;
  observedFrom?: string;
  observedTo?: string;
  updatedFrom?: string;
  updatedTo?: string;
  masked?: boolean;
  restricted?: boolean;
  retryable?: boolean;
  sortBy?: string;
  sortOrder?: "asc" | "desc";
};

export type IntakeInboxPage = {
  items: AssistedIntake[];
  total: number;
  page: number;
  pageSize: number;
  counts: { needsReview: number; awaitingEntry: number; processing: number; blocked: number; ready: number };
  evidenceState: "complete" | "partial" | "degraded";
};

export type NetworkListingRadarSnapshot = {
  source: string;
  heatZones: Array<{
    id: string;
    label: string;
    rank: number;
    centroid: [number, number];
    demandGap: number;
    competitionIndex: number;
    cannibalizationRisk: string;
    rentBand: string;
    confidence: number;
    recommendedLens: string;
    reasons: string[];
    risks: string[];
    nextStep: string;
  }>;
  listingSources: Array<{
    id: string;
    name: string;
    status: string;
    complianceNote: string;
    lastSyncedAt: string;
  }>;
  listings: Array<{
    id: string;
    sourceId: string;
    sourceListingId: string;
    heatZoneId: string | null;
    address: string;
    status: string;
    rentPerMonth: number;
    areaPing: number;
    floor: string;
    frontageMeters: number | null;
    geocodeConfidence: number | null;
    /** Null or absent means unmeasured; [] records no failures, not promotion authorization. */
    hardRuleFailures: NetworkListingReadResponse["hardRuleFailures"];
    hardRuleSummary: string;
    sourceEvidence: string[];
    fitScore: number | null;
    firstSeenAt: string;
    sourceUrl: string;
    contentFingerprint?: string;
    latitude?: number | null;
    longitude?: number | null;
    h3Index?: string | null;
    snapshotId?: string | null;
  }>;
  candidates: Array<{
    id: string;
    listingId: string;
    heatZoneId: string;
    title: string;
    address: string;
    status: string;
    score: number;
    recommendation: string;
    modelVersion: string;
    datasetSnapshotId: string;
    missingData: string[];
    reviewId?: string | null;
  }>;
  siteReviews: any[];
  assistedIntakes: AssistedIntake[];
  expansionSteps: any[];
  selectedHeatZoneId: string;
  selectedLens: string;
  auditEvents: any[];
  correlationId: string | null;
  counts: {
    heatZones: number;
    listings: number;
    candidates: number;
    siteReviews: number;
    assistedIntakes: number;
  };
};

export type ConvertListingResponse = {
  listing: any;
  candidate: any;
  created: boolean;
  auditEvent: any;
  candidateCount: number;
  correlationId: string | null;
  expansionSteps: any[];
};

export type MergeListingResponse = {
  actorSubjectId: string;
  actorRoleId: string;
  idempotencyKey: string;
  source: any;
  target: any;
  sourceEvidenceRetained: string[];
  auditEvent: any;
  correlationId: string | null;
  expansionSteps: any[];
};

export type ArchiveListingResponse = {
  actorSubjectId: string;
  actorRoleId: string;
  idempotencyKey: string | null;
  listing: any;
  auditEvent: any;
  correlationId: string | null;
  expansionSteps: any[];
};

export type NetworkListingActorPayload = {
  actorRoleId?: string;
  actorName?: string | null;
  reason?: string | null;
};

export type NetworkListingArchivePayload = NetworkListingActorPayload & {
  /** Constraint checked against the trusted principal; never an identity grant. */
  expectedActorSubjectId?: string | null;
};

/**
 * The disclosure a high-impact write must carry.
 *
 * `riskSummary` is the exact text shown to the operator and `riskAcknowledged`
 * records that they accepted it; both are stored in the audit event. They are
 * required (not optional) so a caller cannot omit the disclosure and have the
 * server 422 at runtime — the server rejects a missing or unacknowledged
 * summary rather than inventing one.
 */
export type RiskDisclosure = {
  riskSummary: string;
  riskAcknowledged: boolean;
};

export type NetworkListingMergePayload = NetworkListingActorPayload &
  RiskDisclosure & {
    targetListingId: string;
    targetIfMatch?: string;
    expectedActorSubjectId?: string | null;
  };

export type IntakeSubmitPayload = {
  url: string;
  heatZoneId?: string | null;
  actorRoleId?: string;
  actorName?: string | null;
};

export type IntakeCorrectPayload = RiskDisclosure & {
  /** Keyed by IntakeCorrectableField; a reason is mandatory for identity fields. */
  fields: Partial<Record<IntakeCorrectableField, IntakeFieldValue>>;
  reason?: string | null;
  actorRoleId?: string;
  actorName?: string | null;
};

export type IntakeDecidePayload = RiskDisclosure & {
  action: IntakeDecideAction;
  reason?: string | null;
  actorRoleId?: string;
  actorName?: string | null;
};

export type IntakePromotePayload = NetworkListingActorPayload & RiskDisclosure;

/**
 * Pin every hand-written narrowing to its generated counterpart.
 *
 * Each narrowing above is deliberately stricter than the server's schema (a
 * required `riskAcknowledged` where Pydantic's default renders it optional; a
 * `IntakeDecideAction` union where the schema says `string`). Strictness is
 * only safe while the narrowing remains *assignable* to the generated type: if
 * the server renames or retypes a field, the narrowing silently stops
 * describing the real request and callers keep compiling against a fiction.
 *
 * `AssertAssignable` makes that a build failure instead. These are type-level
 * only and emit no runtime code.
 */
type AssertAssignable<Narrow extends Wide, Wide> = Narrow;

type _PinIntakeSubmit = AssertAssignable<IntakeSubmitPayload, GeneratedIntakeSubmitPayload>;
type _PinIntakeCorrect = AssertAssignable<IntakeCorrectPayload, GeneratedIntakeCorrectPayload>;
type _PinIntakeDecide = AssertAssignable<IntakeDecidePayload, GeneratedIntakeDecidePayload>;
type _PinIntakePromote = AssertAssignable<IntakePromotePayload, GeneratedIntakePromotePayload>;
type _PinListingActor = AssertAssignable<
  NetworkListingActorPayload,
  GeneratedNetworkListingActorPayload
>;
type _PinListingMerge = AssertAssignable<
  NetworkListingMergePayload,
  GeneratedNetworkListingMergePayload
>;
type _PinCreateAvmCase = AssertAssignable<
  CreateAvmCaseInput,
  GeneratedAVMCasePayload
>;

/**
 * Build a client from explicit options or the environment. Returns `null`
 * when no base URL is configured, signalling callers to use fixture data.
 */
export function createOdpApiClient(
  options: Partial<OdpApiClientOptions> & {
    env?: Record<string, string | undefined>;
  } = {},
): OdpApiClient | null {
  const baseUrl = options.baseUrl ?? resolveApiBaseUrl(options.env);
  if (!baseUrl) {
    return null;
  }
  return new OdpApiClient({
    baseUrl,
    fetchImpl: options.fetchImpl,
    timeoutMs: options.timeoutMs,
    defaultHeaders: options.defaultHeaders,
  });
}
