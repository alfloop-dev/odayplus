/**
 * Govern workspace external-row admission — ODP-P10-CAN-001-R3C.
 *
 * The Govern workspace consumes rows from two independent producers:
 *
 *   1. `/api/v1/operator/governance/snapshot` — the governance source of truth.
 *   2. `/api/v1/operator/bootstrap` — the Operator shell envelope, which may
 *      carry governance-shaped side channels (`governanceApprovals`,
 *      `governanceDecisions`, `governanceAuditRows`).
 *
 * Neither producer is typed at runtime, and the shell envelope's own
 * `approvals` field is an alias of the Today decision cards
 * (`{ id, title, meta, status, cta, tone, target }`) rather than
 * `GovernanceApproval` rows.  Feeding those cards into the workspace made the
 * module/status badge helpers call `.toLowerCase()` on missing fields and take
 * the whole Govern route down once a delayed shell envelope landed.
 *
 * These functions are an admission gate, not a repair shop:
 *
 *   - a record that does not carry the identifying governance fields is a
 *     foreign or malformed row and is dropped;
 *   - a field that is present and usable is carried through verbatim;
 *   - a field that is absent or unusable stays absent — no module, requestor,
 *     time, risk or status value is ever invented, because a fabricated field
 *     would be indistinguishable from governance truth downstream.
 *
 * Absent fields are surfaced by the workspace as an explicit unavailable
 * marker, so a partial payload degrades visibly instead of crashing or
 * pretending to be complete.
 *
 * Owned by: ODP-P10-CAN-001-R3C
 * Composes with: apps/web/features/operator/GovernanceWorkspace.tsx,
 *                apps/web/features/operator/OperatorConsole.tsx
 */
import type {
  GovernanceApproval,
  GovernanceAuditRow,
  GovernanceDecisionRow,
  GovernanceEvidence,
  GovernanceNativeTarget,
} from "../governanceTypes";
import type {
  GovernanceEvidencePackage,
  GovernanceStatusBoard,
  GovernanceStatusRow,
} from "./governanceLoader";

function asRecord(value: unknown): Record<string, unknown> | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  return value as Record<string, unknown>;
}

/**
 * A usable text field: a string or a finite number, trimmed and non-empty.
 * Everything else (objects, arrays, booleans, null, undefined, blank strings)
 * is unusable and reported as `undefined` so the caller can drop the row or the
 * field rather than substitute a value for it.
 */
function usableText(value: unknown): string | undefined {
  if (typeof value === "string") {
    const trimmed = value.trim();
    return trimmed ? trimmed : undefined;
  }
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return undefined;
}

/** Spread helper: `{ ...field("risk", record.risk) }` keeps absent fields absent. */
function field<K extends string>(key: K, value: unknown): Partial<Record<K, string>> {
  const normalized = usableText(value);
  return normalized === undefined ? {} : ({ [key]: normalized } as Record<K, string>);
}

function asArray(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

function normalizeList<T>(value: unknown, normalize: (item: unknown) => T | null): T[] {
  return asArray(value)
    .map((item) => normalize(item))
    .filter((item): item is T => item !== null);
}

/** Evidence entries need an id and a label to be selectable and readable. */
function normalizeEvidence(value: unknown): GovernanceEvidence | null {
  const record = asRecord(value);
  if (!record) return null;
  const id = usableText(record.id);
  const label = usableText(record.label);
  if (!id || !label) return null;
  return {
    id,
    label,
    ...field("type", record.type),
    ...field("href", record.href),
    ...field("state", record.state),
  };
}

/** Only admit exact existing owner routes with their canonical row identity. */
function normalizeNativeTarget(
  value: unknown,
  row: { id: string; module: string; entityRef?: string; decisionId?: string },
): GovernanceNativeTarget | null {
  const target = asRecord(value);
  if (!target) return null;
  const entityId = typeof target.entityId === "string" ? target.entityId.trim() : "";
  if (!entityId || entityId !== row.entityRef) return null;
  if (target.workspace === "today" && target.tab === "interventions"
    && row.module === "Store Ops" && entityId === row.id
    && Object.keys(target).every((key) => ["workspace", "tab", "entityId"].includes(key))) {
    return { workspace: "today", tab: "interventions", entityId };
  }
  if (target.workspace === "network" && target.tab === "review" && row.module === "SiteScore"
    && typeof target.candidateId === "string" && target.candidateId === entityId
    && typeof target.reviewId === "string" && target.reviewId.length > 0 && target.reviewId === row.decisionId
    && Object.keys(target).every((key) => ["workspace", "tab", "entityId", "candidateId", "reviewId"].includes(key))) {
    return { workspace: "network", tab: "review", entityId, candidateId: entityId, reviewId: target.reviewId };
  }
  return null;
}

/**
 * Admit one governance approval.  A record must identify itself (`id`), state
 * which governance module owns it (`module`), name the item under review
 * (`title`) and report its approval state (`status`).  Shell decision cards
 * carry no `module`, so they are rejected here instead of being rendered as
 * governance approvals with an invented module.
 */
export function normalizeGovernanceApproval(value: unknown): GovernanceApproval | null {
  const record = asRecord(value);
  if (!record) return null;
  const id = usableText(record.id);
  const moduleId = usableText(record.module);
  const title = usableText(record.title);
  const status = usableText(record.status);
  if (!id || !moduleId || !title || !status) return null;
  const entityRef = usableText(record.entityRef);
  const decisionId = usableText(record.decisionId);
  const authority = asRecord(record.actionAuthority);

  return {
    id,
    module: moduleId,
    title,
    status,
    ...field("requestor", record.requestor),
    ...field("submittedAt", record.submittedAt),
    ...field("priority", record.priority),
    ...field("owner", record.owner),
    ...field("sla", record.sla),
    ...field("entityRef", record.entityRef),
    ...field("decisionId", record.decisionId),
    ...(Object.prototype.hasOwnProperty.call(record, "nativeTarget")
      ? { nativeTarget: normalizeNativeTarget(record.nativeTarget, { id, module: moduleId, entityRef, decisionId }) }
      : {}),
    // Preserve a server refusal independently of native-target parsing.
    ...(authority?.decide === false
      ? { actionAuthority: { decide: false as const, ...field("reason", authority.reason) } }
      : {}),
    ...field("summary", record.summary),
    ...field("systemRecommendation", record.systemRecommendation),
    ...field("risk", record.risk),
    ...field("roleNote", record.roleNote),
    ...field("reason", record.reason),
    ...(Array.isArray(record.evidence)
      ? { evidence: normalizeList(record.evidence, normalizeEvidence) }
      : {}),
  };
}

export function normalizeGovernanceApprovals(value: unknown): GovernanceApproval[] {
  return normalizeList(value, normalizeGovernanceApproval);
}

/**
 * Admit one Decision Log row.  Identity is `id` + `module` + `item`; the
 * decision content is carried through only when it is present and textual, so
 * a structured `systemRecommendation` cannot reach the render path.
 */
export function normalizeGovernanceDecisionRow(value: unknown): GovernanceDecisionRow | null {
  const record = asRecord(value);
  if (!record) return null;
  const id = usableText(record.id);
  const moduleId = usableText(record.module);
  const item = usableText(record.item);
  if (!id || !moduleId || !item) return null;

  return {
    id,
    module: moduleId,
    item,
    ...field("systemRecommendation", record.systemRecommendation),
    ...field("finalDecision", record.finalDecision),
    ...field("reason", record.reason),
    ...field("actor", record.actor),
    ...field("decidedAt", record.decidedAt),
    ...field("model", record.model),
    ...field("datasetSnapshot", record.datasetSnapshot),
    ...field("approvalId", record.approvalId),
  };
}

export function normalizeGovernanceDecisionRows(value: unknown): GovernanceDecisionRow[] {
  return normalizeList(value, normalizeGovernanceDecisionRow);
}

/**
 * Admit one Audit Trail row.  An audit entry must identify itself (`id`) and
 * say what happened (`action`).  Canonical Governance API transitions timestamp
 * with `occurredAt` and carry no category, so `timestamp` accepts that alias
 * and an absent category is left absent rather than defaulted to "system".
 */
export function normalizeGovernanceAuditRow(value: unknown): GovernanceAuditRow | null {
  const record = asRecord(value);
  if (!record) return null;
  const id = usableText(record.id);
  const action = usableText(record.action);
  if (!id || !action) return null;

  return {
    id,
    action,
    ...field("category", record.category),
    ...field("timestamp", record.timestamp ?? record.occurredAt),
    ...field("actor", record.actor),
    ...field("module", record.module),
    ...field("entityRef", record.entityRef),
    ...field("summary", record.summary),
    ...field("reason", record.reason),
    ...field("correlationId", record.correlationId),
  };
}

export function normalizeGovernanceAuditRows(value: unknown): GovernanceAuditRow[] {
  return normalizeList(value, normalizeGovernanceAuditRow);
}

/**
 * Admit one status-board row.  A row is meaningful only as a named subject with
 * a reported state, so `status`, the boolean health flag and the note must all
 * be present; a row missing any of them is dropped instead of shown as healthy
 * or unhealthy on invented evidence.
 */
function normalizeStatusRow(value: unknown): GovernanceStatusRow | null {
  const record = asRecord(value);
  if (!record) return null;
  const source = usableText(record.source);
  const name = usableText(record.name);
  const status = usableText(record.status);
  if ((!source && !name) || !status) return null;
  if (typeof record.good !== "boolean" || typeof record.note !== "string") return null;
  return {
    ...(source ? { source } : {}),
    ...(name ? { name } : {}),
    ...field("version", record.version),
    status,
    good: record.good,
    note: record.note,
  };
}

function normalizeStatusRows(value: unknown): GovernanceStatusRow[] {
  return normalizeList(value, normalizeStatusRow);
}

/**
 * Normalize the status board.  Returns null when the payload carries no usable
 * board so the workspace keeps treating it as unavailable rather than rendering
 * an invented one.
 */
export function normalizeGovernanceStatusBoard(value: unknown): GovernanceStatusBoard | null {
  if (Array.isArray(value)) {
    // This is the real canonical GovernanceService DTO. Do not turn counts
    // into healthy model/connector flags or manufacture monitoring panels.
    if (!value.every((row) => {
      const record = asRecord(row);
      return record && usableText(record.name) && usableText(record.status) &&
        typeof record.count === "number" && Number.isSafeInteger(record.count) && record.count >= 0;
    })) return null;
    return {
      dataQuality: [], models: [], connectors: [], sla: [], users: [],
      recordCounts: value.map((row) => ({ name: row.name, status: row.status, count: row.count })),
    };
  }
  const record = asRecord(value);
  if (!record) return null;
  const requiredGroups = ["dataQuality", "models", "connectors", "sla", "users"];
  if (!requiredGroups.every((key) => Array.isArray(record[key]) &&
    (record[key] as unknown[]).every((row) => normalizeStatusRow(row) !== null))) return null;
  if (record.runbooks !== undefined && (!Array.isArray(record.runbooks) ||
    !record.runbooks.every((row) => normalizeStatusRow(row) !== null))) return null;
  return {
    dataQuality: normalizeStatusRows(record.dataQuality),
    models: normalizeStatusRows(record.models),
    connectors: normalizeStatusRows(record.connectors),
    sla: normalizeStatusRows(record.sla),
    users: normalizeStatusRows(record.users),
    runbooks: normalizeStatusRows(record.runbooks),
  };
}

/**
 * Admit evidence-package history rows.  The Governance API emits the whole
 * record together (id / range / modules / format / time / actor); a partial row
 * would misdescribe what was exported, so it is dropped rather than completed.
 */
export function normalizeGovernanceEvidencePackages(value: unknown): GovernanceEvidencePackage[] {
  return normalizeList(value, (item) => {
    const record = asRecord(item);
    if (!record) return null;
    const id = usableText(record.id);
    const range = usableText(record.range);
    const mod = usableText(record.mod);
    const fmt = usableText(record.fmt);
    const t = usableText(record.t);
    const by = usableText(record.by);
    if (!id || !range || !mod || !fmt || !t || !by) return null;
    return { id, range, mod, fmt, t, by };
  });
}

// ---------------------------------------------------------------------------
// External-data Data Quality readback admission
// ---------------------------------------------------------------------------

export const VETTED_EXTERNAL_DATA_PROVIDERS: Readonly<Record<string, string>> = {
  "listing.partner_feed": "外部物件夥伴來源",
  "poi.commercial_api": "外部商圈 POI 來源",
  "geocode.primary_api": "外部地理編碼來源",
  "admin_boundary.official_dataset": "外部行政區界資料集",
  "competitor.manual_source": "外部競品人工資料源",
  store_opening_authority: "外部展店主管機關資料源",
  unregistered_source: "未核定外部來源",
};

const KNOWN_EXTERNAL_RUN_STATUSES = new Set(["SUCCEEDED", "FAILED"]);
const KNOWN_EXTERNAL_DATA_STATUSES = new Set(["FRESH", "STALE", "BLOCKED"]);

export const KNOWN_EXTERNAL_REFUSAL_REASON_LABELS: Readonly<Record<string, string>> = {
  provider_allowlist_required: "缺少正式環境來源白名單",
  provider_not_selected: "來源未列入此環境白名單",
  provider_not_registered: "來源未登錄於外部來源清冊",
  provider_not_schedulable: "來源不支援排程抓取",
  provider_factory_missing: "來源執行器未註冊",
  provider_mode_disabled: "已停用外部來源抓取",
  live_mode_required: "正式環境需啟用真實來源模式",
  missing_endpoint: "缺少來源端點設定",
  missing_credential: "缺少來源存取憑證",
  circuit_open: "來源熔斷保護開啟中",
  rate_limited: "來源請求超過限流",
  unauthorized: "外部來源驗證遭拒",
  timeout: "外部來源讀取逾時",
  server_error: "外部來源伺服器錯誤",
  provider_server_error: "外部來源伺服器錯誤",
  provider_failure: "外部來源抓取失敗",
  redirect_rejected: "來源重新導向遭拒",
  http_error: "外部來源 HTTP 錯誤",
  transport_error: "外部來源傳輸失敗",
  stale: "來源資料超過新鮮度時限",
  blocked: "來源匯入已阻擋",
};

export const KNOWN_EXTERNAL_QUARANTINE_REASON_LABELS: Readonly<Record<string, string>> = {
  missing_required_field: "缺少必填欄位",
  schema_mismatch: "資料結構不符合契約",
  schema_violation: "違反資料契約規範",
  invalid_time: "時間欄位格式無效",
  invalid_amount: "金額或數值無效",
  duplicate_idempotency_key: "重複冪等鍵",
};

export type ExternalDataIngestionSummaryItem = {
  providerId: string;
  status: "SUCCEEDED" | "FAILED";
  dataStatus: "FRESH" | "STALE" | "BLOCKED";
  completedAt: string;
  ingestedAt?: string;
  providerObservedAt?: string;
  acceptedCount: number;
  quarantinedCount: number;
  totalCount: number;
  reasonCodes: string[];
  quarantineReasonCodes: string[];
  hasUnrecognizedReason: boolean;
};

export type ExternalDataQuarantineSummaryItem = {
  providerId: string;
  recordedAt?: string;
  quarantineReasons: string[];
  hasUnrecognizedReason: boolean;
};

export type ExternalDataQualityOutcomeKind =
  | "source_refused_no_quarantine"
  | "row_quarantined"
  | "stale"
  | "healthy";

export type ExternalDataQualityProviderSummary = {
  providerId: string;
  outcome: ExternalDataQualityOutcomeKind;
  status: "SUCCEEDED" | "FAILED";
  dataStatus: "FRESH" | "STALE" | "BLOCKED";
  latestTime: string;
  runCount: number;
  refusedRunCount: number;
  acceptedCount: number;
  quarantinedCount: number;
  totalCount: number;
  quarantineRecordCount: number;
  refusalReasonCodes: string[];
  quarantineReasonCodes: string[];
  hasUnrecognizedReason: boolean;
};

function nonNegativeInteger(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : null;
}

function awareIsoTimestamp(value: unknown): string | undefined {
  if (typeof value !== "string") return undefined;
  const trimmed = value.trim();
  const match =
    /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.exec(
      trimmed,
    );
  if (!match || !Number.isFinite(Date.parse(trimmed))) return undefined;
  const [, year, month, day, hour, minute, second] = match.map(Number);
  if (
    year <= 0 ||
    month <= 0 ||
    month > 12 ||
    day <= 0 ||
    day > new Date(Date.UTC(year, month, 0)).getUTCDate() ||
    hour >= 24 ||
    minute >= 60 ||
    second >= 60
  ) {
    return undefined;
  }
  return trimmed;
}

function filterVettedCodes(
  rawValues: unknown[],
  allowlist: Readonly<Record<string, string>>,
): { codes: string[]; hasUnrecognized: boolean } {
  const codes: string[] = [];
  let hasUnrecognized = false;
  for (const raw of rawValues) {
    if (typeof raw !== "string") continue;
    const normalized = raw.trim().toLowerCase();
    if (!normalized) continue;
    if (Object.prototype.hasOwnProperty.call(allowlist, normalized)) {
      if (!codes.includes(normalized)) codes.push(normalized);
    } else {
      hasUnrecognized = true;
    }
  }
  return { codes, hasUnrecognized };
}

export function externalDataProviderLabel(providerId: string): string {
  return VETTED_EXTERNAL_DATA_PROVIDERS[providerId] ?? VETTED_EXTERNAL_DATA_PROVIDERS.unregistered_source;
}

export function externalDataReasonLabel(code: string): string {
  return (
    KNOWN_EXTERNAL_REFUSAL_REASON_LABELS[code] ??
    KNOWN_EXTERNAL_QUARANTINE_REASON_LABELS[code] ??
    "未列入已知原因碼"
  );
}

/**
 * Admit one external-data ingestion run summary item. Only vetted sources,
 * timestamps, counts, statuses, and known reason codes cross this boundary;
 * free-text messages, sensitive fields, source record IDs, storage paths, and
 * lineage are never admitted into Governance UI state.
 */
function normalizeExternalDataIngestionItem(value: unknown): ExternalDataIngestionSummaryItem | null {
  const record = asRecord(value);
  if (!record) return null;

  const rawProviderId = usableText(record.provider_id);
  const rawStatus = usableText(record.status)?.toUpperCase();
  const rawDataStatus = usableText(record.data_status)?.toUpperCase();
  if (
    !rawProviderId ||
    !rawStatus ||
    !KNOWN_EXTERNAL_RUN_STATUSES.has(rawStatus) ||
    !rawDataStatus ||
    !KNOWN_EXTERNAL_DATA_STATUSES.has(rawDataStatus)
  ) {
    return null;
  }

  const completedAt = awareIsoTimestamp(record.completed_at) ?? awareIsoTimestamp(record.ingested_at);
  if (!completedAt) return null;
  const ingestedAt =
    record.ingested_at === null || record.ingested_at === undefined
      ? undefined
      : awareIsoTimestamp(record.ingested_at);
  if (record.ingested_at !== null && record.ingested_at !== undefined && !ingestedAt) return null;
  const providerObservedAt =
    record.provider_observed_at === null || record.provider_observed_at === undefined
      ? undefined
      : awareIsoTimestamp(record.provider_observed_at);
  if (
    record.provider_observed_at !== null &&
    record.provider_observed_at !== undefined &&
    !providerObservedAt
  ) {
    return null;
  }

  const acceptedCount = nonNegativeInteger(record.accepted_count);
  const quarantinedCount = nonNegativeInteger(record.quarantined_count);
  const totalCount = nonNegativeInteger(record.total_count);
  if (acceptedCount === null || quarantinedCount === null || totalCount === null) return null;

  const rawRunReasons: unknown[] = [];
  if (Array.isArray(record.reason_codes)) rawRunReasons.push(...record.reason_codes);
  if (Array.isArray(record.alerts)) {
    for (const alert of record.alerts) {
      const alertRec = asRecord(alert);
      if (alertRec?.reason_code !== undefined) rawRunReasons.push(alertRec.reason_code);
    }
  }
  const freshnessRec = asRecord(record.freshness);
  if (Array.isArray(freshnessRec?.quality_flags)) {
    for (const flag of freshnessRec.quality_flags) {
      if (typeof flag === "string" && flag.trim().toLowerCase() === "blocked" && rawRunReasons.length > 0) {
        continue;
      }
      rawRunReasons.push(flag);
    }
  }

  const rawQuarantineReasons: unknown[] = [];
  if (Array.isArray(record.quarantine_reason_codes)) {
    rawQuarantineReasons.push(...record.quarantine_reason_codes);
  }
  if (Array.isArray(record.quarantine)) {
    for (const q of record.quarantine) {
      const qRec = asRecord(q);
      if (Array.isArray(qRec?.quarantine_reasons)) {
        rawQuarantineReasons.push(...qRec.quarantine_reasons);
      }
    }
  }

  const vettedRun = filterVettedCodes(rawRunReasons, KNOWN_EXTERNAL_REFUSAL_REASON_LABELS);
  const vettedQuarantine = filterVettedCodes(
    rawQuarantineReasons,
    KNOWN_EXTERNAL_QUARANTINE_REASON_LABELS,
  );

  let providerId: string;
  if (Object.prototype.hasOwnProperty.call(VETTED_EXTERNAL_DATA_PROVIDERS, rawProviderId)) {
    providerId = rawProviderId;
  } else if (vettedRun.codes.includes("provider_not_registered")) {
    providerId = "unregistered_source";
  } else {
    return null;
  }

  return {
    providerId,
    status: rawStatus as "SUCCEEDED" | "FAILED",
    dataStatus: rawDataStatus as "FRESH" | "STALE" | "BLOCKED",
    completedAt,
    ...(ingestedAt ? { ingestedAt } : {}),
    ...(providerObservedAt ? { providerObservedAt } : {}),
    acceptedCount,
    quarantinedCount,
    totalCount,
    reasonCodes: vettedRun.codes,
    quarantineReasonCodes: vettedQuarantine.codes,
    hasUnrecognizedReason:
      record.has_unrecognized_reason === true ||
      vettedRun.hasUnrecognized ||
      vettedQuarantine.hasUnrecognized,
  };
}

export function normalizeExternalDataIngestionEnvelope(
  value: unknown,
): ExternalDataIngestionSummaryItem[] | null {
  const record = asRecord(value);
  if (!record || !Array.isArray(record.items)) return null;
  const count = nonNegativeInteger(record.count);
  if (count === null || count !== record.items.length) return null;
  const admitted: ExternalDataIngestionSummaryItem[] = [];
  for (const item of record.items) {
    const normalized = normalizeExternalDataIngestionItem(item);
    if (!normalized) return null;
    admitted.push(normalized);
  }
  return admitted;
}

function normalizeExternalDataQuarantineItem(
  value: unknown,
): ExternalDataQuarantineSummaryItem | null {
  const record = asRecord(value);
  if (!record) return null;
  const rawProviderId = usableText(record.provider_id);
  if (
    !rawProviderId ||
    !Object.prototype.hasOwnProperty.call(VETTED_EXTERNAL_DATA_PROVIDERS, rawProviderId)
  ) {
    return null;
  }
  if (!Array.isArray(record.quarantine_reasons)) return null;
  const recordedAt =
    record.recorded_at === null || record.recorded_at === undefined
      ? undefined
      : awareIsoTimestamp(record.recorded_at);
  if (record.recorded_at !== null && record.recorded_at !== undefined && !recordedAt) return null;
  const vetted = filterVettedCodes(
    record.quarantine_reasons,
    KNOWN_EXTERNAL_QUARANTINE_REASON_LABELS,
  );
  return {
    providerId: rawProviderId,
    ...(recordedAt ? { recordedAt } : {}),
    quarantineReasons: vetted.codes,
    hasUnrecognizedReason: record.has_unrecognized_reason === true || vetted.hasUnrecognized,
  };
}

export function normalizeExternalDataQuarantineEnvelope(
  value: unknown,
): ExternalDataQuarantineSummaryItem[] | null {
  const record = asRecord(value);
  if (!record || !Array.isArray(record.items)) return null;
  const count = nonNegativeInteger(record.count);
  if (count === null || count !== record.items.length) return null;
  const admitted: ExternalDataQuarantineSummaryItem[] = [];
  for (const item of record.items) {
    const normalized = normalizeExternalDataQuarantineItem(item);
    if (!normalized) return null;
    admitted.push(normalized);
  }
  return admitted;
}

const OUTCOME_SEVERITY: Record<ExternalDataQualityOutcomeKind, number> = {
  source_refused_no_quarantine: 0,
  row_quarantined: 1,
  stale: 2,
  healthy: 3,
};

/**
 * Fold same-tenant ingestion-run summaries and quarantine summaries into one
 * minimal per-provider Data Quality view that cleanly separates source refusal
 * without quarantined rows from real row-level quarantine.
 */
export function summarizeExternalDataQuality(
  runs: ExternalDataIngestionSummaryItem[],
  quarantine: ExternalDataQuarantineSummaryItem[],
): ExternalDataQualityProviderSummary[] {
  const runsByProvider = new Map<string, ExternalDataIngestionSummaryItem[]>();
  const quarantineByProvider = new Map<string, ExternalDataQuarantineSummaryItem[]>();
  const providerIds = new Set<string>();

  for (const run of runs) {
    providerIds.add(run.providerId);
    const list = runsByProvider.get(run.providerId) ?? [];
    list.push(run);
    runsByProvider.set(run.providerId, list);
  }
  for (const row of quarantine) {
    providerIds.add(row.providerId);
    const list = quarantineByProvider.get(row.providerId) ?? [];
    list.push(row);
    quarantineByProvider.set(row.providerId, list);
  }

  const summaries: ExternalDataQualityProviderSummary[] = [];
  for (const providerId of providerIds) {
    const providerRuns = runsByProvider.get(providerId) ?? [];
    const providerQuarantine = quarantineByProvider.get(providerId) ?? [];

    let latestRun: ExternalDataIngestionSummaryItem | null = null;
    let latestRunTs = Number.NEGATIVE_INFINITY;
    let refusedRunCount = 0;
    const refusalReasonCodes: string[] = [];
    const quarantineReasonCodes: string[] = [];
    let hasUnrecognizedReason = false;

    for (const run of providerRuns) {
      const ts = Date.parse(run.completedAt);
      if (ts >= latestRunTs) {
        latestRunTs = ts;
        latestRun = run;
      }
      if (run.status === "FAILED" || run.dataStatus === "BLOCKED") {
        refusedRunCount += 1;
      }
      for (const code of run.reasonCodes) {
        if (!refusalReasonCodes.includes(code)) refusalReasonCodes.push(code);
      }
      for (const code of run.quarantineReasonCodes) {
        if (!quarantineReasonCodes.includes(code)) quarantineReasonCodes.push(code);
      }
      if (run.hasUnrecognizedReason) hasUnrecognizedReason = true;
    }

    let latestQuarantineTime = "";
    let latestQuarantineTs = Number.NEGATIVE_INFINITY;
    for (const row of providerQuarantine) {
      if (row.recordedAt) {
        const ts = Date.parse(row.recordedAt);
        if (ts >= latestQuarantineTs) {
          latestQuarantineTs = ts;
          latestQuarantineTime = row.recordedAt;
        }
      }
      for (const code of row.quarantineReasons) {
        if (!quarantineReasonCodes.includes(code)) quarantineReasonCodes.push(code);
      }
      if (row.hasUnrecognizedReason) hasUnrecognizedReason = true;
    }

    const quarantineRecordCount = providerQuarantine.length;
    if (latestRun) {
      let outcome: ExternalDataQualityOutcomeKind;
      if (latestRun.quarantinedCount > 0) {
        outcome = "row_quarantined";
      } else if (latestRun.status === "FAILED" || latestRun.dataStatus === "BLOCKED") {
        outcome = "source_refused_no_quarantine";
      } else if (quarantineRecordCount > 0) {
        outcome = "row_quarantined";
      } else if (latestRun.dataStatus === "STALE") {
        outcome = "stale";
      } else {
        outcome = "healthy";
      }

      summaries.push({
        providerId,
        outcome,
        status: latestRun.status,
        dataStatus: latestRun.dataStatus,
        latestTime: latestRun.completedAt,
        runCount: providerRuns.length,
        refusedRunCount,
        acceptedCount: latestRun.acceptedCount,
        quarantinedCount: latestRun.quarantinedCount,
        totalCount: latestRun.totalCount,
        quarantineRecordCount,
        refusalReasonCodes,
        quarantineReasonCodes,
        hasUnrecognizedReason,
      });
    } else {
      summaries.push({
        providerId,
        outcome: "row_quarantined",
        status: "SUCCEEDED",
        dataStatus: "FRESH",
        latestTime: latestQuarantineTime || "未提供",
        runCount: 0,
        refusedRunCount: 0,
        acceptedCount: 0,
        quarantinedCount: quarantineRecordCount,
        totalCount: quarantineRecordCount,
        quarantineRecordCount,
        refusalReasonCodes,
        quarantineReasonCodes,
        hasUnrecognizedReason,
      });
    }
  }

  return summaries.sort((left, right) => {
    const severityDelta = OUTCOME_SEVERITY[left.outcome] - OUTCOME_SEVERITY[right.outcome];
    if (severityDelta !== 0) return severityDelta;
    const leftTs = Date.parse(left.latestTime);
    const rightTs = Date.parse(right.latestTime);
    if (Number.isFinite(leftTs) && Number.isFinite(rightTs) && leftTs !== rightTs) {
      return rightTs - leftTs;
    }
    return left.providerId.localeCompare(right.providerId);
  });
}
