/**
 * Govern workspace (治理稽核) API loader — ODP-OC-R4-009.
 *
 * Runtime API client used by the Govern workspace. Local development may
 * retain embedded fixtures, while production treats null, seed, empty, and
 * incomplete snapshots as unavailable:
 *
 *   Read  — fetchGovernanceSnapshot()
 *     GET /api/v1/operator/governance/snapshot → { approvals, decisions,
 *     auditRows, statusBoard, evidencePackages }. On any network/parse error
 *     it returns null so the workspace can fail closed without fabricating
 *     operational rows.
 *
 *   Write — submitGovernanceDecision() / exportEvidencePackage()
 *     POST /api/v1/operator/governance/decisions        (approve/return/reject)
 *     POST /api/v1/operator/governance/evidence-package (export)
 *     Both carry Idempotency-Key + X-Correlation-Id.  The server enforces the
 *     return/reject-requires-reason policy; a 422 is surfaced as a typed error
 *     so the workspace can show the reason requirement.
 *
 * Design source: canonical Package 10 (r7-20260720-package-10),
 * data-screen-label "Govern 治理稽核".
 */
import type {
  GovernanceApproval,
  GovernanceAuditRow,
  GovernanceDecisionAction,
  GovernanceDecisionRow,
} from "../governanceTypes";
import { payloadContainsSeedData } from "../operatorDataMode";
import { operatorSecurityHeaders } from "../operatorSecurityHeaders";
import {
  normalizeExternalDataIngestionEnvelope,
  normalizeExternalDataQuarantineEnvelope,
  summarizeExternalDataQuality,
  type ExternalDataIngestionSummaryItem,
  type ExternalDataQualityProviderSummary,
  type ExternalDataQuarantineSummaryItem,
} from "./governanceEnvelope";

const GOVERNANCE_API_BASE = "/api/v1/operator/governance";
const COMMENTS_API_BASE = "/api/v1/operator/comments";
const EXTERNAL_DATA_API_BASE = "/api/v1/external-data";

export const GOVERNANCE_DQ_RUNS_LIMIT = 25;
export const GOVERNANCE_DQ_QUARANTINE_LIMIT = 50;
export const GOVERNANCE_DQ_TIMEOUT_MS = 10_000;

export type CommentTargetType = "task" | "decision" | "approval";

export type DecisionCommentHistoryEntry = {
  action: "created" | "edited" | string;
  actorId: string;
  occurredAt: string;
  content?: string;
  previousContent?: string;
  idempotencyKey?: string;
};

export type DecisionComment = {
  id: string;
  tenantId: string;
  targetType: CommentTargetType;
  targetId: string;
  content: string;
  createdBy: string;
  createdAt: string;
  updatedBy?: string | null;
  updatedAt?: string | null;
  edited: boolean;
  editCount: number;
  correlationId?: string | null;
  history: DecisionCommentHistoryEntry[];
};

async function commentsFetch<T>(
  path: string,
  options: RequestInit & { correlationId?: string; roleId?: string } = {},
): Promise<{ ok: true; status: number; data: T } | { ok: false; status: number; data: null }> {
  const { correlationId, roleId, ...fetchOptions } = options;
  try {
    const res = await fetch(`${COMMENTS_API_BASE}${path}`, {
      ...fetchOptions,
      headers: {
        "Content-Type": "application/json",
        "X-Correlation-Id": correlationId ?? newCorrelationId(),
        ...operatorSecurityHeaders(roleId),
        ...(fetchOptions.headers ?? {}),
      },
    });
    if (!res.ok) return { ok: false, status: res.status, data: null };
    return { ok: true, status: res.status, data: (await res.json()) as T };
  } catch {
    return { ok: false, status: 0, data: null };
  }
}

function newCommentIdempotencyKey(): string {
  return `ik-comment-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`;
}

/** A single status-board row (Data Quality / Model / Connector / SLA / Users). */
export type GovernanceStatusRow = {
  source?: string;
  name?: string;
  version?: string;
  status: string;
  good: boolean;
  note: string;
};

/** Canonical producer reports persisted record counts, not model readiness. */
export type GovernanceRecordCount = { name: string; status: string; count: number };

/** Grouped local/legacy status panels, plus canonical repository observations. */
export type GovernanceStatusBoard = {
  dataQuality: GovernanceStatusRow[];
  models: GovernanceStatusRow[];
  connectors: GovernanceStatusRow[];
  sla: GovernanceStatusRow[];
  users: GovernanceStatusRow[];
  runbooks?: GovernanceStatusRow[];
  recordCounts?: GovernanceRecordCount[];
};

/** An evidence-package history row. */
export type GovernanceEvidencePackage = {
  id: string;
  range: string;
  mod: string;
  fmt: string;
  t: string;
  by: string;
};

/**
 * What the authenticated principal may do in Govern, as verified by the API
 * from its durable platform roles. The selected workspace persona is a view,
 * not authority; only this record may enable or label business decisions.
 */
export type GovernanceActionAuthority = {
  verified: boolean;
  systemRoles: string[];
  decide: boolean;
  exportEvidence: boolean;
};

/** Parse `actionAuthority` defensively; anything malformed confirms nothing. */
export function normalizeGovernanceActionAuthority(value: unknown): GovernanceActionAuthority | null {
  if (typeof value !== "object" || value === null) return null;
  const record = value as Record<string, unknown>;
  if (record.verified !== true) {
    return { verified: false, systemRoles: [], decide: false, exportEvidence: false };
  }
  return {
    verified: true,
    systemRoles: Array.isArray(record.systemRoles)
      ? record.systemRoles.filter((role): role is string => typeof role === "string" && role.length > 0)
      : [],
    decide: record.decide === true,
    exportEvidence: record.exportEvidence === true,
  };
}

/** The full Govern workspace snapshot returned by the API. */
export type GovernanceSnapshot = {
  approvals: GovernanceApproval[];
  decisions: GovernanceDecisionRow[];
  auditRows: GovernanceAuditRow[];
  statusBoard: GovernanceStatusBoard | GovernanceRecordCount[];
  evidencePackages: GovernanceEvidencePackage[];
  actionAuthority?: GovernanceActionAuthority | null;
  correlationId?: string;
  source?: string;
};

function newIdempotencyKey(): string {
  return `ik-govern-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`;
}

function newCorrelationId(): string {
  return `corr-web-govern-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`;
}

async function apiFetch<T>(
  path: string,
  options: RequestInit & { correlationId?: string; roleId?: string; timeoutMs?: number } = {},
): Promise<{ ok: true; status: number; data: T } | { ok: false; status: number; data: null }> {
  const { correlationId, roleId, timeoutMs, ...fetchOptions } = options;
  const controller = timeoutMs ? new AbortController() : undefined;
  const timeout = timeoutMs ? setTimeout(() => controller?.abort(), timeoutMs) : undefined;
  try {
    const res = await fetch(`${GOVERNANCE_API_BASE}${path}`, {
      ...fetchOptions,
      signal: controller?.signal ?? fetchOptions.signal,
      headers: {
        "Content-Type": "application/json",
        "X-Correlation-Id": correlationId ?? newCorrelationId(),
        ...operatorSecurityHeaders(roleId),
        ...(fetchOptions.headers ?? {}),
      },
    });
    if (!res.ok) {
      return { ok: false, status: res.status, data: null };
    }
    return { ok: true, status: res.status, data: (await res.json()) as T };
  } catch {
    return { ok: false, status: 0, data: null };
  } finally {
    if (timeout !== undefined) clearTimeout(timeout);
  }
}

/**
 * Fetch the Govern snapshot. Returns null when the API is unreachable; the
 * caller decides whether local fixture mode is explicitly permitted.
 */
export async function fetchGovernanceSnapshot(
  roleId?: string,
): Promise<GovernanceSnapshot | null> {
  const headers: Record<string, string> = {};
  if (roleId) headers["X-Operator-Role"] = roleId;
  const result = await apiFetch<{
    approvals: GovernanceApproval[];
    decisions: GovernanceDecisionRow[];
    auditRows: GovernanceAuditRow[];
    statusBoard: GovernanceStatusBoard | GovernanceRecordCount[];
    evidencePackages: GovernanceEvidencePackage[];
    actionAuthority?: unknown;
    correlation_id?: string;
    source?: string;
  }>("/snapshot", { method: "GET", headers, roleId });
  if (!result.ok || !result.data) return null;
  const data = result.data;
  return {
    approvals: data.approvals,
    decisions: data.decisions,
    auditRows: data.auditRows,
    statusBoard: data.statusBoard,
    evidencePackages: data.evidencePackages,
    actionAuthority: normalizeGovernanceActionAuthority(data.actionAuthority),
    correlationId: data.correlation_id,
    source: data.source,
  };
}

/** Typed result for a decision write. */
export type GovernanceDecisionResult =
  | { ok: true; finalDecision: string; status: string; correlationId?: string }
  | { ok: false; policyError: boolean; status: number; detail: string };

/**
 * Submit an approve / return / reject decision.  The server enforces the
 * return/reject-requires-reason policy; a 422 comes back as
 * ``{ ok: false, policyError: true }``.
 */
export async function submitGovernanceDecision(params: {
  approvalId: string;
  action: GovernanceDecisionAction;
  reason?: string;
  role?: string;
  actorName?: string;
  roleId?: string;
  idempotencyKey?: string;
}): Promise<GovernanceDecisionResult> {
  const headers: Record<string, string> = { "Idempotency-Key": params.idempotencyKey ?? newIdempotencyKey() };
  if (params.roleId) headers["X-Operator-Role"] = params.roleId;
  const result = await apiFetch<{
    approvalId: string;
    action: GovernanceDecisionAction;
    finalDecision: string;
    status: string;
    correlation_id?: string;
  }>("/decisions", {
    method: "POST",
    timeoutMs: 20_000,
    headers,
    roleId: params.roleId,
    body: JSON.stringify({
      approvalId: params.approvalId,
      action: params.action,
      reason: params.reason ?? "",
      role: params.role ?? "營運主管",
      actorName: params.actorName,
    }),
  });
  const expected = { approve: ["approved", "Approved"], return: ["returned", "Returned"], reject: ["rejected", "Rejected"] }[params.action];
  if (result.ok && result.data && result.data.approvalId === params.approvalId && result.data.action === params.action && result.data.status === expected[0] && result.data.finalDecision === expected[1]) {
    return {
      ok: true,
      finalDecision: result.data.finalDecision,
      status: result.data.status,
      correlationId: result.data.correlation_id,
    };
  }
  return {
    ok: false,
    policyError: result.status === 422,
    status: result.status,
    detail: result.status === 422 ? "退回或駁回理由需至少 10 個字" : "尚未確認決策結果，請重試相同內容以核對。",
  };
}

/** The recorded scope/range/format/actor/correlation/retention of an export. */
export type EvidencePackageRecord = {
  id: string;
  file: string;
  size: string;
  range: string;
  scope: { dateFrom: string; dateTo: string; modules: string[]; contents: string[] };
  format: string;
  actor: string;
  role: string;
  correlationId: string;
  retentionPolicy: string;
  generatedAt: string;
};

/**
 * Export an Evidence Package.  Returns the recorded package (scope, range,
 * format, actor, correlation, retention) or null on API failure.
 */
export async function exportEvidencePackage(params: {
  dateFrom: string;
  dateTo: string;
  modules: string[];
  contents: string[];
  format?: string;
  role?: string;
  actorName?: string;
  retentionPolicy?: string;
  roleId?: string;
  idempotencyKey?: string;
}): Promise<EvidencePackageRecord | null> {
  const headers: Record<string, string> = { "Idempotency-Key": params.idempotencyKey ?? newIdempotencyKey() };
  if (params.roleId) headers["X-Operator-Role"] = params.roleId;
  const result = await apiFetch<{ package: EvidencePackageRecord }>("/evidence-package", {
    method: "POST",
    timeoutMs: 20_000,
    headers,
    roleId: params.roleId,
    body: JSON.stringify({
      dateFrom: params.dateFrom,
      dateTo: params.dateTo,
      modules: params.modules,
      contents: params.contents,
      format: params.format ?? "PDF",
      role: params.role ?? "營運主管",
      actorName: params.actorName,
      retentionPolicy: params.retentionPolicy,
    }),
  });
  if (!result.ok || !result.data) return null;
  const record = result.data.package;
  const modules = params.modules.filter(Boolean);
  const contents = params.contents.filter(Boolean);
  if (!record?.id || record.scope?.dateFrom !== params.dateFrom || record.scope.dateTo !== params.dateTo || record.format !== (params.format ?? "PDF") ||
      JSON.stringify(record.scope.modules) !== JSON.stringify(modules.length ? modules : ["全模組"]) ||
      JSON.stringify(record.scope.contents) !== JSON.stringify(contents.length ? contents : ["Audit Trail", "Decision Log"])) return null;
  return record;
}

/** Fetch comments attached to one canonical task, decision, or approval. */
export async function fetchDecisionComments(params: {
  targetType: CommentTargetType;
  targetId: string;
  roleId?: string;
}): Promise<DecisionComment[] | null> {
  const query = new URLSearchParams({
    targetType: params.targetType,
    targetId: params.targetId,
  });
  const result = await commentsFetch<{ items?: DecisionComment[] }>(`?${query.toString()}`, {
    method: "GET",
    roleId: params.roleId,
  });
  return result.ok && result.data ? result.data.items ?? [] : null;
}

/** Create an attached comment; the API derives tenant and actor from auth. */
export async function createDecisionComment(params: {
  targetType: CommentTargetType;
  targetId: string;
  content: string;
  roleId?: string;
}): Promise<DecisionComment | null> {
  const result = await commentsFetch<{ comment?: DecisionComment }>("", {
    method: "POST",
    roleId: params.roleId,
    headers: { "Idempotency-Key": newCommentIdempotencyKey() },
    body: JSON.stringify({
      targetType: params.targetType,
      targetId: params.targetId,
      content: params.content,
    }),
  });
  return result.ok && result.data?.comment ? result.data.comment : null;
}

/** Edit a comment without exposing target or decision fields to the client. */
export async function editDecisionComment(params: {
  commentId: string;
  content: string;
  roleId?: string;
}): Promise<DecisionComment | null> {
  const result = await commentsFetch<{ comment?: DecisionComment }>(
    `/${encodeURIComponent(params.commentId)}`,
    {
      method: "PATCH",
      roleId: params.roleId,
      headers: { "Idempotency-Key": newCommentIdempotencyKey() },
      body: JSON.stringify({ content: params.content }),
    },
  );
  return result.ok && result.data?.comment ? result.data.comment : null;
}

export type ExternalDataQualityReadResult =
  | {
      status: "ready";
      historyComplete: boolean;
      runs: ExternalDataIngestionSummaryItem[];
      quarantine: ExternalDataQuarantineSummaryItem[];
      providers: ExternalDataQualityProviderSummary[];
    }
  | { status: "empty" | "history_limited" }
  | { status: "unauthorized"; httpStatus: 401 | 403 }
  | { status: "timeout" }
  | { status: "error"; httpStatus?: number; reason: string }
  | { status: "superseded" };

type ExternalDataEndpointResult =
  | { ok: true; payload: unknown }
  | { ok: false; kind: "unauthorized"; httpStatus: 401 | 403 }
  | { ok: false; kind: "timeout" }
  | { ok: false; kind: "superseded" }
  | { ok: false; kind: "error"; httpStatus?: number; reason: string };

async function fetchExternalDataEndpoint(
  path: string,
  options: {
    roleId?: string;
    correlationId: string;
    signal?: AbortSignal;
    timeoutMs: number;
  },
): Promise<ExternalDataEndpointResult> {
  if (options.signal?.aborted) return { ok: false, kind: "superseded" };

  const controller = new AbortController();
  let timedOut = false;
  const onParentAbort = () => controller.abort();
  options.signal?.addEventListener("abort", onParentAbort, { once: true });
  const timeout = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, options.timeoutMs);

  try {
    const response = await fetch(`${EXTERNAL_DATA_API_BASE}${path}`, {
      method: "GET",
      credentials: "same-origin",
      cache: "no-store",
      signal: controller.signal,
      headers: {
        Accept: "application/json",
        "X-Correlation-Id": options.correlationId,
        ...operatorSecurityHeaders(options.roleId),
      },
    });
    if (options.signal?.aborted) return { ok: false, kind: "superseded" };
    if (response.status === 401 || response.status === 403) {
      return { ok: false, kind: "unauthorized", httpStatus: response.status };
    }
    if (response.status === 408 || response.status === 504) {
      return { ok: false, kind: "timeout" };
    }
    if (!response.ok) {
      return {
        ok: false,
        kind: "error",
        httpStatus: response.status,
        reason: `外部來源 API 回傳 HTTP ${response.status}`,
      };
    }
    const payload: unknown = await response.json();
    if (options.signal?.aborted) return { ok: false, kind: "superseded" };
    return { ok: true, payload };
  } catch {
    if (options.signal?.aborted) return { ok: false, kind: "superseded" };
    if (timedOut) return { ok: false, kind: "timeout" };
    return { ok: false, kind: "error", reason: "外部來源 API 無法完成讀取" };
  } finally {
    clearTimeout(timeout);
    options.signal?.removeEventListener("abort", onParentAbort);
  }
}

/**
 * Read bounded, same-tenant external-data ingestion run and quarantine
 * summaries through the existing signed Next BFF and integration:VIEW route.
 */
export async function fetchExternalDataQualityReadback(options: {
  roleId?: string;
  signal?: AbortSignal;
  timeoutMs?: number;
  fixturesAllowed?: boolean;
} = {}): Promise<ExternalDataQualityReadResult> {
  const correlationId = newCorrelationId();
  const timeoutMs = options.timeoutMs ?? GOVERNANCE_DQ_TIMEOUT_MS;
  const [runsResult, quarantineResult] = await Promise.all([
    fetchExternalDataEndpoint(
      `/ingestion-runs?limit=${GOVERNANCE_DQ_RUNS_LIMIT}&summary=true`,
      { roleId: options.roleId, correlationId, signal: options.signal, timeoutMs },
    ),
    fetchExternalDataEndpoint(
      `/quarantine?limit=${GOVERNANCE_DQ_QUARANTINE_LIMIT}&summary=true`,
      { roleId: options.roleId, correlationId, signal: options.signal, timeoutMs },
    ),
  ]);

  if (options.signal?.aborted) return { status: "superseded" };

  const failures = [runsResult, quarantineResult].filter(
    (result): result is Exclude<ExternalDataEndpointResult, { ok: true; payload: unknown }> =>
      !result.ok,
  );
  if (failures.length > 0) {
    if (failures.some((failure) => failure.kind === "superseded")) {
      return { status: "superseded" };
    }
    const authFailures = failures.filter(
      (failure): failure is { ok: false; kind: "unauthorized"; httpStatus: 401 | 403 } =>
        failure.kind === "unauthorized",
    );
    if (authFailures.length > 0) {
      const httpStatus = authFailures.some((failure) => failure.httpStatus === 401) ? 401 : 403;
      return { status: "unauthorized", httpStatus };
    }
    if (failures.some((failure) => failure.kind === "timeout")) {
      return { status: "timeout" };
    }
    const firstError = failures.find(
      (failure): failure is { ok: false; kind: "error"; httpStatus?: number; reason: string } =>
        failure.kind === "error",
    );
    return {
      status: "error",
      httpStatus: firstError?.httpStatus,
      reason: firstError?.reason ?? "外部來源品質紀錄讀取失敗",
    };
  }

  const runsPayload = (runsResult as { ok: true; payload: unknown }).payload;
  const quarantinePayload = (quarantineResult as { ok: true; payload: unknown }).payload;
  if (
    !options.fixturesAllowed &&
    (payloadContainsSeedData(runsPayload) || payloadContainsSeedData(quarantinePayload))
  ) {
    return { status: "error", reason: "外部來源 API 回傳 seed、fixture 或 mock 資料" };
  }

  const runs = normalizeExternalDataIngestionEnvelope(runsPayload);
  const quarantine = normalizeExternalDataQuarantineEnvelope(quarantinePayload);
  if (runs === null || quarantine === null) {
    return { status: "error", reason: "外部來源回傳格式無法驗證" };
  }

  const historyComplete = [runsPayload, quarantinePayload].every(
    (value) => value !== null && typeof value === "object" &&
      "history_complete" in value && value.history_complete === true,
  );
  if (runs.length === 0 && quarantine.length === 0) {
    return { status: historyComplete ? "empty" : "history_limited" };
  }

  return {
    status: "ready",
    historyComplete,
    runs,
    quarantine,
    providers: summarizeExternalDataQuality(runs, quarantine),
  };
}
