/**
 * GENERATED FILE — DO NOT EDIT.
 *
 * Source:    packages/openapi-client/openapi.json
 * Generator: delivery_toolchain/openapi/generate_client.py
 *
 * Regenerate with:
 *   python3 delivery_toolchain/openapi/export_openapi.py     # refresh the artifact from the app
 *   python3 delivery_toolchain/openapi/generate_client.py    # refresh this file
 *
 * CI runs `delivery_toolchain/openapi/check_drift.py`, which fails if this file does not
 * match the artifact, or the artifact does not match the live API.
 */

/* eslint-disable */


/** OpenAPI 3.1.0 — ODay Plus API v0.1.0 */

export const API_VERSION = "0.1.0";



/** AVMAttachmentRevokeCommand */
export type AVMAttachmentRevokeCommand = {
  expectedVersion: string;
  reason: string;
};

/** AVMAttachmentUploadCommand */
export type AVMAttachmentUploadCommand = {
  contentType: string;
  dataBase64: string;
  documentId: string;
  expectedVersion: string;
  expiresAt?: string | null;
  filename: string;
  reason: string;
};

/** AVMCasePayload */
export type AVMCasePayload = {
  asset_book_value: number;
  asset_book_value_includes_equipment?: boolean | null;
  asset_in_service_date?: string | null;
  comparable_multiples?: number[];
  created_by: string;
  depreciation_effective_date?: string | null;
  depreciation_method?: string | null;
  equipment_depreciation_basis?: string | null;
  equipment_fair_value: number;
  equipment_original_cost?: number | null;
  forecast_gm_next_12m: number;
  gm_ttm: number;
  idempotency_key?: string | null;
  lease_liability?: number;
  liquidity_discount?: number;
  prediction_origin_time?: string | null;
  quality_score?: number | null;
  residual_value_ratio?: number | null;
  source_snapshot_ids?: string[];
  store_id: string;
  useful_life_months?: number | null;
  working_capital?: number;
};

/** AVMCommand */
export type AVMCommand = {
  expectedVersion: string;
  reason: string;
  reservePrice?: number | null;
};

/** AVMCreateCommand */
export type AVMCreateCommand = {
  valuationInput: Record<string, unknown>;
};

/** AcquisitionGapPayload */
export type AcquisitionGapPayload = {
  current_uncertainty_pct?: number;
  decision_sensitivity?: number;
  domain: string;
  estimated_cost_units?: number;
  estimated_latency_hours?: number;
  expected_uncertainty_reduction_pct?: number;
  gap_id: string;
  measure: string;
  priority_rank?: number;
  quota_units?: number;
  rationale?: string;
  recommended_source_ids?: string[] | null;
  survey_effort_hours?: number;
};

/** ActionPayload */
export type ActionPayload = {
  action_spec?: Record<string, unknown>;
  actor: string;
  command_context?: LifecycleCommandContext | null;
  expectedActorSubjectId?: string | null;
  expectedTenantId?: string | null;
  expected_version?: unknown;
};

/** ActorPayload */
export type ActorPayload = {
  actor: string;
};

/** AdLiftIncrementalityJobPayload */
export type AdLiftIncrementalityJobPayload = {
  campaigns?: Record<string, unknown>[];
  generated_at?: string | null;
  idempotency_key?: string | null;
};

/** AddressCorrectionPayload */
export type AddressCorrectionPayload = {
  actor?: string | null;
  actorName?: string | null;
  actorRoleId?: string | null;
  actor_id?: string | null;
  city?: string | null;
  district?: string | null;
  expected_revision?: number | null;
  geocode_confidence?: number | null;
  geocode_precision?: string | null;
  latitude?: number | null;
  longitude?: number | null;
  normalized_address?: string | null;
  raw_address?: string | null;
  reason: string;
  risk_acknowledged?: boolean;
  road?: string | null;
  village?: string | null;
};

/** AddressRollbackPayload */
export type AddressRollbackPayload = {
  actor?: string | null;
  actor_id?: string | null;
  expected_revision?: number | null;
  reason: string;
};

/** AdjustPayload */
export type AdjustPayload = {
  action_spec?: Record<string, unknown> | null;
  actor: string;
  command_context?: LifecycleCommandContext | null;
  expectedActorSubjectId?: string | null;
  expectedTenantId?: string | null;
  expected_outcome?: string | null;
  expected_version?: number | null;
  planned_end?: string | null;
  planned_start?: string | null;
  reason: string;
  rollback_plan?: string | Record<string, unknown> | null;
};

/** ApiError */
export type ApiError = {
  code: "AUTHENTICATION_REQUIRED" | "ROLE_DENIED" | "TENANT_SCOPE_DENIED" | "SCOPE_DENIED" | "OWNERSHIP_REQUIRED" | "ASSIGNMENT_SCOPE_DENIED" | "SOURCE_SCOPE_DENIED" | "FIELD_MASKED" | "DATA_CLASSIFICATION_DENIED" | "PURPOSE_REQUIRED" | "PRECONDITION_REQUIRED" | "VERSION_CONFLICT" | "WORKFLOW_STATE_DENIED" | "OWNER_CONFLICT" | "SECOND_ACTOR_REQUIRED" | "SELF_REVIEW_DENIED" | "RISK_ACKNOWLEDGEMENT_REQUIRED" | "SOURCE_POLICY_DENIED" | "SOURCE_POLICY_UNKNOWN" | "SOURCE_AUTH_REQUIRED" | "LEGAL_HOLD_CONFLICT" | "RETENTION_NOT_REACHED" | "RESIDENCY_DENIED" | "EXPORT_APPROVAL_REQUIRED" | "PURGE_APPROVAL_REQUIRED" | "QUARANTINE_RELEASE_DENIED" | "PROMOTION_APPROVAL_REQUIRED" | "RESTRICTED_EXPORT_DENIED" | "BREAK_GLASS_DENIED" | "DEPENDENCY_CONFLICT" | "DUPLICATE_CANDIDATE" | "IDEMPOTENCY_KEY_REUSED" | "RETRY_BUDGET_EXHAUSTED" | "CHECKPOINT_UNAVAILABLE" | "JOB_FENCE_REJECTED" | "SLA_PAUSE_DENIED" | "DECISION_INCOMPLETE" | "BACKPRESSURE_ACTIVE" | "RATE_LIMITED" | "RESOURCE_NOT_FOUND" | "VALIDATION_FAILED" | "FIELD_REQUIRED" | "CURSOR_INVALID" | "CURSOR_EXPIRED" | "INTERNAL_ERROR";
  correlation_id: string;
  current_version?: number | null;
  field_errors?: FieldError[];
  message: string;
  next_action: "RETRY" | "REFRESH" | "CORRECT_INPUT" | "REQUEST_ACCESS" | "CONTACT_SUPPORT" | "WAIT" | null;
  occurred_at: string;
  reason_code?: string | null;
  retry_after_seconds?: number | null;
  retryable: boolean;
};

/** POST /operator/growth/approvals/{id}/decision — approve / reject. */
export type ApprovalDecisionPayload = {
  actorName?: string | null;
  actorRoleId?: string | null;
  decision: string;
  reason?: string;
};

/** Write body for POST /operator/approvals/{approval_id}/decision.

reason is required for all decisions to enforce audit traceability.
High-risk approvals additionally validate non-empty reason at the
service layer. */
export type ApprovalDecisionRequest = {
  actorName?: string | null;
  actorRoleId: string;
  reason: string;
  status: "approved" | "returned" | "rejected";
};

/** Response envelope for approval decision writes. */
export type ApprovalDecisionResponse = {
  approvalId: string;
  auditEventId: string;
  correlationId?: string | null;
  newStatus: string;
};

/** ApprovalReadContext */
export type ApprovalReadContext = {
  actor_subject_id: string;
  intervention_id: string;
  policy_version: string;
  schema_version: number;
  snapshot_sha256: string;
  store_id: string;
  tenant_id: string;
  version: number;
};

/** ApproveFlagPayload */
export type ApproveFlagPayload = {
  approver?: string | null;
  configuration_version?: number | null;
  reason: string;
  riskAcknowledged: boolean;
};

/** AreaPlanningDraftCommandResponse */
export type AreaPlanningDraftCommandResponse = {
  auditEventIds: string[];
  draft: AreaPlanningDraftResponse;
  receiptId: string;
  replayed: boolean;
};

/** AreaPlanningDraftInput */
export type AreaPlanningDraftInput = {
  budget?: number | null;
  candidateIds?: string[];
  expectedVersion?: number | null;
  heatZoneId: string;
  name: string;
  quarter?: string | null;
};

/** AreaPlanningDraftListResponse */
export type AreaPlanningDraftListResponse = {
  heatZoneId: string;
  items: AreaPlanningDraftResponse[];
};

/** AreaPlanningDraftMaterializeInput */
export type AreaPlanningDraftMaterializeInput = {
  expectedVersion: number;
};

/** AreaPlanningDraftResponse */
export type AreaPlanningDraftResponse = {
  budget: number | null;
  candidateIds: string[];
  createdAt: string;
  createdBy: string;
  draftId: string;
  heatZoneId: string;
  materializedBy: string | null;
  name: string;
  nativeScenarioId: string | null;
  quarter: string | null;
  status: "DRAFT" | "MATERIALIZED";
  tenantId: string;
  updatedAt: string;
  version: number;
};

/** AssignPayload */
export type AssignPayload = {
  actor: string;
  assignee: string;
  command_context?: LifecycleCommandContext | null;
  expectedActorSubjectId?: string | null;
  expectedTenantId?: string | null;
  expected_version?: number | null;
  role?: string | null;
};

/** AssignmentReceipt */
export type AssignmentReceipt = {
  assignment_id: string;
  audit_event_id: string;
  due_at: string;
  owner_subject_id: string;
  status: AssignmentStatus;
  version: number;
};

/** AssignmentRequest */
export type AssignmentRequest = {
  due_at: string;
  handoff_note?: string | null;
  owner_role: string;
  owner_subject_id: string;
  reason: string;
};

/** AssignmentState */
export type AssignmentState = "UNASSIGNED" | "ASSIGNED" | "CLAIMED" | "TRANSFERRED" | "ESCALATED" | "COMPLETED";

/** AssignmentStatus */
export type AssignmentStatus = "ASSIGNED" | "CLAIMED" | "TRANSFERRED" | "ESCALATED" | "COMPLETED";

/** AssignmentTransferRequest */
export type AssignmentTransferRequest = {
  due_at?: string | null;
  handoff_note: string;
  reason: string;
  target_owner_role: string;
  target_owner_subject_id: string;
};

/** AssignmentTransferTarget */
export type AssignmentTransferTarget = {
  display_name: string;
  owner_role: string;
  subject_id: string;
};

/** AssignmentTransferTargetPage */
export type AssignmentTransferTargetPage = {
  assignment_id: string;
  assignment_version: number;
  items: AssignmentTransferTarget[];
};

/** Write body for POST /operator/store-ops/issues/{issue_id}/attachments. */
export type AttachmentUploadRequest = {
  actorName?: string | null;
  actorRoleId: string;
  classification?: "site_photo" | "lease_scan" | "controlled_document" | "general";
  contentBase64?: string | null;
  fileType?: string;
  filename: string;
  note?: string | null;
  sensitivityLevel?: "controlled" | "restricted" | "public";
};

/** AuditReference */
export type AuditReference = {
  action: string;
  audit_event_id: string;
  occurred_at: string;
  reason_code?: string | null;
  result: AuditResult;
};

/** AuditResult */
export type AuditResult = "ALLOWED" | "DENIED" | "SUCCEEDED" | "FAILED" | "MASKED";

/** BatchIntakeMethod */
export type BatchIntakeMethod = "MANUAL" | "CSV" | "APPROVED_FEED";

/** BatchIntakeReceipt */
export type BatchIntakeReceipt = {
  accepted_count: number;
  batch_id: string;
  correlation_id: string;
  rejected_count: number;
  rows: BatchRowReceipt[];
  submitted_at: string;
};

/** BatchIntakeRequest */
export type BatchIntakeRequest = {
  batch_id: string;
  method: BatchIntakeMethod;
  rows: ManualIntakeRow[];
  scope: ScopeContext;
};

/** BatchRowReceipt */
export type BatchRowReceipt = {
  client_row_id?: string | null;
  error?: ApiError | null;
  intake_id?: string | null;
  row_index: number;
  status: BatchRowStatus;
};

/** BatchRowStatus */
export type BatchRowStatus = "ACCEPTED" | "REJECTED" | "REPLAYED";

/** BatchSiteContextPayload */
export type BatchSiteContextPayload = {
  period_grain?: string;
  period_key?: string | null;
  site_ids: string[];
};

/** BoundReviewDecisionPayload */
export type BoundReviewDecisionPayload = {
  conditions?: string;
  decision: string;
  expectedActorSubjectId: string;
  expectedApprovalId: string;
  expectedCandidateDigest: string;
  expectedCandidateId: string;
  expectedDecisionVersion: number;
  expectedReportId: string;
  expectedReportVersion: number;
  expectedTenantId: string;
  overrideAck?: boolean;
  reason: string;
  requiredData?: string[];
};

/** CampaignBudgetProposalPayload */
export type CampaignBudgetProposalPayload = {
  budget_amount: string;
  budget_currency: string;
  declared_data_version: string;
  reason: string;
};

/** CampaignCreatePayload */
export type CampaignCreatePayload = {
  budget_amount: string;
  budget_currency: string;
  channel: string;
  creative_reference?: string | null;
  declared_data_version: string;
  name: string;
  period_end: string;
  period_start: string;
  reason: string;
  treatment_store_ids: string[];
};

/** CancelCanonicalIntakeAuthorizationWaitRequest */
export type CancelCanonicalIntakeAuthorizationWaitRequest = {
  reason: string;
};

/** CandidateDisposition */
export type CandidateDisposition = "KEEP_HISTORICAL" | "REASSIGN" | "REQUIRE_REVIEW";

/** CandidateDispositionRequest */
export type CandidateDispositionRequest = {
  candidate_site_id: string;
  disposition: "KEEP_HISTORICAL" | "REQUIRE_REVIEW" | "REASSIGN";
  expected_version: number;
  target_property_id?: string | null;
};

/** CandidateReassignment */
export type CandidateReassignment = {
  candidate_site_id: string;
  disposition: CandidateDisposition;
  target_property_id?: string | null;
};

/** Selectors only; identity/classification/retention come from owners. */
export type CanonicalEvidenceExportPayload = {
  decision_id: string;
  expected_decision_version: number;
  expected_document_sha256?: string | null;
  format?: "json";
  from_time: string;
  program_label?: string | null;
  reason: string;
  sections: ("decision_log" | "audit")[];
  to_time: string;
};

/** CanonicalEvidenceLedgerResponse */
export type CanonicalEvidenceLedgerResponse = {
  correlation_export_ids: string[];
  correlation_id: string | null;
  correlation_match_count: number | null;
  observer_coverage: LedgerObserverCoverage;
  tenant_id: string;
  tenant_retained_count: number;
  tenant_retained_digest: string;
};

/** CanonicalForecastMonitoringPayload */
export type CanonicalForecastMonitoringPayload = {
  current_ids: string[];
  horizon_days: number;
  reference_ids: string[];
  store_id: string;
};

/** CanonicalIdentityJobReceipt */
export type CanonicalIdentityJobReceipt = {
  attempt: number;
  audit_event_id: string;
  cancellation_requested_at: string | null;
  checkpoint: string;
  correlation_id: string;
  decision_id: string;
  intake_id: string;
  job_id: string;
  match_case_id: string;
  max_attempts: number;
  status: "QUEUED" | "RUNNING" | "SUCCEEDED" | "FAILED" | "RETRYING" | "CANCELLED" | "DEAD_LETTER";
  timeout_at: string;
  version: number;
};

/** CanonicalIdentityJobSummary */
export type CanonicalIdentityJobSummary = {
  attempt: number;
  cancellation_requested_at: string | null;
  checkpoint: string;
  correlation_id: string;
  decision_id: string;
  intake_id: string;
  job_id: string;
  match_case_id: string;
  max_attempts: number;
  status: "QUEUED" | "RUNNING" | "SUCCEEDED" | "FAILED" | "RETRYING" | "CANCELLED" | "DEAD_LETTER";
  timeout_at: string;
  version: number;
};

/** CanonicalIdentityPlanningContext */
export type CanonicalIdentityPlanningContext = {
  anchors: IdentityPlanningAnchor[];
  candidate_sites: IdentityPlanningCandidate[];
  intake_id: string;
  intake_version: number;
  listing_input?: CanonicalListingInputReference | null;
  listings: IdentityPlanningListing[];
  match_case_id: string;
  match_case_version: number;
  properties: IdentityPlanningProperty[];
  source_identity_edges: IdentityPlanningEdge[];
};

/** CanonicalIdentityReceipt */
export type CanonicalIdentityReceipt = {
  audit_event_id: string;
  correlation_id: string;
  decision_id: string;
  job_id: string | null;
  job_status?: "QUEUED" | "RUNNING" | "SUCCEEDED" | "FAILED" | "RETRYING" | "CANCELLED" | "DEAD_LETTER" | null;
  match_case_id: string;
  match_case_version: number;
  review_audit_event_id?: string | null;
  status: "PENDING_REVIEW" | "APPROVED" | "REJECTED" | "EXECUTING" | "EXECUTED" | "FAILED";
  version: number;
};

/** CanonicalIdentitySummary */
export type CanonicalIdentitySummary = {
  decision_id: string;
  decision_type: "MERGE" | "SPLIT" | "CREATE" | "REVISE" | "DUPLICATE";
  intake_id: string;
  intake_version: number;
  job_id: string | null;
  job_status: "QUEUED" | "RUNNING" | "SUCCEEDED" | "FAILED" | "RETRYING" | "CANCELLED" | "DEAD_LETTER" | null;
  job_version: number | null;
  match_case_id: string;
  match_case_version: number;
  plan: MergePlan | SplitPlan | ListingPlan | ExactIdentityPlan;
  proposer_service_principal?: "native-intake-identity" | null;
  proposer_subject_id: string | null;
  reviewer_subject_id: string | null;
  status: "DRAFT" | "PENDING_REVIEW" | "APPROVED" | "REJECTED" | "EXECUTING" | "EXECUTED" | "FAILED" | "REVERSAL_PENDING" | "REVERSED" | "SUPERSEDED";
  version: number;
};

/** CanonicalIntakeAssistedEntryRequestReceipt */
export type CanonicalIntakeAssistedEntryRequestReceipt = {
  audit_event_id: string;
  correction_ids: string[];
  correlation_id: string;
  intake_id: string;
  outbox_event_id: string;
  request_id: string;
  requested_at: string;
  status: "REQUESTED";
  version: number;
};

/** CanonicalIntakeCancellationReceipt */
export type CanonicalIntakeCancellationReceipt = {
  audit_event_id: string;
  cancelled_at: string;
  correlation_id: string;
  intake_id: string;
  outbox_event_id: string;
  processing_state: "CANCELLED";
  transition_id: string;
  version: number;
};

/** CanonicalIntakeCommandWithdrawalReceipt */
export type CanonicalIntakeCommandWithdrawalReceipt = {
  audit_event_id: string;
  cancellation_id: string;
  correlation_id: string;
  intake_id: string;
  job_id: string | null;
  outbox_event_id: string;
  request_id: string;
  requested_at: string;
  requested_by: string;
  status: "WITHDRAWN" | "CANCELLATION_REQUESTED";
  version: number;
};

/** CanonicalIntakeDetail */
export type CanonicalIntakeDetail = {
  correlation_id: string;
  intake_id: string;
  intake_method: "URL" | "MANUAL" | "CSV" | "APPROVED_FEED" | "OPERATOR_SNAPSHOT";
  processing_evidence?: CanonicalIntakeEvidencePage | null;
  processing_history?: CanonicalIntakeHistoryPage | null;
  processing_state: IntakeStage;
  resolution?: CanonicalIntakeResolution | null;
  scope: NativeIntakeScope;
  source_info?: CanonicalIntakeSourceInfo | null;
  submitted_at: string;
  submitter_subject_id: string;
  tenant_id: string;
  version: number;
  workflow?: CanonicalIntakeWorkflow | null;
};

/** CanonicalIntakeEvidencePage */
export type CanonicalIntakeEvidencePage = {
  intake_id: string;
  intake_version: number;
  items: (CanonicalIntakeSnapshotRecord | CanonicalIntakeParserRunRecord)[];
  next_cursor: string | null;
  observed_at: string;
  previous_cursor: string | null;
  through_at: string;
};

/** CanonicalIntakeHistoryPage */
export type CanonicalIntakeHistoryPage = {
  intake_id: string;
  intake_version: number;
  items: CanonicalIntakeTransition[];
  next_cursor: string | null;
  previous_cursor: string | null;
  through_sequence: number;
};

/** CanonicalIntakePage */
export type CanonicalIntakePage = {
  items: CanonicalIntakeSummary[];
  next_cursor: string | null;
};

/** CanonicalIntakeParserFields */
export type CanonicalIntakeParserFields = {
  fields: CanonicalParserField[];
  intake_id: string;
  intake_version: number;
  job_status: "QUEUED" | "RUNNING" | "RETRYING" | "SUCCEEDED" | "FAILED" | "CANCELLED";
  observed_at: string;
  parser_job_id: string;
  parser_job_version: number;
  parser_release_id: string;
  parser_run_id: string;
  parser_run_version: number;
  source_id: string;
  source_snapshot_id: string;
  status: "QUEUED" | "RUNNING" | "SUCCEEDED" | "PARTIAL" | "FAILED" | "CANCELLED";
};

/** CanonicalIntakeParserRunMetadata */
export type CanonicalIntakeParserRunMetadata = {
  completed_at: string | null;
  correlation_id: string;
  created_at: string;
  intake_id: string;
  output_schema_version: string;
  package_name: string;
  parser_release_id: string;
  parser_run_id: string;
  semantic_version: string;
  source_id: string;
  source_snapshot_id: string;
  started_at: string | null;
  status: "QUEUED" | "RUNNING" | "SUCCEEDED" | "PARTIAL" | "FAILED" | "CANCELLED";
  version: number;
};

/** CanonicalIntakeParserRunRecord */
export type CanonicalIntakeParserRunRecord = {
  kind: "PARSER_RUN";
  metadata: CanonicalIntakeParserRunMetadata;
  recorded_at: string;
};

/** CanonicalIntakeReceipt */
export type CanonicalIntakeReceipt = {
  audit_event_id: string;
  correlation_id: string;
  intake_id: string;
  intake_method: "URL" | "MANUAL";
  outbox_event_id: string;
  processing_state: "SUBMITTED";
  submitted_at: string;
  transition_id: string;
  version: number;
};

/** CanonicalIntakeResolution */
export type CanonicalIntakeResolution = {
  current_revision_id: string | null;
  effective_property_id: string;
  fields?: CanonicalPersistedListingField[];
  lifecycle_state: ListingState;
  listing_id: string;
  listing_version: number;
  property_id_at_creation: string;
  property_version: number;
};

/** One snapshot's age under its source's current registry policy.

Evaluated at the page's database ``observed_at``. UNKNOWN covers an absent,
undefined or invalid policy and invalid or future observation times. This
grants or revokes no source action. */
export type CanonicalIntakeSnapshotFreshness = {
  basis: "observed_at";
  basis_at: string | null;
  max_age_seconds: number | null;
  policy_version: string | null;
  reason_code: "WITHIN_MAX_AGE" | "MAX_AGE_EXCEEDED" | "SOURCE_FRESHNESS_POLICY_UNDEFINED" | "SOURCE_FRESHNESS_POLICY_INVALID" | "SOURCE_FRESHNESS_POLICY_UNAVAILABLE" | "SNAPSHOT_OBSERVATION_TIME_INVALID" | "SNAPSHOT_OBSERVATION_TIME_IN_FUTURE";
  rule_version: "native-source-freshness-v1";
  source_policy_version: number | null;
  stale_after: string | null;
  verdict: "FRESH" | "STALE" | "UNKNOWN";
};

/** CanonicalIntakeSnapshotMetadata */
export type CanonicalIntakeSnapshotMetadata = {
  byte_length: number;
  capture_method: "SERVER_RETRIEVAL" | "OPERATOR_UPLOAD" | "APPROVED_FEED" | "MANUAL_ENTRY";
  captured_at: string;
  content_sha256: string;
  intake_id: string;
  legal_hold: boolean;
  media_type: string;
  object_generation: string | null;
  observed_at: string;
  purge_after: string | null;
  residency_mode: "TW_ONLY" | "APPROVED_APAC_DR";
  retention_class: string;
  source_id: string;
  source_snapshot_id: string;
  stored_at: string;
  version: number;
};

/** CanonicalIntakeSnapshotRecord */
export type CanonicalIntakeSnapshotRecord = {
  freshness: CanonicalIntakeSnapshotFreshness;
  kind: "SNAPSHOT";
  metadata: CanonicalIntakeSnapshotMetadata;
  recorded_at: string;
};

/** CanonicalIntakeSourceInfo */
export type CanonicalIntakeSourceInfo = {
  completed_at: string | null;
  last_transition_at: string;
  recorded_policy_state: "APPROVED_RETRIEVAL" | "ASSISTED_ENTRY_ONLY" | "AUTH_REQUIRED" | "SOURCE_BLOCKED" | "POLICY_UNKNOWN" | null;
  source_id: string | null;
  url_fields: CanonicalPersistedListingField[];
};

/** CanonicalIntakeSourcePolicyRecheckReceipt */
export type CanonicalIntakeSourcePolicyRecheckReceipt = {
  audit_event_id: string;
  correlation_id: string;
  intake_id: string;
  outbox_event_id: string;
  request_id: string;
  requested_at: string;
  status: "REQUESTED";
  version: number;
};

/** CanonicalIntakeSummary */
export type CanonicalIntakeSummary = {
  correlation_id: string;
  intake_id: string;
  intake_method: "URL" | "MANUAL" | "CSV" | "APPROVED_FEED" | "OPERATOR_SNAPSHOT";
  processing_state: IntakeStage;
  scope: NativeIntakeScope;
  submitted_at: string;
  submitter_subject_id: string;
  tenant_id: string;
  version: number;
};

/** CanonicalIntakeTransition */
export type CanonicalIntakeTransition = {
  actor_subject_id: string | null;
  causation_id: string | null;
  correlation_id: string;
  expected_version: number | null;
  from_state: IntakeStage | null;
  job_id: string | null;
  match_case_id: string | null;
  occurred_at: string;
  parser_release_id: string | null;
  permission: string;
  reason_code: string | null;
  resulting_version: number;
  sequence_no: number;
  service_principal: string | null;
  source_policy_version: number | null;
  source_snapshot_id: string | null;
  to_state: IntakeStage;
  transition_id: string;
};

/** CanonicalIntakeWorkflow */
export type CanonicalIntakeWorkflow = {
  assignment_id: string;
  assignment_status: AssignmentState;
  assignment_version: number;
  breach_at: string;
  calendar_version: string;
  due_at: string;
  due_soon_at: string;
  owner_role: string | null;
  owner_subject_id: string | null;
  policy_version: string;
  queue_key: string;
  sla_instance_id: string;
  sla_state: SlaState;
  sla_version: number;
  started_at: string;
};

/** CanonicalListingInputField */
export type CanonicalListingInputField = {
  classification: string;
  corrected: string | number | null;
  correction_id: string;
  field_path: string;
  identity_affecting: boolean;
  mask_reason_code?: "FIELD_MASKED" | null;
  masked?: boolean;
  normalized: string | number | null;
  parsed: string | number | null;
  proposed_by: string;
  status: "PROPOSED" | "APPLIED" | "REJECTED" | "SUPERSEDED" | "REVERSED";
  version: number;
};

/** CanonicalListingInputReference */
export type CanonicalListingInputReference = {
  fields: CanonicalListingInputField[];
  manual_entry_valid_until: string;
  normalized_payload_sha256: string;
  original_input_sha256: string;
  parser_job_id: string;
  parser_run_id: string;
  parser_run_version: number;
  proposed_correction_ids: string[];
  source_snapshot_id: string;
};

/** CanonicalMatchCasePropertyOption */
export type CanonicalMatchCasePropertyOption = {
  address_masked: boolean;
  /** Typed Property normalized address (INTERNAL); masked by the existing field policy. */
  normalized_address: string | null;
  property_id: string;
  region_id: string | null;
  version: number;
};

/** CanonicalMatchCasePropertyPage */
export type CanonicalMatchCasePropertyPage = {
  intake_id: string;
  intake_version: number;
  items: CanonicalMatchCasePropertyOption[];
  next_cursor: string | null;
};

/** CanonicalParserField */
export type CanonicalParserField = {
  classification: string | null;
  confidence: number | null;
  corrected: string | number | null;
  correction_id: string;
  correction_reason: string | null;
  created_at: string;
  field_path: "address" | "rent" | "areaPing" | "providerListingId" | "floor" | "listingType" | "listingStatus";
  identity_affecting: boolean;
  mask_reason_code?: "FIELD_MASKED" | null;
  masked: boolean;
  normalized: string | number | null;
  parsed: string | number | null;
  proposed_by: string;
  reviewed_at: string | null;
  reviewed_by: string | null;
  status: "PROPOSED" | "APPLIED" | "REJECTED" | "SUPERSEDED" | "REVERSED";
  version: number;
};

/** CanonicalPersistedListingField */
export type CanonicalPersistedListingField = {
  classification?: string | null;
  effective?: string | number | boolean | null;
  field_path: string;
  mask_reason_code?: "FIELD_MASKED" | null;
  masked?: boolean;
};

/** ChangeFieldAssignment */
export type ChangeFieldAssignment = {
  assignedTo?: string | null;
  expectedRevision: number;
  expiresAt?: string | null;
  reason: string;
};

/** ClosePayload */
export type ClosePayload = {
  actor: string;
  command_context?: LifecycleCommandContext | null;
  disposition: string;
  expectedActorSubjectId?: string | null;
  expectedTenantId?: string | null;
  expected_version?: unknown;
  follow_up?: boolean;
  follow_up_kind?: string | null;
  reason?: string;
};

/** CommentCreateRequest */
export type CommentCreateRequest = {
  content: string;
  targetId: string;
  targetType: "task" | "decision" | "approval";
};

/** CommentEditRequest */
export type CommentEditRequest = {
  content: string;
};

/** ComparePayload */
export type ComparePayload = {
  cell_ids?: string[];
  include_raw_context?: boolean;
  period_grain?: string;
  period_key?: string | null;
  site_ids?: string[];
};

/** ConfigureFlagScopePayload */
export type ConfigureFlagScopePayload = {
  bindings: ScopeBindingPayload[];
  configuration_version: number;
  reason: string;
  riskAcknowledged: boolean;
};

/** ConflictError */
export type ConflictError = {
  code: "AUTHENTICATION_REQUIRED" | "ROLE_DENIED" | "TENANT_SCOPE_DENIED" | "SCOPE_DENIED" | "OWNERSHIP_REQUIRED" | "ASSIGNMENT_SCOPE_DENIED" | "SOURCE_SCOPE_DENIED" | "FIELD_MASKED" | "DATA_CLASSIFICATION_DENIED" | "PURPOSE_REQUIRED" | "PRECONDITION_REQUIRED" | "VERSION_CONFLICT" | "WORKFLOW_STATE_DENIED" | "OWNER_CONFLICT" | "SECOND_ACTOR_REQUIRED" | "SELF_REVIEW_DENIED" | "RISK_ACKNOWLEDGEMENT_REQUIRED" | "SOURCE_POLICY_DENIED" | "SOURCE_POLICY_UNKNOWN" | "SOURCE_AUTH_REQUIRED" | "LEGAL_HOLD_CONFLICT" | "RETENTION_NOT_REACHED" | "RESIDENCY_DENIED" | "EXPORT_APPROVAL_REQUIRED" | "PURGE_APPROVAL_REQUIRED" | "QUARANTINE_RELEASE_DENIED" | "PROMOTION_APPROVAL_REQUIRED" | "RESTRICTED_EXPORT_DENIED" | "BREAK_GLASS_DENIED" | "DEPENDENCY_CONFLICT" | "DUPLICATE_CANDIDATE" | "IDEMPOTENCY_KEY_REUSED" | "RETRY_BUDGET_EXHAUSTED" | "CHECKPOINT_UNAVAILABLE" | "JOB_FENCE_REJECTED" | "SLA_PAUSE_DENIED" | "DECISION_INCOMPLETE" | "BACKPRESSURE_ACTIVE" | "RATE_LIMITED" | "RESOURCE_NOT_FOUND" | "VALIDATION_FAILED" | "FIELD_REQUIRED" | "CURSOR_INVALID" | "CURSOR_EXPIRED" | "INTERNAL_ERROR";
  correlation_id: string;
  current_owner_subject_id?: string | null;
  current_state?: string | null;
  current_version?: number | null;
  field_errors?: FieldError[];
  message: string;
  next_action: "RETRY" | "REFRESH" | "CORRECT_INPUT" | "REQUEST_ACCESS" | "CONTACT_SUPPORT" | "WAIT" | null;
  occurred_at: string;
  reason_code?: string | null;
  retry_after_seconds?: number | null;
  retry_with_etag?: string | null;
  retryable: boolean;
};

/** The hard-constraint classes a network plan must honour (ODP-FR-NET-002).

The solver does not model all of them. That is not by itself a defect --
a plan built without a construction-capacity figure cannot honour one --
but reporting such a plan as simply "feasible" is, because "feasible under
the constraints we modelled" and "feasible under all eight" are different
claims that read identically.

``NetPlanConstraints.modelled_classes`` and the matching field on the solve
result keep those two apart, so a reader can tell which question the answer
is an answer to. */
export type ConstraintClass = "CAPITAL" | "LEASE" | "CONSTRUCTION" | "EQUIPMENT" | "LABOUR" | "COVERAGE" | "DILUTION" | "SEQUENCING";

/** CorrectionReceipt */
export type CorrectionReceipt = {
  audit_event_id: string;
  correction_id: string;
  correlation_id: string;
  intake_id: string;
  listing_revision_id?: string | null;
  status: CorrectionStatus;
  version: number;
};

/** CorrectionRequest */
export type CorrectionRequest = {
  corrected_value: unknown;
  expected_effective_value_sha256?: string | null;
  field_path: string;
  reason: string;
  risk_acknowledged?: boolean;
};

/** CorrectionStatus */
export type CorrectionStatus = "PROPOSED" | "APPLIED" | "PENDING_REVIEW";

/** CreateAcquisitionPlanPayload */
export type CreateAcquisitionPlanPayload = {
  coverage_surface_id: string;
  effective_as_of?: string | null;
  experiments?: SourceValueExperimentPayload[];
  gaps?: AcquisitionGapPayload[];
  knowledge_as_of?: string | null;
  metadata?: Record<string, unknown>;
  plan_id: string;
  plan_version?: number;
  policy?: Record<string, unknown>;
  site_context_id: string;
  status?: string;
};

/** POST /operator/growth/actions — create draft body.

Supports all three creation entry points:
  • from PriceOps recommendation row  (sourceRecommendationId set)
  • from recommendations entry         (sourceRecommendationId set, payload-driven)
  • direct new-action entry            (no sourceRecommendationId) */
export type CreateActionPayload = {
  actorName?: string | null;
  actorRoleId?: string | null;
  adliftJobId?: string | null;
  adliftReportId?: string | null;
  adliftReportVersion?: number | null;
  budget?: number;
  campaignId?: string | null;
  channel?: string;
  interventionId?: string | null;
  kind?: string;
  name: string;
  objective: string;
  observationWindow?: string | null;
  observationWindowDays?: number;
  rationale?: string;
  rollbackPlan?: string;
  segmentId: string;
  sourceRecommendationId?: string | null;
  store?: string;
  targetLift: number;
};

/** CreateFieldAssignment */
export type CreateFieldAssignment = {
  assignedTo: string;
  expiresAt: string;
  reason: string;
  targetId: string;
  targetKind: "CANDIDATE_SITE" | "HEAT_ZONE";
};

/** CreateMatchCaseRequest */
export type CreateMatchCaseRequest = {
  /** Explicitly append audited manual associations to this pending review case; original matching evidence is retained. */
  append_to_case?: ManualMatchCaseContextReference | null;
  candidates: MatchEvidenceCandidate[];
  confidence: number | string;
  contradictory_signals: Record<string, unknown>[];
  outcome?: "NEW" | "REVISION" | "POSSIBLE_MATCH";
  reason: string;
  risk_acknowledged: true;
  supporting_signals: Record<string, unknown>[];
};

/** DataRoomExportPayload */
export type DataRoomExportPayload = {
  actor: string;
  reason?: string;
};

/** DatasetSnapshotPayload */
export type DatasetSnapshotPayload = {
  dataset_snapshot_id?: string | null;
  feature_set_id?: string | null;
  label_set_id?: string | null;
  require_training_eligible?: boolean;
  rows: Record<string, unknown>[];
};

/** DealOutcomeExportPayload */
export type DealOutcomeExportPayload = {
  actor: string;
  reason?: string;
  role?: string | null;
};

/** DealOutcomePayload */
export type DealOutcomePayload = {
  deal_terms?: Record<string, unknown>;
  duration_days?: number;
  no_deal_reason_code?: string | null;
  settlement_date?: string | null;
  settlement_price?: number | null;
  sold: boolean;
  source_authority?: string;
  store_id: string;
  valuation_id: string;
};

/** DecisionReceipt */
export type DecisionReceipt = {
  audit_event_id: string;
  correlation_id: string;
  decision_id: string;
  job_id?: string | null;
  resource_versions: Record<string, number>;
  status: DecisionStatus;
};

/** DecisionStatus */
export type DecisionStatus = "PENDING_REVIEW" | "APPROVED" | "REJECTED" | "EXECUTING" | "EXECUTED" | "FAILED" | "REVERSAL_PENDING" | "REVERSED";

/** DecisionType */
export type DecisionType = "CREATE" | "REVISE" | "DUPLICATE" | "QUARANTINE" | "REJECT" | "REOPEN" | "MERGE" | "SPLIT" | "UNMERGE";

/** DqTriagePayload */
export type DqTriagePayload = {
  action: string;
  actor?: string | null;
  rationale: string;
};

/** DuplicateProposal */
export type DuplicateProposal = {
  decision_type: "DUPLICATE";
  plan: ListingPlan;
  reason: string;
  risk_acknowledged: true;
};

/** EligibilityPayload */
export type EligibilityPayload = {
  actor: string;
  command_context?: LifecycleCommandContext | null;
  eligible: boolean;
  expectedActorSubjectId?: string | null;
  expectedTenantId?: string | null;
  expected_version?: unknown;
  reasons?: string[];
};

/** EnableFlagPayload */
export type EnableFlagPayload = {
  approvals?: string[];
  configuration_version?: number | null;
  reason: string;
  riskAcknowledged: boolean;
};

/** The single error contract for every endpoint. */
export type ErrorEnvelope = {
  /** Stable machine-readable code; clients branch on this. */
  code: string;
  /** Correlation ID; matches the X-Correlation-Id response header and audit log. */
  correlation_id?: string | null;
  /** Per-field or per-cause breakdown; empty when the error is not field-scoped. */
  details?: Record<string, unknown>[];
  /** Human-readable summary; safe to display to an operator. */
  message: string;
  /** What the caller should do next. */
  next_action: string;
  /** RFC3339 UTC timestamp of when the error was produced. */
  occurred_at: string;
};

/** Full error body: the structured envelope plus the legacy ``detail``.

Declared as a model so it lands in the OpenAPI artifact and therefore in the
generated TypeScript client, rather than being an undocumented dict. */
export type ErrorResponse = {
  /** Legacy detail, passed through exactly as the route produced it: a string, Pydantic's [{loc,msg,type}] array, or a route-specific object. Retained unchanged for existing consumers. New clients should read `error` instead. */
  detail: unknown;
  error: ErrorEnvelope;
};

/** EvaluatePayload */
export type EvaluatePayload = {
  actor: string;
  command_context?: LifecycleCommandContext | null;
  expectedActorSubjectId?: string | null;
  expectedTenantId?: string | null;
  expected_version?: unknown;
  now?: string | null;
  replicated?: boolean;
};

/** EvidenceExportPayload */
export type EvidenceExportPayload = {
  authorization_id?: string | null;
  authorized_by?: string | null;
  build_version?: string;
  correlation_ids: string[];
  data_classification?: string;
  decision_cards: Record<string, unknown>[];
  environment?: string;
  expires_at?: string | null;
  export_scope: string;
  from_time: string;
  identity_boundary?: string | null;
  masking_profile?: string;
  program_id: string;
  purpose: string;
  purpose_scope?: string | null;
  requested_by: string;
  sensitive?: boolean;
  to_time: string;
};

/** EvidenceGovernancePayload */
export type EvidenceGovernancePayload = {
  correlation_id?: string | null;
  reason: string;
  role: string;
};

/** Causal evidence ladder.

ADR-0004 D3: absence is not a tier. A value of ``None`` means the evidence was
never assessed, and it must stay distinguishable from ``L0``, which is a
measurement -- anecdotal, but taken. No member of this enum may be used as a
default for an unassessed claim.

Assessability is orthogonal and travels alongside as a separate boolean; see
modules/adlift/domain/incrementality.py, where ``assessable`` is a field of its
own rather than a level.

Authority: ADR-0004 / ODP-ML-05 §5. */
export type EvidenceLevel = "L0" | "L1" | "L2" | "L3" | "L4" | "L5";

/** POST /operator/governance/evidence-package — export an Evidence Package. */
export type EvidencePackagePayload = {
  actorName?: string | null;
  contents?: string[];
  dateFrom: string;
  dateTo: string;
  decisionId?: string | null;
  expectedDecisionVersion?: number | null;
  expectedDocumentSha256?: string | null;
  format?: string;
  modules?: string[];
  programLabel?: string | null;
  reason?: string | null;
  retentionPolicy?: string | null;
  role?: string;
};

/** Write body for POST /operator/evidence/{evidence_id}/purpose.

privacyAcknowledged must be True for camera evidence kinds.
retentionHours must not exceed the policy ceiling (72 h default). */
export type EvidencePurposeRequest = {
  actorName?: string | null;
  actorRoleId: string;
  auditNote?: string | null;
  cameraLocation?: string | null;
  privacyAcknowledged?: boolean | null;
  purpose: string;
  retentionHours?: number | null;
  timeWindow?: string | null;
};

/** Response envelope for evidence purpose unlock. */
export type EvidencePurposeResponse = {
  auditEventId: string;
  correlationId?: string | null;
  evidenceId: string;
  purpose: string;
};

/** EvidenceRetentionPurgePayload */
export type EvidenceRetentionPurgePayload = {
  as_of: string;
  correlation_id?: string | null;
  reason: string;
  role: string;
};

/** ExactIdentityAuthority */
export type ExactIdentityAuthority = {
  identity_policy_sha256: string;
  policy_version_id: string;
  proposal_audit_event_id: string;
};

/** ExactIdentityPlan */
export type ExactIdentityPlan = {
  candidate_reassignment_plan: CandidateDispositionRequest[];
  exact_authority: ExactIdentityAuthority;
  expected_edge_versions: Record<string, number>;
  expected_intake_version: number;
  expected_listing_versions: Record<string, number>;
  expected_property_versions: Record<string, number>;
  input_binding: ListingInputBinding;
};

/** ExecutePayload */
export type ExecutePayload = {
  command_context?: LifecycleCommandContext | null;
  executed_at?: string | null;
  executor: string;
  expectedActorSubjectId?: string | null;
  expectedTenantId?: string | null;
  expected_version?: unknown;
};

/** ExportPayload */
export type ExportPayload = {
  authorizationId: string;
  authorizedBy: string;
  dataClassification?: string;
  destinationResidency?: string;
  maskingProfile?: string;
  purpose: string;
  sensitive?: boolean;
  subjectId: string;
  subjectType: string;
  tenantId: string;
};

/** FieldClassification */
export type FieldClassification = "PUBLIC" | "INTERNAL" | "CONFIDENTIAL" | "RESTRICTED";

/** FieldError */
export type FieldError = {
  code: string;
  field: string;
  message: string;
};

/** FieldValue */
export type FieldValue = {
  classification: FieldClassification;
  confidence?: number | null;
  corrected?: unknown | null;
  effective?: unknown | null;
  field_path: string;
  mask_reason_code?: string | null;
  masked: boolean;
  normalized?: unknown | null;
  parsed?: unknown | null;
};

/** FinanceApprovalPayload */
export type FinanceApprovalPayload = {
  actor: string;
  reason?: string;
  reserve_price?: number | null;
};

/** FlagCommandProof */
export type FlagCommandProof = {
  reason: string;
  riskAcknowledged: boolean;
};

/** FlagScope */
export type FlagScope = "global" | "per-tenant" | "per-tenant-per-source" | "global-per-tenant";

/** ForecastOpsAlertAcknowledgePayload */
export type ForecastOpsAlertAcknowledgePayload = {
  actor: string;
  note?: string | null;
};

/** ForecastOpsAlertBackfillPayload */
export type ForecastOpsAlertBackfillPayload = {
  actor?: string | null;
  as_of?: string | null;
  evaluation_horizon_days?: number;
  min_observations?: number | null;
  store_id?: string | null;
};

/** ForecastOpsFeedbackApprovePayload */
export type ForecastOpsFeedbackApprovePayload = {
  actor?: string | null;
  note?: string | null;
};

/** ForecastOpsFeedbackCreatePayload */
export type ForecastOpsFeedbackCreatePayload = {
  actor?: string | null;
  alert_id?: string | null;
  corrected_revenue?: number | null;
  disposition?: string | null;
  feedback_type: string;
  metadata?: Record<string, unknown>;
  reason: string;
  store_id: string;
  target_date?: string | null;
  target_date_end?: string | null;
  target_date_start?: string | null;
};

/** ForecastOpsFeedbackRejectPayload */
export type ForecastOpsFeedbackRejectPayload = {
  actor?: string | null;
  reason?: string | null;
};

/** ForecastOpsForecastJobPayload */
export type ForecastOpsForecastJobPayload = {
  idempotency_key?: string | null;
  inputs?: Record<string, unknown>[];
  prediction_origin_time?: string | null;
};

/** ForecastOpsHandoffExecutePayload */
export type ForecastOpsHandoffExecutePayload = {
  actor: string;
  intervention_id?: string | null;
};

/** ForecastOpsTimeseriesPayload */
export type ForecastOpsTimeseriesPayload = {
  observations?: Record<string, unknown>[];
};

/** Franchisee acknowledgement of a notification. */
export type FranchiseeAcknowledgeRequest = {
  notificationId: string;
  storeId?: string | null;
};

/** Bounded photo attachment uploaded with a franchisee field report. */
export type FranchiseeReportAttachmentInput = {
  contentBase64: string;
  fileType: string;
  filename: string;
};

/** Franchisee field report. */
export type FranchiseeReportRequest = {
  attachments?: FranchiseeReportAttachmentInput[] | null;
  category: string;
  message: string;
  storeId?: string | null;
};

/** GeocodeAdoptPayload */
export type GeocodeAdoptPayload = {
  action: "candidate_selected" | "low_confidence_override" | "search_rejected";
  addressRaw: string;
  candidateId?: string | null;
  expectedVersion?: number | null;
  flags?: string[];
  heatZoneId?: string | null;
  requirement?: "auto_selectable" | "explicit_review_required";
  reviewAcknowledged?: boolean;
  reviewReason?: string | null;
  riskSummary?: string;
  selected?: GeocodeSelectedPayload | null;
};

/** GeocodeSearchPayload */
export type GeocodeSearchPayload = {
  address: string;
  addressChangeKind?: "create" | "modify" | "unchanged";
  heatZoneId?: string | null;
  previousAddress?: string | null;
};

/** GeocodeSelectedPayload */
export type GeocodeSelectedPayload = {
  confidence?: number | null;
  formattedAddress?: string;
  h3Index?: string | null;
  latitude: number;
  longitude: number;
  observedAt?: string | null;
  precision: string;
  provider: string;
  providerRequestId: string;
};

/** HTTPValidationError */
export type HTTPValidationError = {
  detail?: ValidationError[];
};

/** One cell-period of HZ-004 absorption, to be measured and recorded.

The body carries *inputs*, not results. `absorbed_demand`,
`absorption_ratio`, `absorbing_store_count` and `under_realized` are
computed here from the published `oday.store-daily-performance.v1` and
`oday.operational-start-observation.v1` rows, and the basis snapshot ids
are lifted from each row's `raw_contract_fingerprint`. A caller cannot
state what a zone absorbed, because merge/split is judged against this
history and a caller who could write the evidence could decide the
merge. */
export type HeatZoneAbsorptionOutcomePayload = {
  barrier_description?: string;
  barrier_side?: string | null;
  cell_id: string;
  operational_starts?: Record<string, unknown>[] | null;
  original_demand: number;
  performances?: Record<string, unknown>[] | null;
  period_end: string;
  period_start: string;
  store_ids: string[];
};

/** HeatZoneAvailabilityReadResponse */
export type HeatZoneAvailabilityReadResponse = {
  code?: string | null;
  count?: number | null;
  message?: string | null;
  source: "canonical-heatzone";
  state: "available" | "unavailable";
};

/** Request to evaluate merge/split for the caller's tenant.

There is nothing to send but the policy to evaluate under. Readiness
metrics and cell outcomes are read from trusted server-side HZ-004
evidence; a request that supplies them is refused rather than obeyed,
because a caller able to name its own maturity could talk the engine
past a gate the production snapshot fails. */
export type HeatZoneMergeSplitEvaluatePayload = {
  policy_version_id?: string | null;
};

/** Human override of a composition.

The deciding operator is taken from the authenticated principal, so the
body carries only the reason and the shape of the override. `extra` is
forbidden so a client that still sends `decided_by` is told its identity
claim was rejected instead of having it silently dropped. */
export type HeatZoneOverridePayload = {
  decision_policy_version_id?: string | null;
  member_cell_ids?: string[] | null;
  new_kind?: string | null;
  override_reason: string;
  parent_zone_id?: string | null;
};

/** HeatZoneProposalApprovePayload */
export type HeatZoneProposalApprovePayload = {
  notes?: string | null;
};

/** HeatZoneProposalRejectPayload */
export type HeatZoneProposalRejectPayload = {
  reason: string;
};

/** HeatZoneRollbackPayload */
export type HeatZoneRollbackPayload = {
  revert_reason?: string | null;
};

/** HeatZoneScoreJobPayload */
export type HeatZoneScoreJobPayload = {
  features?: Record<string, unknown>[];
  idempotency_key?: string | null;
  prediction_origin_time?: string | null;
};

/** IdentityJobCancelRequest */
export type IdentityJobCancelRequest = {
  reason: string;
};

/** IdentityPartition */
export type IdentityPartition = {
  source_identity_edge_ids: string[];
  target_property_id: string | null;
};

/** IdentityPlanningAnchor */
export type IdentityPlanningAnchor = {
  effective_property_id: string;
  listing_id: string | null;
  listing_version: number | null;
  match_candidate_id: string;
};

/** IdentityPlanningCandidate */
export type IdentityPlanningCandidate = {
  candidate_site_id: string;
  property_id: string;
  status: string;
  target_format_code: string;
  version: number;
};

/** IdentityPlanningEdge */
export type IdentityPlanningEdge = {
  edge_id: string;
  edge_version: number;
  listing_id: string | null;
  property_id: string;
};

/** IdentityPlanningListing */
export type IdentityPlanningListing = {
  lifecycle_state: string;
  listing_id: string;
  property_id: string | null;
  version: number;
};

/** IdentityPlanningProperty */
export type IdentityPlanningProperty = {
  property_id: string;
  status: string;
  version: number;
};

/** IdentityReviewRequest */
export type IdentityReviewRequest = {
  decision: "APPROVE" | "REJECT";
  expected_case_version: number;
  reason: string;
  risk_acknowledged: boolean;
};

/** IngestionRunPayload */
export type IngestionRunPayload = {
  idempotency_key?: string | null;
  provider_id?: string;
  schedule_id?: string;
  window_end?: string | null;
  window_start?: string | null;
};

/** InitialAssignmentTargetPage */
export type InitialAssignmentTargetPage = {
  assignment_id: string;
  assignment_version: number;
  due_at: string;
  intake_id: string;
  intake_version: number;
  items: AssignmentTransferTarget[];
};

/** IntakeCorrectPayload */
export type IntakeCorrectPayload = {
  actorName?: string | null;
  actorRoleId?: string;
  fields: Record<string, unknown>;
  reason?: string | null;
  riskAcknowledged?: boolean;
  riskSummary?: string | null;
};

/** IntakeDecidePayload */
export type IntakeDecidePayload = {
  action: string;
  actorName?: string | null;
  actorRoleId?: string;
  reason?: string | null;
  riskAcknowledged?: boolean;
  riskSummary?: string | null;
};

/** IntakeDetail */
export type IntakeDetail = {
  assigned_to?: string | null;
  assignment_id?: string | null;
  assignment_status?: string | null;
  audit: AuditReference[];
  canonical_url: string | null;
  due_at?: string | null;
  fields: FieldValue[];
  intake_id: string;
  intake_method: IntakeMethod;
  masked_fields?: string[];
  match_case_id?: string | null;
  match_outcome?: MatchOutcome | null;
  original_url: string | null;
  parser_run_id?: string | null;
  policy_state: SourcePolicyState | null;
  processing_history: TransitionReceipt[];
  scope: ScopeContext;
  sla_instance_id?: string | null;
  sla_receipt?: string | null;
  sla_state?: string | null;
  source_id?: string | null;
  source_snapshot_id?: string | null;
  state: IntakeState;
  submitted_at: string;
  submitted_by?: string;
  updated_at: string;
  version: number;
};

/** IntakeMethod */
export type IntakeMethod = "URL" | "MANUAL" | "CSV" | "APPROVED_FEED" | "OPERATOR_SNAPSHOT";

/** IntakePage */
export type IntakePage = {
  items: IntakeSummary[];
  next_cursor?: string | null;
  page_size: number;
  query_fingerprint: string;
  snapshot_time: string;
  total_count: number;
  total_count_accuracy?: TotalCountAccuracy;
};

/** Promotion carries no extra fields beyond the risk disclosure. */
export type IntakePromotePayload = {
  actorName?: string | null;
  actorRoleId?: string;
  reason?: string | null;
  riskAcknowledged?: boolean;
  riskSummary?: string | null;
};

/** IntakeSort */
export type IntakeSort = "submitted_at_desc" | "updated_at_desc" | "due_at_asc" | "status_asc";

/** IntakeStage */
export type IntakeStage = "SUBMITTED" | "CHECKING_IDENTITY" | "READY" | "CHECKING_SOURCE_POLICY" | "RETRIEVING" | "AWAITING_ASSISTED_ENTRY" | "AWAITING_SOURCE_AUTHORIZATION" | "PARSING" | "MATCHING" | "NEEDS_REVIEW" | "QUARANTINED" | "FAILED" | "CANCELLED";

/** IntakeState */
export type IntakeState = "SUBMITTED" | "CHECKING_IDENTITY" | "CHECKING_SOURCE_POLICY" | "AWAITING_ASSISTED_ENTRY" | "RETRIEVING" | "PARSING" | "MATCHING" | "NEEDS_REVIEW" | "READY" | "QUARANTINED" | "FAILED" | "CANCELLED";

/** IntakeSubmissionReceipt */
export type IntakeSubmissionReceipt = {
  correlation_id: string;
  duplicate_hint?: string | null;
  intake_id: string;
  job_id: string;
  state: IntakeState;
  submitted_at: string;
  version: number;
};

/** IntakeSubmitPayload */
export type IntakeSubmitPayload = {
  actorName?: string | null;
  actorRoleId?: string;
  heatZoneId?: string | null;
  url: string;
};

/** IntakeSummary */
export type IntakeSummary = {
  assigned_to?: string | null;
  due_at?: string | null;
  intake_id: string;
  intake_method: IntakeMethod;
  masked_fields?: string[];
  match_outcome?: MatchOutcome | null;
  scope: ScopeContext;
  source_id?: string | null;
  state: IntakeState;
  submitted_at: string;
  submitted_by?: string;
  updated_at: string;
  version: number;
};

/** InvitationAcceptedReceipt */
export type InvitationAcceptedReceipt = {
  account_id: string;
  audit_event_id: string;
  invitation_id: string;
  status: "accepted";
  tenant_id: string;
};

/** InvitationCapabilityError */
export type InvitationCapabilityError = {
  error: Record<string, string>;
};

/** InvitationIssuedPayload */
export type InvitationIssuedPayload = {
  audit_event_id: string;
  expires_at: string;
  invitation_id: string;
  status: "invited";
  tenant_id: string;
  /** One-time private in-memory custody; never log or persist. */
  token: string;
};

/** InvitationRevokedReceipt */
export type InvitationRevokedReceipt = {
  audit_event_id: string;
  invitation_id: string;
  status: "revoked";
};

/** Write body for POST /operator/issues/{issue_id}/{action_type}. */
export type IssueTransitionRequest = {
  actorName?: string | null;
  actorRoleId: string;
  issueId?: string | null;
  note?: string | null;
  status?: string | null;
};

/** Response envelope for issue transition writes. */
export type IssueTransitionResponse = {
  auditEventId: string;
  correlationId?: string | null;
  issueId: string;
  newStatus: string;
};

/** JobCreatePayload */
export type JobCreatePayload = {
  idempotency_key?: string | null;
  job_type: string;
  payload?: Record<string, unknown>;
};

/** JobDeliveryState */
export type JobDeliveryState = "RETRYING" | "DEAD_LETTER";

/** JobReceipt */
export type JobReceipt = {
  attempt: number;
  checkpoint: string;
  correlation_id: string;
  delivery_state?: JobDeliveryState | null;
  job_id: string;
  status: JobStatus;
  version: number;
};

/** JobRetryPayload */
export type JobRetryPayload = {
  retry_scope?: string;
};

/** JobStatus */
export type JobStatus = "QUEUED" | "RUNNING" | "SUCCEEDED" | "FAILED" | "CANCELLED" | "PARTIAL";

/** LedgerObserverCoverage */
export type LedgerObserverCoverage = {
  candidate_scope: "tenant_wide" | "restricted";
  complete: boolean;
  covers_all_candidates: boolean;
  covers_all_classifications: boolean;
  effective_classification: "PUBLIC" | "INTERNAL" | "CONFIDENTIAL" | "RESTRICTED" | "HIGHLY_RESTRICTED";
  required_classification: "HIGHLY_RESTRICTED";
  restricted_candidate_axes: ("assigned_area_ids" | "brand_ids" | "heat_zone_ids" | "region_ids" | "store_ids")[];
};

/** LifecycleCommandContext */
export type LifecycleCommandContext = {
  actor_subject_id: string;
  cohort_sha256?: string | null;
  command: string;
  intervention_id: string;
  policy_version: string;
  schema_version: number;
  snapshot_sha256: string;
  store_id: string;
  tenant_id: string;
  version: number;
};

/** ListingConfirmation */
export type ListingConfirmation = {
  decision_type: "CREATE" | "REVISE";
  plan: ListingPlan;
  reason: string;
  risk_acknowledged: true;
};

/** ListingFieldChangeResponse */
export type ListingFieldChangeResponse = {
  after?: string | number | null;
  before?: string | number | null;
  correctionRef?: string | null;
  field: string;
  masked?: boolean;
};

/** Photo status and published changes of one listing, oldest first. */
export type ListingHistoryResponse = {
  listingId: string;
  photos: ListingPhotoRecordResponse;
  tenantId: string;
  versions: ListingVersionResponse[];
};

/** The existing record behind one history entry. */
export type ListingHistoryVersionRef = {
  auditEventId?: string | null;
  correctionId?: string | null;
  kind: "SOURCE_SNAPSHOT" | "PUBLISHED_REVISION" | "MANUAL_CORRECTION" | "LISTING_STATUS";
  listingRevisionId?: string | null;
  parserRunId?: string | null;
  revisionNo?: number | null;
  sourceSnapshotId?: string | null;
};

/** ListingImportPayload */
export type ListingImportPayload = {
  records?: Record<string, unknown>[];
  source_id?: string | null;
};

/** ListingInputBinding */
export type ListingInputBinding = {
  expected_correction_versions: Record<string, number>;
  normalized_payload_sha256: string;
  original_input_sha256: string;
  parser_job_id: string;
  parser_run_id: string;
  parser_run_version: number;
  source_snapshot_id: string;
};

/** ListingPhotoRecordResponse */
export type ListingPhotoRecordResponse = {
  current: ListingPhotoStateResponse;
  history: ListingPhotoStateResponse[];
};

/** ListingPhotoReference */
export type ListingPhotoReference = {
  contentSha256: string;
  disposition: "USABLE" | "REJECTED" | "INVALIDATED";
  /** Null when the caller's clearance does not cover photo sources. */
  objectUri: string | null;
  reason?: string | null;
};

/** ListingPhotoStateResponse */
export type ListingPhotoStateResponse = {
  label: string;
  listingId: string;
  photos: ListingPhotoReference[];
  reason?: string | null;
  recordedAt?: string | null;
  status: "HAS_PHOTO" | "NO_PHOTO" | "REJECTED" | "INVALIDATED";
  tenantId: string;
  version?: ListingHistoryVersionRef | null;
};

/** ListingPlan */
export type ListingPlan = {
  candidate_reassignment_plan: CandidateDispositionRequest[];
  expected_edge_versions: Record<string, number>;
  expected_intake_version: number;
  expected_listing_versions: Record<string, number>;
  expected_property_versions: Record<string, number>;
  input_binding: ListingInputBinding;
};

/** ListingQueryResponse */
export type ListingQueryResponse = {
  groundFloorOnly: boolean;
  heatZoneId: string;
  kind: "listing-search.v1";
  maxAreaPing: number | null;
  maxRentPerMonth: number | null;
  minAreaPing: number | null;
};

/** ListingSearchCommandResponse */
export type ListingSearchCommandResponse = {
  auditEventIds: string[];
  receiptId: string;
  replayed: boolean;
  search: PersonalListingSearchResponse;
};

/** ListingSearchDeleteInput */
export type ListingSearchDeleteInput = {
  expectedVersion: number;
};

/** ListingSearchInput */
export type ListingSearchInput = {
  expectedVersion?: number | null;
  name: string;
  query: Record<string, unknown>;
};

/** ListingSearchListResponse */
export type ListingSearchListResponse = {
  heatZoneId: string;
  items: PersonalListingSearchResponse[];
};

/** ListingSearchMatchResponse */
export type ListingSearchMatchResponse = {
  intakeId: string;
  intakeVersion: number;
  recordedAt: string;
};

/** ListingSearchResultsResponse */
export type ListingSearchResultsResponse = {
  items: ListingSearchMatchResponse[];
  search: PersonalListingSearchResponse;
  total: number;
};

/** ListingState */
export type ListingState = "ACTIVE" | "REMOVED" | "EXPIRED" | "STALE" | "QUARANTINED" | "ARCHIVED";

/** ListingVersionResponse */
export type ListingVersionResponse = {
  changeKind: string;
  changes: ListingFieldChangeResponse[];
  recordedAt: string;
  unavailableReason?: string | null;
  version: ListingHistoryVersionRef;
};

/** ManualIntakeRow */
export type ManualIntakeRow = {
  address_raw: string;
  area_ping?: number | null;
  currency?: string;
  floor?: string | null;
  original_url?: string | null;
  rent_amount?: number | null;
  source_id?: string;
  source_listing_id?: string | null;
};

/** ManualMatchCaseContextReference */
export type ManualMatchCaseContextReference = {
  match_case_id: string;
  version: number;
};

/** MatchCandidateSummary */
export type MatchCandidateSummary = {
  confidence: string;
  listing_id: string | null;
  manual_context_version?: number | null;
  match_candidate_id: string;
  observed_listing_version: number | null;
  observed_property_version: number | null;
  property_id: string | null;
  rank: number;
};

/** MatchCaseReceipt */
export type MatchCaseReceipt = {
  audit_event_id: string;
  candidate_ids: string[];
  correlation_id: string;
  intake_id: string;
  intake_version: number;
  match_case_id: string;
  status: "PROPOSED" | "PENDING_REVIEW";
  version: number;
};

/** MatchCaseSummary */
export type MatchCaseSummary = {
  candidates: MatchCandidateSummary[];
  identity_decision_ids?: string[];
  intake_id: string;
  intake_version: number;
  match_case_id: string;
  outcome: string;
  status: string;
  version: number;
};

/** MatchDecisionRequest */
export type MatchDecisionRequest = {
  decision_type: DecisionType;
  reason: string;
  requested_second_reviewer_id?: string | null;
  risk_acknowledged?: boolean;
  target_listing_id?: string | null;
  target_property_id?: string | null;
};

/** MatchEvidenceCandidate */
export type MatchEvidenceCandidate = {
  confidence: number | string;
  evidence: Record<string, unknown>;
  listing_id?: string | null;
  listing_version?: number | null;
  property_id: string;
  property_version: number;
};

/** MatchOutcome */
export type MatchOutcome = "NEW" | "EXACT_DUPLICATE" | "REVISION" | "POSSIBLE_MATCH" | "QUARANTINED";

/** MergePlan */
export type MergePlan = {
  candidate_reassignment_plan: CandidateDispositionRequest[];
  expected_edge_versions: Record<string, number>;
  expected_listing_versions: Record<string, number>;
  expected_property_versions: Record<string, number>;
  source_property_ids: string[];
  target_property_id: string;
};

/** MergeProposal */
export type MergeProposal = {
  decision_type: "MERGE";
  plan: MergePlan;
  reason: string;
  risk_acknowledged: true;
};

/** MergeRequest */
export type MergeRequest = {
  candidate_reassignment_plan?: CandidateReassignment[];
  expected_property_versions?: Record<string, number>;
  reason: string;
  risk_acknowledged: true;
  source_property_ids: string[];
  target_property_id: string;
};

/** ModelCardApprovalPayload */
export type ModelCardApprovalPayload = {
  decision?: string;
};

/** ModelCardPayload */
export type ModelCardPayload = {
  algorithm: string;
  baseline: string;
  calibration_summary?: Record<string, unknown>;
  explainability_method?: string;
  feature_set_id: string;
  intended_use: string;
  known_biases?: string[];
  label_set_id: string;
  limitations?: string[];
  metrics_summary: Record<string, number>;
  not_intended_use: string;
  owner: string;
  privacy_review?: string;
  release_status?: string;
  risk_level?: string;
  rollback_conditions: string[];
  security_review?: string;
  segment_metrics?: Record<string, unknown>[];
  training_period: string;
  validation_period: string;
};

/** ModelVersionPayload */
export type ModelVersionPayload = {
  artifact_content: string;
  artifact_content_type?: string;
  artifact_kind?: string;
  artifact_metadata?: Record<string, unknown>;
  baseline_metrics: Record<string, number>;
  calibration_summary?: Record<string, unknown>;
  dataset_snapshot_id: string;
  feature_schema_version: string;
  git_sha?: string | null;
  label_version: string;
  metrics: Record<string, number>;
  min_training_records?: number;
  model_card: ModelCardPayload;
  monitoring_config?: Record<string, unknown>;
  rollback_target?: string | null;
  run_id?: string | null;
  segment_metrics?: SegmentMetricPayload[];
  stage?: string;
  thresholds: ThresholdPayload[];
  version: string;
};

/** MonitorGuardrailPayload */
export type MonitorGuardrailPayload = {
  higher_is_better?: boolean | null;
  max_degradation?: number | null;
  max_relative_degradation?: number | null;
  max_value?: number | null;
  metric_name: string;
  min_value?: number | null;
  warning_max_degradation?: number | null;
  warning_max_relative_degradation?: number | null;
  warning_max_value?: number | null;
  warning_min_value?: number | null;
};

/** NativeAssistedEntryCommand */
export type NativeAssistedEntryCommand = {
  fields: NativeAssistedEntryFields;
  reason: string;
  risk_acknowledged: boolean;
  risk_summary: string;
};

/** NativeAssistedEntryFields */
export type NativeAssistedEntryFields = {
  address: string;
  areaPing: number;
  floor?: string | null;
  listingStatus?: string | null;
  listingType?: string | null;
  providerListingId?: string | null;
  rent: number;
};

/** NativeIntakeScope */
export type NativeIntakeScope = {
  assigned_area_id?: string | null;
  brand_id?: string | null;
  heat_zone_id?: string | null;
  region_id?: string | null;
};

/** NativeReceiptCommitted[AssignmentReceipt] */
export type NativeReceiptCommitted_AssignmentReceipt_ = {
  observation: "RECEIPT_COMMITTED";
  observed_at: string;
  original_http_status: 200 | 201 | 202;
  receipt: AssignmentReceipt;
};

/** NativeReceiptCommitted[CanonicalIdentityReceipt] */
export type NativeReceiptCommitted_CanonicalIdentityReceipt_ = {
  observation: "RECEIPT_COMMITTED";
  observed_at: string;
  original_http_status: 200 | 201 | 202;
  receipt: CanonicalIdentityReceipt;
};

/** NativeReceiptCommitted[CanonicalIntakeAssistedEntryRequestReceipt] */
export type NativeReceiptCommitted_CanonicalIntakeAssistedEntryRequestReceipt_ = {
  observation: "RECEIPT_COMMITTED";
  observed_at: string;
  original_http_status: 200 | 201 | 202;
  receipt: CanonicalIntakeAssistedEntryRequestReceipt;
};

/** NativeReceiptCommitted[CanonicalIntakeReceipt] */
export type NativeReceiptCommitted_CanonicalIntakeReceipt_ = {
  observation: "RECEIPT_COMMITTED";
  observed_at: string;
  original_http_status: 200 | 201 | 202;
  receipt: CanonicalIntakeReceipt;
};

/** NativeReceiptCommitted[MatchCaseReceipt] */
export type NativeReceiptCommitted_MatchCaseReceipt_ = {
  observation: "RECEIPT_COMMITTED";
  observed_at: string;
  original_http_status: 200 | 201 | 202;
  receipt: MatchCaseReceipt;
};

/** NativeReceiptCommitted[SlaReceipt] */
export type NativeReceiptCommitted_SlaReceipt_ = {
  observation: "RECEIPT_COMMITTED";
  observed_at: string;
  original_http_status: 200 | 201 | 202;
  receipt: SlaReceipt;
};

/** NativeReceiptNotObserved */
export type NativeReceiptNotObserved = {
  observation: "NOT_OBSERVED";
  observed_at: string;
};

/** NetPlanActorPayload */
export type NetPlanActorPayload = {
  actor?: string;
  occurred_at?: string | null;
  reason?: string;
};

/** NetPlanDecisionPayload */
export type NetPlanDecisionPayload = {
  actor_id: string;
  approval_receipt_id?: string;
  decided_at?: string | null;
  decision?: string;
  reason: string;
};

/** NetPlanExecutionPayload */
export type NetPlanExecutionPayload = {
  executed_at?: string | null;
  executed_by?: string;
};

/** NetPlanOutcomePayload */
export type NetPlanOutcomePayload = {
  actor?: string;
  actual_gross_margin: number;
  observed_at?: string | null;
  source_snapshot_ids?: string[];
};

/** NetPlanScenarioPayload */
export type NetPlanScenarioPayload = {
  candidate_sites?: Record<string, unknown>[];
  constraints: Record<string, unknown>;
  created_at?: string | null;
  existing_stores?: Record<string, unknown>[];
  planning_horizon: string;
  scenario_id?: string | null;
  scenario_name: string;
  tenant_id: string;
};

/** NetPlanSolvePayload */
export type NetPlanSolvePayload = {
  actor?: string;
  alternative_limit?: number;
  reason?: string;
  solved_at?: string | null;
};

/** NetPlanUpdateScenarioPayload */
export type NetPlanUpdateScenarioPayload = {
  candidate_sites?: Record<string, unknown>[] | null;
  constraints?: Record<string, unknown> | null;
  existing_stores?: Record<string, unknown>[] | null;
  planning_horizon?: string | null;
  scenario_name?: string | null;
};

/** NetworkListingActorPayload */
export type NetworkListingActorPayload = {
  actorName?: string | null;
  actorRoleId?: string;
  reason?: string | null;
};

/** NetworkListingArchivePayload */
export type NetworkListingArchivePayload = {
  actorName?: string | null;
  actorRoleId?: string;
  expectedActorSubjectId?: string | null;
  reason?: string | null;
};

/** NetworkListingMergePayload */
export type NetworkListingMergePayload = {
  actorName?: string | null;
  actorRoleId?: string;
  expectedActorSubjectId?: string | null;
  reason?: string | null;
  riskAcknowledged?: boolean;
  riskSummary?: string | null;
  targetIfMatch?: string | null;
  targetListingId: string;
};

/** Narrow read contract preserving the existing authorized snapshot fields. */
export type NetworkListingRadarReadResponse = {
  heatZoneAvailability?: HeatZoneAvailabilityReadResponse | null;
  listings: NetworkListingReadResponse[];
};

/** The recorded hard-rule verdict; other authorized listing fields survive. */
export type NetworkListingReadResponse = {
  /** Recorded hard-rule failures. Null or absent means unmeasured, not passed. An empty array means a recorded check found no failures; a nonempty array names recorded failures. This field alone does not authorize promotion. */
  hardRuleFailures?: string[] | null;
};

/** NetworkRebalanceCounts */
export type NetworkRebalanceCounts = {
  pendingApprovals?: number;
  stores?: number;
};

/** NetworkRebalanceMetadata */
export type NetworkRebalanceMetadata = {
  avm?: Record<string, unknown> | null;
  canonicalPackage?: string | null;
  canonicalZipSha256?: string | null;
  netPlan?: Record<string, unknown> | null;
  screenLabels?: string[];
  serviceVersion?: string | null;
};

/** NetworkRebalanceModels */
export type NetworkRebalanceModels = {
  avm?: Record<string, unknown> | null;
  netPlan?: Record<string, unknown> | null;
};

/** NetworkRebalanceMutationResponse */
export type NetworkRebalanceMutationResponse = {
  auditEvent?: Record<string, unknown> | null;
  correlationId?: string | null;
  store: RebalanceStore;
};

/** NetworkRebalanceReviewResponse */
export type NetworkRebalanceReviewResponse = {
  approval?: Record<string, unknown> | null;
  auditEvent?: Record<string, unknown> | null;
  correlationId?: string | null;
  store: RebalanceStore;
};

/** NetworkRebalanceSnapshotResponse */
export type NetworkRebalanceSnapshotResponse = {
  auditEvents?: Record<string, unknown>[];
  correlationId?: string | null;
  counts?: NetworkRebalanceCounts;
  governApprovals?: Record<string, unknown>[];
  metadata?: NetworkRebalanceMetadata | Record<string, unknown> | null;
  models?: NetworkRebalanceModels | Record<string, unknown> | null;
  selectedScenario?: RebalanceScenario | null;
  selectedStore?: RebalanceStore | null;
  selectedStoreId?: string | null;
  source?: string | null;
  stores: RebalanceStore[];
};

/** NetworkScoringActorPayload */
export type NetworkScoringActorPayload = {
  actorName?: string | null;
  actorRoleId?: string;
  expectedActorSubjectId?: string | null;
  expectedJobVersion?: number | null;
  expectedReportId?: string | null;
  expectedReportVersion?: number | null;
  expectedTenantId?: string | null;
  reason?: string | null;
};

/** NetworkScoringBatchPayload */
export type NetworkScoringBatchPayload = {
  actorName?: string | null;
  actorRoleId?: string;
  candidateIds?: string[] | null;
  expectedActorSubjectId?: string | null;
  expectedJobVersion?: number | null;
  expectedReportId?: string | null;
  expectedReportVersion?: number | null;
  expectedTenantId?: string | null;
  reason?: string | null;
};

/** NetworkScoringComparePayload */
export type NetworkScoringComparePayload = {
  actorName?: string | null;
  actorRoleId?: string;
  candidateIds: string[];
  expectedActorSubjectId?: string | null;
  expectedJobVersion?: number | null;
  expectedReportId?: string | null;
  expectedReportVersion?: number | null;
  expectedTenantId?: string | null;
  reason?: string | null;
};

/** Per-role notification delivery preferences. */
export type NotificationPreferencesRequest = {
  channels: Record<string, boolean>;
  digest?: string;
  severityFloor?: string;
};

/** OpenCasePayload */
export type OpenCasePayload = {
  action_spec?: Record<string, unknown>;
  created_by: string;
  expected_outcome: string;
  idempotency_key?: string | null;
  kind: string;
  planned_end: string;
  planned_start: string;
  store_id: string;
  trigger_ref?: string;
};

/** OpenDecisionPayload */
export type OpenDecisionPayload = {
  created_by: string;
  expected_actor_subject_id?: string | null;
  expected_tenant_id?: string | null;
  report_id: string;
  reviewer_group_id?: string | null;
  submission_summary?: string | null;
};

/** PersonalListingSearchResponse */
export type PersonalListingSearchResponse = {
  created_at: string;
  deleted_at: string | null;
  name: string;
  owner_subject_id: string;
  query: ListingQueryResponse;
  resource: "intake";
  saved_view_id: string;
  shared_role: null;
  tenant_id: string;
  updated_at: string | null;
  version: number;
  visibility: "PRIVATE";
};

/** PlaceHoldPayload */
export type PlaceHoldPayload = {
  approvedBy: string;
  reason: string;
  subjectId: string;
  subjectType: string;
  tenantId: string;
};

/** PriceOpsActivationPayload */
export type PriceOpsActivationPayload = {
  executed_at?: string | null;
  executor?: string;
  intervention_type?: string;
  label_maturity_time?: string | null;
  measurement_method?: string;
};

/** PriceOpsActorPayload */
export type PriceOpsActorPayload = {
  actor?: string;
  exploration_algorithm?: string;
  exploration_gate_id?: string | null;
  exploration_history?: unknown[][] | null;
  exploration_seed?: number | null;
  occurred_at?: string | null;
  reason?: string;
};

/** PriceOpsApprovalPayload */
export type PriceOpsApprovalPayload = {
  actor_id: string;
  approved_at?: string | null;
  decision?: string;
  reason: string;
};

/** PriceOpsDecisionWritebackPayload */
export type PriceOpsDecisionWritebackPayload = {
  actor: string;
  decision: string;
  expected_status_history_count?: number | null;
  occurred_at?: string | null;
  reason: string;
  selected_scenario_id?: string | null;
};

/** PriceOpsEvaluationPayload */
export type PriceOpsEvaluationPayload = {
  actor?: string;
  actual_gross_margin: number;
  evidence_level?: EvidenceLevel | null;
  generated_at?: string | null;
  incremental_revenue?: number | null;
  measurement_method?: string;
  negative_impact_threshold?: number;
  outcome_window_end?: string | null;
  outcome_window_start?: string | null;
  store_actuals?: PriceOpsStoreActualsPayload[] | null;
};

/** PriceOpsExplorationCandidatesPayload */
export type PriceOpsExplorationCandidatesPayload = {
  algorithm?: string;
  at?: string | null;
  history?: unknown[][] | null;
  items: PriceOpsPlanItemPayload[];
  scope_brand_id?: string | null;
  scope_sku_group?: string | null;
  scope_store_group?: string | null;
  seed?: number | null;
  tenant_id: string;
};

/** PriceOpsExplorationGateRegisterPayload */
export type PriceOpsExplorationGateRegisterPayload = {
  approval_decision_id: string;
  approval_id: string;
  approved_by: string;
  budget_limit: number;
  decision_policy_version_id: string;
  effective_from: string;
  effective_to: string;
  gate_id?: string | null;
  rollback_condition: string;
  scope_brand_id?: string | null;
  scope_sku_group?: string | null;
  scope_store_group?: string | null;
  tenant_id: string;
};

/** PriceOpsExplorationGateRevokePayload */
export type PriceOpsExplorationGateRevokePayload = {
  reason: string;
  revoked_at?: string | null;
};

/** PriceOpsObservationPayload */
export type PriceOpsObservationPayload = {
  actor?: string;
  start_time?: string | null;
  stop_conditions?: Record<string, unknown>;
};

/** PriceOpsOptimizerJobPayload */
export type PriceOpsOptimizerJobPayload = {
  idempotency_key?: string | null;
  optimized_at?: string | null;
  plans: PriceOpsPlanPayload[];
};

/** PriceOpsPlanItemPayload */
export type PriceOpsPlanItemPayload = {
  applicable_max_price?: number | null;
  applicable_min_price?: number | null;
  baseline_demand: number;
  brand_id?: string | null;
  confidence?: number | null;
  current_price: number;
  elasticity_value?: number | null;
  horizon?: string;
  item_id?: string | null;
  machine_type: string;
  margin_floor_ratio?: number;
  max_decrease_pct?: number;
  max_increase_pct?: number;
  max_price?: number | null;
  min_price?: number | null;
  prediction_origin_time?: string | null;
  price_demand_observations?: Record<string, number>[] | null;
  price_ladder_step?: number;
  sku_group?: string | null;
  source_snapshot_ids?: string[];
  store_group?: string | null;
  store_id: string;
  unit_cost: number;
};

/** PriceOpsPlanPayload */
export type PriceOpsPlanPayload = {
  created_at?: string | null;
  exploration_algorithm?: string;
  exploration_gate_id?: string | null;
  exploration_history?: unknown[][] | null;
  exploration_seed?: number | null;
  idempotency_key?: string | null;
  items: PriceOpsPlanItemPayload[];
  plan_id?: string | null;
  tenant_id: string;
};

/** PriceOpsScenarioSimulationPayload */
export type PriceOpsScenarioSimulationPayload = {
  actor?: string;
  candidate_prices?: Record<string, number>;
  occurred_at?: string | null;
  reason?: string;
};

/** PriceOpsStoreActualsPayload */
export type PriceOpsStoreActualsPayload = {
  actual_gross_margin: number;
  incremental_revenue: number;
  source_snapshot_ids: string[];
  store_id: string;
};

/** PriceOpsSubmitPayload */
export type PriceOpsSubmitPayload = {
  actor?: string;
  expected_status_history_count?: number | null;
  exploration_algorithm?: string;
  exploration_gate_id?: string | null;
  exploration_history?: unknown[][] | null;
  exploration_seed?: number | null;
  occurred_at?: string | null;
  reason?: string;
};

/** PromotionDecisionReceipt */
export type PromotionDecisionReceipt = {
  audit_event_id: string;
  candidate_site_id?: string | null;
  correlation_id: string;
  decision_type: PromotionDecisionType;
  intake_id: string;
  listing_id: string;
  promotion_decision_id: string;
  proposer_subject_id: string;
  reviewer_subject_id?: string | null;
  site_score_job_id?: string | null;
  status: PromotionStatus;
  /** Target code persisted with this decision, verbatim; null for historical receipts without one. */
  target_format_code?: string | null;
  version: number;
};

/** PromotionDecisionType */
export type PromotionDecisionType = "STANDARD" | "LEGACY_RECONCILED";

/** PromotionRequest */
export type PromotionRequest = {
  gate_snapshot_sha256: string;
  reason: string;
  requested_reviewer_id?: string | null;
  risk_acknowledged?: boolean;
  target_format_code: string;
};

/** PromotionStatus */
export type PromotionStatus = "REQUESTED" | "VALIDATING" | "PENDING_REVIEW" | "REJECTED" | "APPROVED" | "CANDIDATE_CREATING" | "CANDIDATE_CREATED" | "SCORE_QUEUED" | "COMPLETED" | "FAILED" | "SCORE_FAILED";

/** PurgePayload */
export type PurgePayload = {
  approvedBy: string;
  dryRun?: boolean;
  reason: string;
  subjectId: string;
  subjectType: string;
  tenantId: string;
};

/** ReasonCommand */
export type ReasonCommand = {
  reason: string;
};

/** RebalanceActorPayload */
export type RebalanceActorPayload = {
  actorName?: string | null;
  actorRoleId?: string;
  reason?: string | null;
  simulateUnavailable?: boolean;
};

/** RebalanceScenario */
export type RebalanceScenario = {
  acknowledgeableConstraintClasses: ConstraintClass[];
  actions?: unknown[] | null;
  bindingConstraints?: string[];
  blockedConstraintClasses: ConstraintClass[];
  capacityDelta?: number | null;
  diagnostics?: unknown[];
  disclosurePolicyVersionId?: string | null;
  disclosureUndeclared?: boolean;
  evidenceIds?: string[];
  expectedGrossMargin?: number | null;
  id: string;
  inv?: string | null;
  investmentTwd?: number | null;
  isInfeasible?: boolean;
  isStale?: boolean;
  isSystemRecommendation?: boolean;
  modelledConstraintClasses: ConstraintClass[];
  modelled_constraint_classes: ConstraintClass[];
  name: string;
  payback?: string | null;
  rationale?: string | null;
  risk?: number | string | null;
  roi?: string | null;
  roiPct?: number | null;
  score?: number | null;
  selected?: boolean;
  solverStatus?: string | null;
  solverVersion?: string | null;
  time?: string | null;
  unmodelledConstraintClasses: ConstraintClass[];
  unmodelled_constraint_classes: ConstraintClass[];
};

/** RebalanceStore */
export type RebalanceStore = {
  approvalStatus?: string | null;
  avm?: Record<string, unknown> | null;
  avmConf?: string | null;
  avmEvidenceId?: string | null;
  avmJob?: Record<string, unknown> | null;
  avmModelVersion?: string | null;
  avmP10?: number | null;
  avmP50?: number | null;
  avmP90?: number | null;
  avmQualityDisposition?: string | null;
  avmQualityScoreStatus?: string | null;
  avmRequestId?: string | null;
  avmReserve?: string | null;
  avmSnapshotId?: string | null;
  canonicalAvmCaseId?: string | null;
  canonicalNetPlanScenarioIds?: string[] | null;
  evidence?: Record<string, unknown>[] | null;
  executionBoundary?: string | null;
  healthNote?: string | null;
  id: string;
  lightHistory?: string[] | null;
  monthlyRevenueLabel?: string | null;
  monthlyRevenueTwd?: number | null;
  netPlanJob?: Record<string, unknown> | null;
  netPlanModelVersion?: string | null;
  netPlanOptionId?: string | null;
  netPlanScenarios?: RebalanceScenario[];
  netPlanSnapshotId?: string | null;
  ownerName?: string | null;
  ownerRoleId?: string | null;
  relatedApprovalId?: string | null;
  relocationExecuted?: boolean | null;
  runtimeState?: Record<string, unknown> | null;
  selectedScenarioEvidenceId?: string | null;
  selectedScenarioId?: string | null;
  selectedScenarioOwner?: Record<string, unknown> | null;
  sourceIssueId?: string | null;
  status: string;
  statusLabel?: string | null;
  storeId: string;
  storeName: string;
  summary?: string | null;
  trend?: number[] | null;
  utilizationLabel?: string | null;
  utilizationPct?: number | null;
};

/** RebalanceSubmitPayload */
export type RebalanceSubmitPayload = {
  acknowledgedClasses?: (ConstraintClass | string)[] | null;
  acknowledgementActorId?: string | null;
  acknowledgementReason?: string | null;
  actorName?: string | null;
  actorRoleId?: string;
  approvalReceiptId?: string | null;
  reason: string;
  simulateUnavailable?: boolean;
};

/** RegisterFlagPayload */
export type RegisterFlagPayload = {
  bindings?: ScopeBindingPayload[];
  description?: string;
  expires_on?: string | null;
  high_risk?: boolean;
  key: string;
  owner: string;
  readiness?: string;
  reason: string;
  riskAcknowledged: boolean;
  scope?: FlagScope;
};

/** ReleaseHoldPayload */
export type ReleaseHoldPayload = {
  approvedBy: string;
  reason: string;
  subjectId: string;
  subjectType: string;
  tenantId: string;
};

/** ReleaseMonitorPayload */
export type ReleaseMonitorPayload = {
  baseline_metrics?: Record<string, number> | null;
  evaluated_by?: string | null;
  guardrails: MonitorGuardrailPayload[];
  observed_metrics: Record<string, number>;
};

/** ReleasePayload */
export type ReleasePayload = {
  affected_modules?: string[];
  approval_id: string;
  approved_by: string;
  expected_release_revision?: number | null;
  fail_criteria: string[];
  idempotency_key?: string | null;
  model_name: string;
  monitoring_window: string;
  reason: string;
  release_scope?: string;
  release_type: string;
  requested_by?: string | null;
  rollback_target?: string | null;
  success_criteria: string[];
  version: string;
};

/** RequestCanonicalIntakeSourcePolicyRecheck */
export type RequestCanonicalIntakeSourcePolicyRecheck = {
  reason: string;
};

/** RetryCheckpoint */
export type RetryCheckpoint = "RETRIEVING" | "PARSING" | "MATCHING" | "CANDIDATE_CREATING" | "SCORE_QUEUED";

/** RetryRequest */
export type RetryRequest = {
  checkpoint: RetryCheckpoint;
  override_retry_budget?: boolean;
  reason: string;
  risk_acknowledged?: boolean;
};

/** ReviewDecision */
export type ReviewDecision = "APPROVE" | "REJECT";

/** POST /operator/network-reviews/{review_id}/decide. */
export type ReviewDecisionPayload = {
  actorName?: string | null;
  actorRoleId?: string;
  conditions?: string | null;
  decision: string;
  overrideAck?: boolean;
  reason?: string;
  requiredData?: string[];
};

/** ReviewDecisionRequest */
export type ReviewDecisionRequest = {
  decision: ReviewDecision;
  reason: string;
  requested_changes?: string[];
  risk_acknowledged?: boolean;
};

/** ReviewFieldEvidence */
export type ReviewFieldEvidence = {
  conditions?: string[];
  decision: "APPROVED" | "REJECTED" | "NEEDS_REVISION";
  expectedRevision: number;
  reason: string;
  reviewChecklist?: Record<string, unknown>;
  surveyId: string;
};

/** ReviewSubmissionPayload */
export type ReviewSubmissionPayload = {
  decisionId: string | null;
  expectedActorSubjectId: string;
  expectedCandidateDigest: string;
  expectedCandidateReviewId: string | null;
  expectedCandidateState: string;
  expectedDecisionVersion?: number | null;
  expectedLatestReportId: string;
  expectedLatestReportVersion: number;
  expectedReportId: string;
  expectedReportVersion: number;
  expectedTenantId: string;
  reviewerGroupId: string;
  submissionSummary: string;
};

/** RiskReasonCommand */
export type RiskReasonCommand = {
  incident_or_change_id?: string | null;
  reason: string;
  risk_acknowledged: true;
};

/** Override a role's workspace grants (high-risk, audited). */
export type RoleWorkspacesRequest = {
  allowedWorkspaces: string[];
};

/** RollbackPayload */
export type RollbackPayload = {
  actor: string;
  command_context?: LifecycleCommandContext | null;
  expectedActorSubjectId?: string | null;
  expectedTenantId?: string | null;
  expected_version?: unknown;
  reason: string;
};

/** RollbackReceiptPayload */
export type RollbackReceiptPayload = {
  decider: string;
  decision_time: string;
  depreciation_version_pin?: string | null;
  reason: string;
  receipt_id?: string | null;
  target_expiry: string;
};

/** SavedView */
export type SavedView = {
  created_at: string;
  name: string;
  owner_subject_id: string;
  query: Record<string, unknown>;
  resource: "intake";
  saved_view_id: string;
  shared_role?: string | null;
  version: number;
  visibility?: SavedViewVisibility;
};

/** SavedViewRequest */
export type SavedViewRequest = {
  name: string;
  query: Record<string, unknown>;
  resource: "intake";
  shared_role?: string | null;
  visibility?: SavedViewVisibility;
};

/** SavedViewVisibility */
export type SavedViewVisibility = "PRIVATE" | "ROLE" | "TENANT";

/** ScopeBindingPayload */
export type ScopeBindingPayload = {
  source_id?: string | null;
  tenant_id: string;
};

/** ScopeContext */
export type ScopeContext = {
  assigned_area_id?: string | null;
  brand_id?: string | null;
  heat_zone_id?: string | null;
  region_id?: string | null;
  tenant_id: string;
};

/** Scope constraint parameters on Tenant, Brand, Region, Store, etc. */
export type ScopePayload = {
  assigned_area_ids?: string[];
  brand_ids?: string[];
  clearance?: string;
  heat_zone_ids?: string[];
  modules?: string[];
  region_ids?: string[];
  store_ids?: string[];
  tenant_id?: string;
};

/** ScoreExecutionRetryPayload */
export type ScoreExecutionRetryPayload = {
  expectedActorSubjectId?: string | null;
  expectedJobVersion: number;
  expectedTenantId?: string | null;
  expectedVersion: number;
  reason: string;
};

/** SegmentMetricPayload */
export type SegmentMetricPayload = {
  metrics: Record<string, number>;
  record_count: number;
  segment_name: string;
  segment_value: string;
};

/** Workspace settings patch. */
export type SettingsRequest = {
  values: Record<string, unknown>;
};

/** SiteScoreScoreJobPayload */
export type SiteScoreScoreJobPayload = {
  features?: Record<string, unknown>[];
  idempotency_key?: string | null;
  prediction_origin_time?: string | null;
};

/** SlaPauseRequest */
export type SlaPauseRequest = {
  expected_resume_at: string;
  reason: string;
};

/** SlaReceipt */
export type SlaReceipt = {
  active_pause_interval_id?: string | null;
  audit_event_id: string;
  correlation_id: string;
  due_at: string;
  due_soon_at?: string | null;
  paused_duration_seconds: number;
  sla_instance_id: string;
  state: SlaState;
  version: number;
};

/** SlaState */
export type SlaState = "ON_TRACK" | "DUE_SOON" | "OVERDUE" | "BREACHED" | "COMPLETED" | "PAUSED";

/** SourcePolicyState */
export type SourcePolicyState = "APPROVED_RETRIEVAL" | "ASSISTED_ENTRY_ONLY" | "AUTH_REQUIRED" | "SOURCE_BLOCKED" | "POLICY_UNKNOWN";

/** SourceValueExperimentPayload */
export type SourceValueExperimentPayload = {
  baseline_uncertainty_pct?: number;
  expected_uplift_pct?: number;
  experiment_id: string;
  gap_ids?: string[];
  hypothesis?: string;
  max_cost_units?: number;
  max_latency_hours?: number;
  max_quota_units?: number;
  paid_source?: boolean;
  prior_value_evidence?: boolean;
  sample_size?: number;
  scope?: string;
  source_id: string;
  status?: string;
  success_criteria?: string[];
  survey_effort_hours?: number;
};

/** SplitPartition */
export type SplitPartition = {
  source_identity_edge_ids: string[];
  target_property_id: string;
};

/** SplitPlan */
export type SplitPlan = {
  candidate_reassignment_plan: CandidateDispositionRequest[];
  expected_edge_versions: Record<string, number>;
  expected_listing_versions: Record<string, number>;
  expected_property_versions: Record<string, number>;
  partitions: SplitPartition[];
  source_property_id: string;
};

/** SplitProposal */
export type SplitProposal = {
  decision_type: "SPLIT";
  plan: SplitPlan;
  reason: string;
  risk_acknowledged: true;
};

/** SplitRequest */
export type SplitRequest = {
  partitions: IdentityPartition[];
  reason: string;
  risk_acknowledged: true;
  source_property_id: string;
  source_property_version?: number;
};

/** StopPayload */
export type StopPayload = {
  actor: string;
  command_context?: LifecycleCommandContext | null;
  expectedActorSubjectId?: string | null;
  expectedTenantId?: string | null;
  expected_version?: unknown;
  reason: string;
};

/** StoreOpsCameraPurposePayload */
export type StoreOpsCameraPurposePayload = {
  actorName?: string | null;
  actorRoleId?: string | null;
  auditNote?: string | null;
  cameraLocation?: string | null;
  issueId?: string | null;
  issueTitle?: string | null;
  privacyAcknowledged?: boolean;
  purpose: string;
  retentionHours?: number | null;
  storeId?: string | null;
  storeName?: string | null;
  timeWindow?: string | null;
};

/** StoreOpsTransitionPayload */
export type StoreOpsTransitionPayload = {
  actorName?: string | null;
  actorRoleId?: string | null;
  issueId?: string | null;
  issueTitle?: string | null;
  payload?: Record<string, unknown>;
  storeId?: string | null;
  storeName?: string | null;
};

/** SubmitCanonicalIntakeRequest */
export type SubmitCanonicalIntakeRequest = {
  intake_method: "URL" | "MANUAL";
  original_url?: string | null;
  reason: string;
  scope: NativeIntakeScope;
  source_id?: string | null;
};

/** SubmitFieldEvidence */
export type SubmitFieldEvidence = {
  attributes?: Record<string, unknown>;
  confidence?: number | null;
  expectedRevision: number;
  location: SurveyLocationPayload;
  mediaIds?: string[];
  reason: string;
  surveyedAt: string;
};

/** SurveyLocationPayload */
export type SurveyLocationPayload = {
  address?: string | null;
  h3_index?: string | null;
  latitude: number;
  longitude: number;
  srid?: number;
};

/** Assign a Task Center task to a role/subject. */
export type TaskAssignRequest = {
  assigneeId: string;
  assigneeName?: string | null;
  slaDueAt?: string | null;
};

/** ThresholdPayload */
export type ThresholdPayload = {
  higher_is_better?: boolean | null;
  max_degradation?: number | null;
  max_relative_degradation?: number | null;
  max_value?: number | null;
  metric_name: string;
  min_value?: number | null;
  warning_max_degradation?: number | null;
  warning_max_relative_degradation?: number | null;
  warning_max_value?: number | null;
  warning_min_value?: number | null;
};

/** TotalCountAccuracy */
export type TotalCountAccuracy = "EXACT" | "ESTIMATED";

/** POST /operator/growth/actions/{id}/transition — lifecycle advance. */
export type TransitionActionPayload = {
  actorName?: string | null;
  actorRoleId?: string | null;
  adliftJobId?: string | null;
  adliftReportId?: string | null;
  adliftReportVersion?: number | null;
  campaignId?: string | null;
  interventionId?: string | null;
  targetStatus: string;
};

/** TransitionReceipt */
export type TransitionReceipt = {
  actor: string;
  from_state: string | null;
  occurred_at: string;
  reason_code?: string | null;
  to_state: string;
  transition_id: string;
  version_after: number;
};

/** UnassignPayload */
export type UnassignPayload = {
  actor: string;
  command_context?: LifecycleCommandContext | null;
  expectedActorSubjectId?: string | null;
  expectedTenantId?: string | null;
  expected_version?: number | null;
};

/** UnmergeRequest */
export type UnmergeRequest = {
  original_decision_id: string;
  reason: string;
  replacement_edges: IdentityPartition[];
  risk_acknowledged: true;
};

/** UploadFieldAttachment */
export type UploadFieldAttachment = {
  caption?: string | null;
  capturedAt: string;
  contentType: string;
  dataBase64: string;
  expectedRevision: number;
  mediaKind: "PHOTO" | "VIDEO" | "AUDIO" | "DOCUMENT" | "SIGNATURE" | "OTHER";
  reason: string;
};

/** UrlIntakeRequest */
export type UrlIntakeRequest = {
  original_url: string;
  owner_subject_id?: string | null;
  purpose?: string;
  scope: ScopeContext;
};

/** POST /operator/users — payload for user role & scope assignment. */
export type UserSavePayload = {
  actorName?: string | null;
  actorRole?: string | null;
  attributes?: Record<string, unknown> | null;
  email?: string | null;
  name?: string | null;
  reason?: string;
  roles: string[];
  scope?: ScopePayload | null;
  status?: string;
  subjectId: string;
};

/** POST /operator/users/{subject_id}/status — payload for status change. */
export type UserStatusPayload = {
  actorName?: string | null;
  reason?: string;
  status: string;
};

/** ValidationError */
export type ValidationError = {
  ctx?: Record<string, unknown>;
  input?: unknown;
  loc: (string | number)[];
  msg: string;
  type: string;
};

/** ValueCasePayload */
export type ValueCasePayload = {
  actor: string;
  depreciation_version_pin?: string | null;
  rollback_receipt?: RollbackReceiptPayload | null;
};

/** XlsxCommitReceipt */
export type XlsxCommitReceipt = {
  accepted_count: number;
  batch_id: string;
  committed_at: string;
  correlation_id: string;
  intake_ids: string[];
  rejected_count: number;
  replayed?: boolean;
};

/** XlsxCommitRequest */
export type XlsxCommitRequest = {
  batch_id?: string | null;
  rows: Record<string, unknown>[];
  scope: ScopeContext;
};

/** XlsxPreviewRequest */
export type XlsxPreviewRequest = {
  custom_mapping?: Record<string, string> | null;
  file_base64: string;
  scope?: ScopeContext | null;
};

/** XlsxPreviewResponse */
export type XlsxPreviewResponse = {
  batch_id: string;
  has_formula_or_external_link_warnings: boolean;
  preview_rows: Record<string, unknown>[];
  rejected_count: number;
  row_errors: Record<string, unknown>[];
  schema_mapping: Record<string, string>;
  total_rows: number;
  valid_count: number;
  valid_rows: Record<string, unknown>[];
  warnings: string[];
};

/** ConflictCheckPayload */
export type apps__api__app__routes__interventions__ConflictCheckPayload = {
  actor: string;
  allow_overlap?: boolean;
  command_context?: LifecycleCommandContext | null;
  expectedActorSubjectId?: string | null;
  expectedTenantId?: string | null;
  expected_version?: unknown;
  reason?: string;
};

/** DecisionPayload */
export type apps__api__app__routes__interventions__DecisionPayload = {
  action: string;
  actor?: string | null;
  expectedActorSubjectId?: string | null;
  expectedTenantId?: string | null;
  expected_version?: number | null;
  reason?: string;
  review_context?: ApprovalReadContext | null;
};

/** OutcomePayload */
export type apps__api__app__routes__interventions__OutcomePayload = {
  actor: string;
  ad_spend?: number;
  command_context?: LifecycleCommandContext | null;
  control_store_count?: number;
  evaluation_method?: string;
  expectedActorSubjectId?: string | null;
  expectedTenantId?: string | null;
  expected_version?: unknown;
  has_control_group?: boolean;
  incremental_gross_margin?: number;
  incremental_revenue?: number;
  measurement_method?: string | null;
  pretrend_status?: string;
  randomized?: boolean;
  treatment_store_count?: number;
};

/** SubmitPayload */
export type apps__api__app__routes__interventions__SubmitPayload = {
  actor: string;
  command_context?: LifecycleCommandContext | null;
  expectedActorSubjectId?: string | null;
  expectedTenantId?: string | null;
  expected_version?: unknown;
};

/** POST /operator/governance/decisions — approve / return / reject. */
export type apps__api__app__routes__operator_modules__governance__DecisionPayload = {
  action: string;
  actorName?: string | null;
  approvalId: string;
  reason?: string;
  role?: string;
};

/** POST /operator/growth/conflicts/check — run the five conflict checks. */
export type apps__api__app__routes__operator_modules__growth__ConflictCheckPayload = {
  budget?: number;
  channel?: string;
  excludeActionId?: string | null;
  kind?: string;
  observationWindow?: string;
  store?: string;
};

/** POST /operator/growth/actions/{id}/outcome — effectiveness writeback. */
export type apps__api__app__routes__operator_modules__growth__OutcomePayload = {
  actorName?: string | null;
  actorRoleId?: string | null;
  evidenceLevel?: EvidenceLevel | null;
  observedLift?: number | null;
  outcome: string;
  rationale?: string;
  requiredAction: string;
};

/** POST /operator/growth/actions/{id}/submit — submit draft for approval. */
export type apps__api__app__routes__operator_modules__growth__SubmitPayload = {
  actorName?: string | null;
  actorRoleId?: string | null;
};

/** DecisionPayload */
export type apps__api__app__routes__sitescore__DecisionPayload = {
  action: string;
  actor: string;
  expected_actor_subject_id?: string | null;
  expected_tenant_id?: string | null;
  expected_version?: number | null;
  reason?: string;
};



/** Every versioned operation the API serves, and its methods. */
export const API_PATHS = {
  "/api/v1/adlift/campaigns": ["POST"],
  "/api/v1/adlift/campaigns/{campaign_id}": ["GET"],
  "/api/v1/adlift/campaigns/{campaign_id}/budget-revisions": ["POST"],
  "/api/v1/adlift/incrementality-jobs": ["POST"],
  "/api/v1/adlift/incrementality-jobs/{job_id}": ["GET"],
  "/api/v1/adlift/reports": ["GET"],
  "/api/v1/adlift/reports/{campaign_id}": ["GET"],
  "/api/v1/admin/feature-flags": ["GET", "POST"],
  "/api/v1/admin/feature-flags/{key}": ["GET"],
  "/api/v1/admin/feature-flags/{key}/approve": ["POST"],
  "/api/v1/admin/feature-flags/{key}/disable": ["POST"],
  "/api/v1/admin/feature-flags/{key}/enable": ["POST"],
  "/api/v1/admin/feature-flags/{key}/scope": ["POST"],
  "/api/v1/assignments/{assignment_id}/actions/claim": ["POST"],
  "/api/v1/assignments/{assignment_id}/actions/claim/receipt": ["GET"],
  "/api/v1/assignments/{assignment_id}/actions/complete": ["POST"],
  "/api/v1/assignments/{assignment_id}/actions/complete/receipt": ["GET"],
  "/api/v1/assignments/{assignment_id}/actions/transfer": ["POST"],
  "/api/v1/assignments/{assignment_id}/actions/transfer/receipt": ["GET"],
  "/api/v1/assignments/{assignment_id}/transfer-targets": ["GET"],
  "/api/v1/audit/events": ["GET"],
  "/api/v1/audit/evidence/export": ["POST"],
  "/api/v1/audit/evidence/exports": ["GET"],
  "/api/v1/audit/evidence/exports/{export_id}": ["GET"],
  "/api/v1/audit/evidence/exports/{export_id}/download": ["GET"],
  "/api/v1/audit/evidence/exports/{export_id}/legal-hold": ["POST"],
  "/api/v1/audit/evidence/ledger": ["GET"],
  "/api/v1/audit/evidence/preview": ["POST"],
  "/api/v1/audit/evidence/retention/expired": ["GET"],
  "/api/v1/audit/evidence/retention/purge": ["POST"],
  "/api/v1/audit/evidence/sources": ["GET"],
  "/api/v1/auth/invitations/accept": ["POST"],
  "/api/v1/auth/principal": ["GET"],
  "/api/v1/avm/calibration": ["POST"],
  "/api/v1/avm/cases": ["GET", "POST"],
  "/api/v1/avm/cases/{case_id}": ["GET"],
  "/api/v1/avm/cases/{case_id}/dataroom": ["GET", "POST"],
  "/api/v1/avm/cases/{case_id}/dataroom/export": ["POST"],
  "/api/v1/avm/cases/{case_id}/finance-approval": ["POST"],
  "/api/v1/avm/cases/{case_id}/normalize": ["POST"],
  "/api/v1/avm/cases/{case_id}/report": ["GET"],
  "/api/v1/avm/cases/{case_id}/reports": ["GET"],
  "/api/v1/avm/cases/{case_id}/value": ["POST"],
  "/api/v1/avm/deal-outcomes": ["GET", "POST"],
  "/api/v1/avm/deal-outcomes/export": ["POST"],
  "/api/v1/avm/deal-outcomes/{outcome_id}": ["GET"],
  "/api/v1/canonical-identity-decisions/{decision_id}": ["GET"],
  "/api/v1/canonical-identity-decisions/{decision_id}/actions/cancel-job": ["POST"],
  "/api/v1/canonical-identity-decisions/{decision_id}/actions/review": ["POST"],
  "/api/v1/canonical-identity-decisions/{decision_id}/actions/review/receipt": ["GET"],
  "/api/v1/canonical-identity-decisions/{decision_id}/job": ["GET"],
  "/api/v1/canonical-intakes": ["GET", "POST"],
  "/api/v1/canonical-intakes/submissions/receipt": ["GET"],
  "/api/v1/canonical-intakes/{intake_id}": ["GET"],
  "/api/v1/canonical-intakes/{intake_id}/assisted-entry-completions": ["POST"],
  "/api/v1/canonical-intakes/{intake_id}/assisted-entry-completions/receipt": ["GET"],
  "/api/v1/canonical-intakes/{intake_id}/assisted-entry-completions/{request_id}/cancel": ["POST"],
  "/api/v1/canonical-intakes/{intake_id}/cancel": ["POST"],
  "/api/v1/canonical-intakes/{intake_id}/parser-runs/{parser_run_id}/fields": ["GET"],
  "/api/v1/canonical-intakes/{intake_id}/processing-evidence": ["GET"],
  "/api/v1/canonical-intakes/{intake_id}/processing-history": ["GET"],
  "/api/v1/canonical-intakes/{intake_id}/source-policy-rechecks": ["POST"],
  "/api/v1/canonical-intakes/{intake_id}/source-policy-rechecks/{request_id}/cancel": ["POST"],
  "/api/v1/external-data/freshness": ["GET"],
  "/api/v1/external-data/ingestion-runs": ["GET", "POST"],
  "/api/v1/external-data/ingestion-runs/{run_id}": ["GET"],
  "/api/v1/external-data/quarantine": ["GET"],
  "/api/v1/feature-flags": ["GET"],
  "/api/v1/forecastops/alerts": ["GET"],
  "/api/v1/forecastops/alerts/backfill-precision": ["POST"],
  "/api/v1/forecastops/alerts/precision": ["GET"],
  "/api/v1/forecastops/alerts/{alert_id}/acknowledge": ["POST"],
  "/api/v1/forecastops/feedbacks": ["GET", "POST"],
  "/api/v1/forecastops/feedbacks/{feedback_id}": ["GET"],
  "/api/v1/forecastops/feedbacks/{feedback_id}/approve": ["POST"],
  "/api/v1/forecastops/feedbacks/{feedback_id}/reject": ["POST"],
  "/api/v1/forecastops/forecast-jobs": ["POST"],
  "/api/v1/forecastops/forecast-jobs/{job_id}": ["GET"],
  "/api/v1/forecastops/forecast-outputs/{forecast_output_id}": ["GET"],
  "/api/v1/forecastops/forecasts": ["GET"],
  "/api/v1/forecastops/intervention-handoffs": ["GET"],
  "/api/v1/forecastops/intervention-handoffs/{handoff_id}/execute": ["POST"],
  "/api/v1/forecastops/prediction-runs/{prediction_run_id}": ["GET"],
  "/api/v1/forecastops/timeseries": ["GET", "POST"],
  "/api/v1/heatzones": ["GET"],
  "/api/v1/heatzones/absorption/outcomes": ["POST"],
  "/api/v1/heatzones/compositions": ["GET"],
  "/api/v1/heatzones/map": ["GET"],
  "/api/v1/heatzones/merge-split/evaluate": ["POST"],
  "/api/v1/heatzones/merge-split/proposals": ["GET"],
  "/api/v1/heatzones/merge-split/proposals/{proposal_id}": ["GET"],
  "/api/v1/heatzones/merge-split/proposals/{proposal_id}/approve": ["POST"],
  "/api/v1/heatzones/merge-split/proposals/{proposal_id}/preview": ["POST"],
  "/api/v1/heatzones/merge-split/proposals/{proposal_id}/reject": ["POST"],
  "/api/v1/heatzones/score-jobs": ["POST"],
  "/api/v1/heatzones/snapshots/{snapshot_id}": ["GET"],
  "/api/v1/heatzones/zones/{zone_id}/composition": ["GET"],
  "/api/v1/heatzones/zones/{zone_id}/lineage": ["GET"],
  "/api/v1/heatzones/zones/{zone_id}/override": ["POST"],
  "/api/v1/heatzones/zones/{zone_id}/rollback": ["POST"],
  "/api/v1/heatzones/{h3_index}": ["GET"],
  "/api/v1/identity-decisions/{decision_id}": ["GET"],
  "/api/v1/identity-decisions/{decision_id}/actions/reverse": ["POST"],
  "/api/v1/identity-decisions/{decision_id}/actions/review": ["POST"],
  "/api/v1/identity/merge": ["POST"],
  "/api/v1/identity/split": ["POST"],
  "/api/v1/identity/unmerge": ["POST"],
  "/api/v1/intake-batches": ["POST"],
  "/api/v1/intake-batches/xlsx/commit": ["POST"],
  "/api/v1/intake-batches/xlsx/errors/{batch_id}/export": ["GET"],
  "/api/v1/intake-batches/xlsx/preview": ["POST"],
  "/api/v1/intakes": ["GET"],
  "/api/v1/intakes/url": ["POST"],
  "/api/v1/intakes/{intake_id}": ["GET"],
  "/api/v1/intakes/{intake_id}/actions/cancel": ["POST"],
  "/api/v1/intakes/{intake_id}/actions/quarantine": ["POST"],
  "/api/v1/intakes/{intake_id}/actions/reopen": ["POST"],
  "/api/v1/intakes/{intake_id}/assignment": ["PUT"],
  "/api/v1/intakes/{intake_id}/assignment/receipt": ["GET"],
  "/api/v1/intakes/{intake_id}/assignment/targets": ["GET"],
  "/api/v1/intakes/{intake_id}/corrections": ["POST"],
  "/api/v1/intakes/{intake_id}/match-case": ["GET", "POST"],
  "/api/v1/intakes/{intake_id}/match-case/property-options": ["GET"],
  "/api/v1/intakes/{intake_id}/match-case/receipt": ["GET"],
  "/api/v1/intakes/{intake_id}/promotion-decision": ["GET"],
  "/api/v1/intakes/{intake_id}/promotion-requests": ["POST"],
  "/api/v1/interventions": ["GET", "POST"],
  "/api/v1/interventions/{intervention_id}": ["GET"],
  "/api/v1/interventions/{intervention_id}/action": ["POST"],
  "/api/v1/interventions/{intervention_id}/adjust": ["POST"],
  "/api/v1/interventions/{intervention_id}/approve": ["POST"],
  "/api/v1/interventions/{intervention_id}/assign": ["POST"],
  "/api/v1/interventions/{intervention_id}/close": ["POST"],
  "/api/v1/interventions/{intervention_id}/command-context": ["GET"],
  "/api/v1/interventions/{intervention_id}/conflict-check": ["POST"],
  "/api/v1/interventions/{intervention_id}/eligibility": ["POST"],
  "/api/v1/interventions/{intervention_id}/evaluate": ["POST"],
  "/api/v1/interventions/{intervention_id}/execute": ["POST"],
  "/api/v1/interventions/{intervention_id}/label": ["GET"],
  "/api/v1/interventions/{intervention_id}/outcomes": ["POST"],
  "/api/v1/interventions/{intervention_id}/rollback": ["POST"],
  "/api/v1/interventions/{intervention_id}/stop": ["POST"],
  "/api/v1/interventions/{intervention_id}/submit": ["POST"],
  "/api/v1/interventions/{intervention_id}/unassign": ["POST"],
  "/api/v1/jobs": ["POST"],
  "/api/v1/jobs/{job_id}": ["GET"],
  "/api/v1/jobs/{job_id}/receipt": ["GET"],
  "/api/v1/jobs/{job_id}/retries": ["POST"],
  "/api/v1/jobs/{job_id}/retry": ["POST"],
  "/api/v1/learninghub/dataset-snapshots": ["POST"],
  "/api/v1/learninghub/dataset-snapshots/{dataset_snapshot_id}/triage": ["GET", "POST"],
  "/api/v1/learninghub/models": ["GET"],
  "/api/v1/learninghub/models/{model_name}": ["GET"],
  "/api/v1/learninghub/models/{model_name}/evidence": ["GET"],
  "/api/v1/learninghub/models/{model_name}/versions": ["POST"],
  "/api/v1/learninghub/models/{model_name}/versions/{version}/approval": ["POST"],
  "/api/v1/learninghub/oss-capabilities": ["GET"],
  "/api/v1/learninghub/releases": ["GET", "POST"],
  "/api/v1/learninghub/releases/{release_id}/monitor": ["POST"],
  "/api/v1/learninghub/releases/{release_id}/monitoring": ["GET", "POST"],
  "/api/v1/listings/addresses/{address_id}": ["GET"],
  "/api/v1/listings/addresses/{address_id}/corrections": ["GET", "POST"],
  "/api/v1/listings/addresses/{address_id}/corrections/{correction_id}/rollback": ["POST"],
  "/api/v1/listings/candidates": ["GET"],
  "/api/v1/listings/import": ["POST"],
  "/api/v1/listings/import-jobs": ["POST"],
  "/api/v1/market-intelligence/acquisition-plans": ["GET", "POST"],
  "/api/v1/market-intelligence/acquisition-plans/{plan_id}": ["GET"],
  "/api/v1/market-intelligence/cells": ["GET"],
  "/api/v1/market-intelligence/cells/{cell_id}": ["GET"],
  "/api/v1/market-intelligence/compare": ["GET", "POST"],
  "/api/v1/market-intelligence/coverage": ["GET"],
  "/api/v1/market-intelligence/data-gaps": ["GET"],
  "/api/v1/market-intelligence/data-gaps/{gap_id}": ["GET"],
  "/api/v1/market-intelligence/diagnostics": ["GET"],
  "/api/v1/market-intelligence/evidence/cells/{cell_id}": ["GET"],
  "/api/v1/market-intelligence/evidence/{site_id}": ["GET"],
  "/api/v1/market-intelligence/health": ["GET"],
  "/api/v1/market-intelligence/sites/context/batch": ["POST"],
  "/api/v1/market-intelligence/sites/{site_id}/context": ["GET"],
  "/api/v1/market-survey/assignees": ["GET"],
  "/api/v1/market-survey/assignments": ["GET", "POST"],
  "/api/v1/market-survey/assignments/{assignment_id}": ["GET"],
  "/api/v1/market-survey/assignments/{assignment_id}/attachments": ["GET", "POST"],
  "/api/v1/market-survey/assignments/{assignment_id}/attachments/{media_id}/content": ["GET"],
  "/api/v1/market-survey/assignments/{assignment_id}/evidence": ["GET"],
  "/api/v1/market-survey/assignments/{assignment_id}/review": ["POST"],
  "/api/v1/market-survey/assignments/{assignment_id}/submit": ["POST"],
  "/api/v1/market-survey/assignments/{assignment_id}/{operation}": ["POST"],
  "/api/v1/match-cases/{match_case_id}/decisions": ["POST"],
  "/api/v1/match-cases/{match_case_id}/identity-context": ["GET"],
  "/api/v1/match-cases/{match_case_id}/identity-decisions": ["POST"],
  "/api/v1/match-cases/{match_case_id}/identity-decisions/receipt": ["GET"],
  "/api/v1/netplan/scenarios": ["GET", "POST"],
  "/api/v1/netplan/scenarios/{scenario_id}": ["GET", "PUT"],
  "/api/v1/netplan/scenarios/{scenario_id}/close": ["POST"],
  "/api/v1/netplan/scenarios/{scenario_id}/decide": ["POST"],
  "/api/v1/netplan/scenarios/{scenario_id}/execute": ["POST"],
  "/api/v1/netplan/scenarios/{scenario_id}/outcomes": ["POST"],
  "/api/v1/netplan/scenarios/{scenario_id}/solve": ["POST"],
  "/api/v1/netplan/scenarios/{scenario_id}/submit": ["POST"],
  "/api/v1/operator/approvals": ["GET"],
  "/api/v1/operator/approvals/{approval_id}/decision": ["POST"],
  "/api/v1/operator/area-planning-drafts": ["GET", "POST"],
  "/api/v1/operator/area-planning-drafts/{identity}": ["GET", "PUT"],
  "/api/v1/operator/area-planning-drafts/{identity}/materialize": ["POST"],
  "/api/v1/operator/avm/cases": ["GET", "POST"],
  "/api/v1/operator/avm/cases/{case_id}": ["GET"],
  "/api/v1/operator/avm/cases/{case_id}/dataroom": ["POST"],
  "/api/v1/operator/avm/cases/{case_id}/dataroom/attachments": ["POST"],
  "/api/v1/operator/avm/cases/{case_id}/dataroom/attachments/{file_id}": ["GET"],
  "/api/v1/operator/avm/cases/{case_id}/dataroom/attachments/{file_id}/revoke": ["POST"],
  "/api/v1/operator/avm/cases/{case_id}/dataroom/exports": ["POST"],
  "/api/v1/operator/avm/cases/{case_id}/dataroom/exports/{export_id}": ["GET"],
  "/api/v1/operator/avm/cases/{case_id}/finance-approval": ["POST"],
  "/api/v1/operator/avm/cases/{case_id}/normalize": ["POST"],
  "/api/v1/operator/avm/cases/{case_id}/value": ["POST"],
  "/api/v1/operator/avm/context": ["GET"],
  "/api/v1/operator/bootstrap": ["GET"],
  "/api/v1/operator/comments": ["GET", "POST"],
  "/api/v1/operator/comments/{comment_id}": ["PATCH"],
  "/api/v1/operator/evidence/{evidence_id}/purpose": ["POST"],
  "/api/v1/operator/governance/decisions": ["POST"],
  "/api/v1/operator/governance/evidence-package": ["POST"],
  "/api/v1/operator/governance/evidence-packages": ["GET"],
  "/api/v1/operator/governance/snapshot": ["GET"],
  "/api/v1/operator/growth/actions": ["GET", "POST"],
  "/api/v1/operator/growth/actions/{action_id}": ["GET"],
  "/api/v1/operator/growth/actions/{action_id}/outcome": ["POST"],
  "/api/v1/operator/growth/actions/{action_id}/submit": ["POST"],
  "/api/v1/operator/growth/actions/{action_id}/transition": ["POST"],
  "/api/v1/operator/growth/approvals": ["GET"],
  "/api/v1/operator/growth/approvals/{approval_id}/decision": ["POST"],
  "/api/v1/operator/growth/conflicts/check": ["POST"],
  "/api/v1/operator/growth/decisions": ["GET"],
  "/api/v1/operator/growth/freshness": ["GET"],
  "/api/v1/operator/growth/recommendations": ["GET"],
  "/api/v1/operator/growth/segments": ["GET"],
  "/api/v1/operator/growth/summary": ["GET"],
  "/api/v1/operator/issues": ["GET"],
  "/api/v1/operator/issues/{issue_id}/{action_type}": ["POST"],
  "/api/v1/operator/network-listings": ["GET"],
  "/api/v1/operator/network-listings/": ["GET"],
  "/api/v1/operator/network-listings/geocode/adopt": ["POST"],
  "/api/v1/operator/network-listings/geocode/search": ["POST"],
  "/api/v1/operator/network-listings/intake": ["GET"],
  "/api/v1/operator/network-listings/intake/submit": ["POST"],
  "/api/v1/operator/network-listings/intake/{intake_id}": ["GET"],
  "/api/v1/operator/network-listings/intake/{intake_id}/correct": ["POST"],
  "/api/v1/operator/network-listings/intake/{intake_id}/decide": ["POST"],
  "/api/v1/operator/network-listings/intake/{intake_id}/promote": ["POST"],
  "/api/v1/operator/network-listings/intake/{intake_id}/retry": ["POST"],
  "/api/v1/operator/network-listings/listings/{listing_id}/archive": ["POST"],
  "/api/v1/operator/network-listings/listings/{listing_id}/convert": ["POST"],
  "/api/v1/operator/network-listings/listings/{listing_id}/history": ["GET"],
  "/api/v1/operator/network-listings/listings/{listing_id}/merge": ["POST"],
  "/api/v1/operator/network-listings/listings/{listing_id}/photos/{content_sha256}": ["GET"],
  "/api/v1/operator/network-listings/reset": ["POST"],
  "/api/v1/operator/network-listings/searches": ["GET", "POST"],
  "/api/v1/operator/network-listings/searches/{identity}": ["DELETE", "GET", "PUT"],
  "/api/v1/operator/network-listings/searches/{identity}/results": ["GET"],
  "/api/v1/operator/network-rebalance": ["GET"],
  "/api/v1/operator/network-rebalance/": ["GET"],
  "/api/v1/operator/network-rebalance/reset": ["POST"],
  "/api/v1/operator/network-rebalance/stores/{store_id}/avm/complete": ["POST"],
  "/api/v1/operator/network-rebalance/stores/{store_id}/avm/request": ["POST"],
  "/api/v1/operator/network-rebalance/stores/{store_id}/netplan/solve": ["POST"],
  "/api/v1/operator/network-rebalance/stores/{store_id}/scenarios/{scenario_id}/select": ["POST"],
  "/api/v1/operator/network-rebalance/stores/{store_id}/submit-review": ["POST"],
  "/api/v1/operator/network-reviews": ["GET"],
  "/api/v1/operator/network-reviews/": ["GET"],
  "/api/v1/operator/network-reviews/candidates/{candidate_id}/submission-context": ["GET"],
  "/api/v1/operator/network-reviews/candidates/{candidate_id}/submit": ["POST"],
  "/api/v1/operator/network-reviews/reset": ["POST"],
  "/api/v1/operator/network-reviews/{review_id}/decide": ["POST"],
  "/api/v1/operator/network-reviews/{review_id}/decision": ["POST"],
  "/api/v1/operator/network-reviews/{review_id}/decision-context": ["GET"],
  "/api/v1/operator/network-scoring": ["GET"],
  "/api/v1/operator/network-scoring/": ["GET"],
  "/api/v1/operator/network-scoring/candidates/{candidate_id}/execution-context": ["GET"],
  "/api/v1/operator/network-scoring/candidates/{candidate_id}/score": ["POST"],
  "/api/v1/operator/network-scoring/compare": ["POST"],
  "/api/v1/operator/network-scoring/execution-requests/{request_id}": ["GET"],
  "/api/v1/operator/network-scoring/execution-requests/{request_id}/retry": ["POST"],
  "/api/v1/operator/network-scoring/reset": ["POST"],
  "/api/v1/operator/network-scoring/score": ["POST"],
  "/api/v1/operator/privacy/export": ["POST"],
  "/api/v1/operator/privacy/export/download/{download_evidence_id}": ["GET"],
  "/api/v1/operator/privacy/export/verify/{export_id}": ["GET"],
  "/api/v1/operator/privacy/hold": ["POST"],
  "/api/v1/operator/privacy/hold/release": ["POST"],
  "/api/v1/operator/privacy/purge": ["POST"],
  "/api/v1/operator/search": ["GET"],
  "/api/v1/operator/seed/reset": ["POST"],
  "/api/v1/operator/shell/admin": ["GET"],
  "/api/v1/operator/shell/admin/roles/{target_role_id}/workspaces": ["PUT"],
  "/api/v1/operator/shell/franchisee": ["GET"],
  "/api/v1/operator/shell/franchisee/acknowledgement": ["POST"],
  "/api/v1/operator/shell/franchisee/reports": ["POST"],
  "/api/v1/operator/shell/franchisee/reports/{report_id}": ["GET"],
  "/api/v1/operator/shell/franchisee/reports/{report_id}/attachments/{attachment_id}/content": ["GET"],
  "/api/v1/operator/shell/home": ["GET"],
  "/api/v1/operator/shell/notifications": ["GET"],
  "/api/v1/operator/shell/notifications/preferences": ["GET", "PUT"],
  "/api/v1/operator/shell/notifications/{notification_id}/acknowledgement": ["POST"],
  "/api/v1/operator/shell/search": ["GET"],
  "/api/v1/operator/shell/settings": ["GET", "PUT"],
  "/api/v1/operator/shell/tasks": ["GET"],
  "/api/v1/operator/shell/tasks/{task_id}/assignment": ["POST"],
  "/api/v1/operator/store-ops/issues": ["GET"],
  "/api/v1/operator/store-ops/issues/{issue_id}": ["GET"],
  "/api/v1/operator/store-ops/issues/{issue_id}/attachments": ["GET", "POST"],
  "/api/v1/operator/store-ops/issues/{issue_id}/attachments/{attachment_id}": ["DELETE", "GET"],
  "/api/v1/operator/store-ops/issues/{issue_id}/attachments/{attachment_id}/download": ["GET"],
  "/api/v1/operator/store-ops/issues/{issue_id}/camera-purpose": ["POST"],
  "/api/v1/operator/store-ops/issues/{issue_id}/evidence": ["GET"],
  "/api/v1/operator/store-ops/issues/{issue_id}/forecast/report": ["GET"],
  "/api/v1/operator/store-ops/issues/{issue_id}/{action_type}": ["POST"],
  "/api/v1/operator/store-ops/summary": ["GET"],
  "/api/v1/operator/today": ["GET"],
  "/api/v1/operator/users": ["GET", "POST"],
  "/api/v1/operator/users/audit-trail": ["GET"],
  "/api/v1/operator/users/create": ["POST"],
  "/api/v1/operator/users/dev-smoke-journal": ["GET", "POST"],
  "/api/v1/operator/users/invitations": ["POST"],
  "/api/v1/operator/users/invitations/{invitation_id}/revoke": ["POST"],
  "/api/v1/operator/users/invite": ["POST"],
  "/api/v1/operator/users/roles": ["GET"],
  "/api/v1/operator/users/{subject_id}": ["GET"],
  "/api/v1/operator/users/{subject_id}/status": ["POST"],
  "/api/v1/platform/dashboards/provisioned": ["GET"],
  "/api/v1/platform/metrics/export": ["GET"],
  "/api/v1/platform/observability": ["GET"],
  "/api/v1/platform/release-identity": ["GET"],
  "/api/v1/priceops/exploration-candidates": ["POST"],
  "/api/v1/priceops/exploration-gates": ["GET", "POST"],
  "/api/v1/priceops/exploration-gates/{gate_id}/revoke": ["POST"],
  "/api/v1/priceops/optimizer-jobs": ["POST"],
  "/api/v1/priceops/optimizer-jobs/{job_id}": ["GET"],
  "/api/v1/priceops/plans": ["GET", "POST"],
  "/api/v1/priceops/plans/{plan_id}": ["GET"],
  "/api/v1/priceops/plans/{plan_id}/activate": ["POST"],
  "/api/v1/priceops/plans/{plan_id}/activation-receipt": ["GET"],
  "/api/v1/priceops/plans/{plan_id}/approve": ["POST"],
  "/api/v1/priceops/plans/{plan_id}/comparison": ["GET"],
  "/api/v1/priceops/plans/{plan_id}/decision-writeback": ["POST"],
  "/api/v1/priceops/plans/{plan_id}/evaluate": ["POST"],
  "/api/v1/priceops/plans/{plan_id}/observation": ["POST"],
  "/api/v1/priceops/plans/{plan_id}/optimize": ["POST"],
  "/api/v1/priceops/plans/{plan_id}/rollback": ["POST"],
  "/api/v1/priceops/plans/{plan_id}/simulate": ["POST"],
  "/api/v1/priceops/plans/{plan_id}/simulate-scenario": ["POST"],
  "/api/v1/priceops/plans/{plan_id}/submit": ["POST"],
  "/api/v1/promotion-decisions/{promotion_decision_id}": ["GET"],
  "/api/v1/promotion-decisions/{promotion_decision_id}/actions/review": ["POST"],
  "/api/v1/saved-views": ["GET", "POST"],
  "/api/v1/sitescore/decisions": ["POST"],
  "/api/v1/sitescore/decisions/{decision_id}": ["GET"],
  "/api/v1/sitescore/decisions/{decision_id}/decision": ["POST"],
  "/api/v1/sitescore/prediction-runs/{prediction_run_id}": ["GET"],
  "/api/v1/sitescore/realized": ["GET"],
  "/api/v1/sitescore/reports": ["GET", "POST"],
  "/api/v1/sitescore/reports/{candidate_site_id}": ["GET"],
  "/api/v1/sitescore/runs/{sitescore_run_id}": ["GET"],
  "/api/v1/sitescore/score-jobs": ["POST"],
  "/api/v1/sla-instances/{sla_instance_id}/actions/pause": ["POST"],
  "/api/v1/sla-instances/{sla_instance_id}/actions/pause/receipt": ["GET"],
  "/api/v1/sla-instances/{sla_instance_id}/actions/resume": ["POST"],
  "/api/v1/sla-instances/{sla_instance_id}/actions/resume/receipt": ["GET"],
} as const;

export type ApiPath = keyof typeof API_PATHS;
