"use client";

import { CSSProperties, useState, useMemo, useEffect } from "react";
import { ISSUE_FIXTURES, EVIDENCE_FIXTURES, AUDIT_EVENT_FIXTURES, STORE_FIXTURES } from "./fixtures";
import { operatorSecurityHeaders } from "./operatorSecurityHeaders";
import type { OperatorRoleId as NavigationOperatorRoleId } from "./navigation";
import { nativeStoreLabels } from "./storeOpsNativeSummary";
import { StoreOpsForecastQuality, StoreOpsForecastView, useStoreOpsForecastRead } from "./StoreOpsForecastSection";
import { recordedAlertAtRun, recordedRecommendationAtAlert, savedForecastActionLabel, operationalDimensionSpec, type ForecastReadGuardFactory } from "./storeOpsForecastClient";
import { OperatorDataUnavailableGate } from "./OperatorDataUnavailableGate";
import {
  isSeedDataSource,
  operatorFixturesAllowed,
  payloadContainsSeedData,
  toUnavailableOperatorStatus,
  type OperatorDataAvailability,
} from "./operatorDataMode";
import styles from "./designAligned.module.css";
import { ISSUE_STATUSES, STORE_OPS_LIGHT_DIMENSIONS } from "./types";
import type { AuditEvent, EvidenceItem, Issue, Severity, Store, StoreLightStatus, OperatorRoleId, StoreHealthAvailability, StoreHealthSlotAvailability, StoreOpsHealthAvailability, StoreOpsLightDimension } from "./types";
import { STORE_OPS_REFRESH_EVENT, type StoreOpsWorkflowDialogType } from "./storeOpsWorkflowTypes";
import {
  filterStoreOpsIssues,
  getIssueEvidence,
  getAiRecommendation,
  getPrimaryActionLabel,
  getSecondaryActionLabels,
  getLocalAuditEvents,
  formatCompactDateTime,
  formatIssueHeroMeta,
  formatSla,
  formatSlaDeadline,
  getStatusLabel,
  getSeverityLabel,
  getSeverityTone,
  getStatusTone,
  getSourceLabel,
  getSourceTone,
} from "./storeOpsViewModel";

type DesignTodayWorkspaceProps = {
  onQueueSelect: (workspaceId: "store" | "growth" | "network" | "govern") => void;
  kpis?: any[];
  todayRows?: any[];
  decisions?: any[];
  riskStores?: any[];
  auditFeed?: any[];
};

type DesignStoreOpsWorkspaceProps = {
  activeRoleId?: NavigationOperatorRoleId;
  forecastScopeKey?: string;
  createAuthenticatedReadGuard?: ForecastReadGuardFactory;
  initialIssueId?: string;
  initialTabId?: string;
  onOpenWorkflow: (dialog: StoreOpsWorkflowDialogType, issue: Issue) => void;
  issues?: Issue[];
};

type StoreOpsLightFilter = {
  dimension: StoreOpsLightDimension;
  status: StoreLightStatus;
};

type StoreOpsLightSummary = {
  dimension: StoreOpsLightDimension;
  label: string;
  counts: Record<StoreLightStatus, number>;
  issueCounts: Record<StoreLightStatus, number>;
  unavailableCount?: number;
};

type StoreOpsFullLightStatus = "red" | "orange" | "yellow" | "green";
type StoreOpsQuickFilterKey = "red" | "orange" | "equipment" | "voice" | "revenue" | "cost";
type StoreOpsStatusGroup = "all" | "open" | "active" | "observation" | "done";

type StoreOpsApiState = {
  stores: Store[];
  issues: Issue[];
  evidence: EvidenceItem[];
  auditEvents: AuditEvent[];
  fourLightSummary: StoreOpsLightSummary[];
  healthAvailability?: StoreOpsHealthAvailability;
  /** Server-derived upstream command view per issue id; kept beside the issue rows. */
  commandLedger?: unknown;
  count: number;
  source?: string;
};

function cameraPurposeTimestamp(value: unknown): { milliseconds: number; fraction: string } | null {
  if (typeof value !== "string") return null;
  const parts = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(?:Z|[+-]\d{2}:\d{2})$/.exec(value);
  if (!parts) return null;
  const [, year, month, day, hour, minute, second] = parts.map(Number);
  if (year < 1 || month < 1 || month > 12 || day < 1
    || day > new Date(Date.UTC(year, month, 0)).getUTCDate()
    || hour > 23 || minute > 59 || second > 59) return null;
  const timestamp = Date.parse(value);
  return Number.isFinite(timestamp) ? { milliseconds: timestamp, fraction: parts[7] ?? "" } : null;
}

export function hasRecordedCameraPurpose(
  evidence: EvidenceItem | undefined,
  issue: Issue,
  auditEvents: AuditEvent[],
): boolean {
  const nonempty = (value: unknown): value is string =>
    typeof value === "string" && value.trim().length > 0;
  if (!evidence || !issue || evidence.kind !== "camera" || evidence.lockedReason
    || !nonempty(issue.id) || !nonempty(evidence.id) || !nonempty(evidence.issueId)
    || evidence.issueId !== issue.id || !Array.isArray(issue.evidenceIds)
    || !issue.evidenceIds.includes(evidence.id)) return false;
  if (!nonempty(evidence.purpose) || !nonempty(evidence.cameraLocation)
    || !nonempty(evidence.timeWindow) || !Number.isInteger(evidence.retentionHours)
    || evidence.retentionHours! < 1 || evidence.retentionHours! > 72) return false;
  const unlockedAt = cameraPurposeTimestamp(evidence.unlockedAt);
  if (unlockedAt === null) return false;

  return auditEvents.some((event) => {
    const metadata = event.metadata;
    const occurredAt = cameraPurposeTimestamp(event.occurredAt);
    const precision = Math.max(occurredAt?.fraction.length ?? 0, unlockedAt.fraction.length);
    const recordedAfterUnlock = occurredAt !== null
      && (occurredAt.milliseconds > unlockedAt.milliseconds
        || occurredAt.milliseconds === unlockedAt.milliseconds
          && occurredAt.fraction.padEnd(precision, "0") >= unlockedAt.fraction.padEnd(precision, "0"));
    return nonempty(event.id) && event.category === "evidence"
      && event.action === "evidence.camera_purpose.recorded"
      && event.targetType === "issue" && event.targetId === issue.id
      && recordedAfterUnlock
      && metadata !== null && typeof metadata === "object" && !Array.isArray(metadata)
      && metadata.issueId === issue.id && metadata.evidenceId === evidence.id
      && metadata.purpose === evidence.purpose
      && metadata.cameraLocation === evidence.cameraLocation
      && metadata.timeWindow === evidence.timeWindow
      && metadata.retentionHours === evidence.retentionHours;
  });
}

// This proves only a saved purpose record. A current media-content owner is
// not connected here; neither this record nor retentionHours grants access.
function hasCameraPurposeRecord(
  evidence: EvidenceItem | undefined,
  issue: Issue,
  auditEvents: AuditEvent[],
): boolean {
  if (!evidence) return false;
  return hasRecordedCameraPurpose({
    ...evidence,
    lockedReason: undefined,
    unlockedAt: evidence.purposeRecordedAt ?? evidence.unlockedAt,
  }, issue, auditEvents);
}

const EMPTY_STORE_OPS_ISSUE: Issue = {
  id: "",
  title: "",
  storeId: "",
  storeName: "",
  status: "new",
  severity: "low",
  source: "multiSignal",
  ownerRoleId: "opsLead",
  ownerName: "",
  slaDueAt: "",
  createdAt: "",
  updatedAt: "",
  evidenceIds: [],
  summary: "",
};

export function inspectStoreOpsApiPayload(
  payload: unknown,
): Extract<OperatorDataAvailability, "ready" | "seed" | "empty"> {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) return "empty";
  const record = payload as Record<string, unknown>;
  if (payloadContainsSeedData(payload) || isSeedDataSource(record.source)) return "seed";

  const issues = Array.isArray(record.issues) ? record.issues : null;
  const stores = Array.isArray(record.stores) ? record.stores : null;
  const evidence = Array.isArray(record.evidence) ? record.evidence : null;
  const auditEvents = Array.isArray(record.auditEvents) ? record.auditEvents : null;

  if (
    !issues ||
    !stores ||
    !evidence ||
    !auditEvents ||
    stores.length === 0
  ) {
    return "empty";
  }
  return "ready";
}

type StoreOpsCommandStatus = "requested" | "awaiting_approval" | "succeeded" | "failed" | "rejected" | "timeout" | "unknown";
type StoreOpsCommandEntry = {
  commandId: string;
  actionType: string;
  requestedAt: string;
  resultDeadlineAt: string;
  status: StoreOpsCommandStatus;
  executionConfirmed: boolean;
  timeoutSource: "reply_window_elapsed" | "upstream_reported" | null;
  latestResult: { reportedAt: string; upstreamReference: string | null; receivedAfterDeadline: boolean; attachments: { id: string; contentSha256: string }[] } | null;
};

/** Server-derived command view; only an upstream ``succeeded`` reply confirms execution. */
const STORE_OPS_COMMAND_STATUS_LABELS: Record<StoreOpsCommandStatus, string> = {
  requested: "已發出命令，等待上游回覆（尚未確認執行）",
  awaiting_approval: "待核准，尚未送往上游",
  succeeded: "上游回報執行成功",
  failed: "上游回報執行失敗",
  rejected: "上游拒絕執行",
  timeout: "逾時未獲回覆（未確認執行）",
  unknown: "上游結果未知（未確認執行）",
};

const STORE_OPS_COMMAND_ACTION_LABELS: Record<string, string> = {
  iotRestart: "IoT 重啟",
  remoteRestart: "遠端重啟",
  customerCallback: "客服回電",
};

function storeOpsCommandEntries(ledger: unknown, issueId: string): StoreOpsCommandEntry[] | null {
  if (ledger === undefined) return [];
  if (!ledger || typeof ledger !== "object" || Array.isArray(ledger)) return null;
  if (!Object.hasOwn(ledger, issueId)) return [];
  const commands: unknown = (ledger as Record<string, unknown>)[issueId];
  if (!Array.isArray(commands)) return null;
  const valid = commands.every((entry) => !!entry && typeof entry === "object"
    && typeof entry.commandId === "string" && typeof entry.actionType === "string"
    && typeof entry.status === "string" && Object.hasOwn(STORE_OPS_COMMAND_STATUS_LABELS, entry.status)
    && entry.executionConfirmed === (entry.status === "succeeded"));
  return valid ? commands as StoreOpsCommandEntry[] : null;
}

function StoreOpsCommandLedger({ issueId, ledger }: { issueId: string; ledger: unknown }) {
  const entries = storeOpsCommandEntries(ledger, issueId);
  if (entries === null) return <div className={styles.nextStep} data-testid="store-ops-command-ledger" role="status">命令與上游結果資料無法核對，未顯示執行狀態。</div>;
  if (entries.length === 0) return null;
  return (
    <div className={styles.nextStep} data-testid="store-ops-command-ledger">
      <strong>命令與上游結果</strong>
      <ul>
        {entries.map((entry) => (
          <li data-command-status={entry.status} data-execution-confirmed={entry.executionConfirmed} key={entry.commandId}>
            {STORE_OPS_COMMAND_ACTION_LABELS[entry.actionType] ?? entry.actionType}：{STORE_OPS_COMMAND_STATUS_LABELS[entry.status]}
            {entry.status === "timeout" && entry.timeoutSource === "reply_window_elapsed" ? `（回覆期限 ${entry.resultDeadlineAt} 已過）` : null}
            {entry.latestResult?.receivedAfterDeadline ? "（逾期後才收到回覆）" : null}
            {entry.latestResult?.upstreamReference ? `；上游參考 ${entry.latestResult.upstreamReference}` : null}
            {entry.latestResult?.attachments.length ? `；附件 ${entry.latestResult.attachments.map((ref) => `${ref.id}（SHA-256 ${ref.contentSha256.slice(0, 12)}…）`).join("、")}` : null}
          </li>
        ))}
      </ul>
      <small>結果經營運 API 回填；外部 IoT／客服系統的實際串接未在此驗證。</small>
    </div>
  );
}

function hasStoreOpsRenderData(payload: unknown): payload is StoreOpsApiState {
  const object = (value: unknown): value is Record<string, unknown> =>
    value !== null && typeof value === "object" && !Array.isArray(value);
  const strings = (row: Record<string, unknown>, fields: string[]) =>
    fields.every((field) => typeof row[field] === "string");
  const text = (value: unknown) => value == null || typeof value === "string";
  const finite = (value: unknown) => typeof value === "number" && Number.isFinite(value);
  if (!object(payload)) return false;
  const { issues, stores, evidence, auditEvents } = payload;
  if (!Array.isArray(issues) || !Array.isArray(stores)
    || !Array.isArray(evidence) || !Array.isArray(auditEvents)) return false;

  return issues.every((row) => object(row)
    && strings(row, ["id", "title", "storeId", "storeName", "status", "severity", "source",
      "ownerRoleId", "ownerName", "slaDueAt", "createdAt", "updatedAt", "summary"])
    && (ISSUE_STATUSES as readonly string[]).includes(String(row.status))
    && ["low", "medium", "high", "critical"].includes(String(row.severity))
    && ["googleReview", "csCase", "camera", "iot", "payment", "forecastOps", "cleaning", "multiSignal"].includes(String(row.source))
    && Array.isArray(row.evidenceIds) && row.evidenceIds.every((id) => typeof id === "string")
    && (row.outcomeMetrics == null || Array.isArray(row.outcomeMetrics)
      && row.outcomeMetrics.every((metric) => object(metric) && strings(metric, ["label", "before", "after"]))))
    && stores.every((row) => object(row)
      && strings(row, ["id", "name", "district", "city", "manager"])
      && (row.riskScore === null || finite(row.riskScore)) && object(row.lights)
      && ["demand", "operations", "staffing", "margin"].every((dimension) =>
        (row.lights as Record<string, unknown>)[dimension] === null
        || typeof (row.lights as Record<string, unknown>)[dimension] === "string"
        && ["green", "yellow", "red"].includes((row.lights as Record<string, string>)[dimension])))
    && evidence.every((row) => object(row)
      && strings(row, ["id", "issueId", "kind", "sourceLabel", "occurredAt", "polarity"])
      && ["googleReview", "csCase", "camera", "iot", "payment", "forecastOps", "cleaning"].includes(String(row.kind))
      && ["supporting", "contrary", "neutral"].includes(String(row.polarity))
      && text(row.title) && text(row.summary) && text(row.lockedReason)
      && (row.confidence == null || finite(row.confidence)
        && Number(row.confidence) >= 0 && Number(row.confidence) <= 1)
      && (row.paymentTrend == null || object(row.paymentTrend)
        && finite(row.paymentTrend.failureRate) && finite(row.paymentTrend.baselineDeltaPp)
        && (row.paymentTrend.baselineRelativeValue == null || finite(row.paymentTrend.baselineRelativeValue))
        && Array.isArray(row.paymentTrend.relativeValues) && row.paymentTrend.relativeValues.every(finite)))
    && auditEvents.every((row) => object(row)
      && strings(row, ["id", "occurredAt", "actorRoleId", "actorName", "category", "action",
        "targetType", "targetId", "message"]));
}

const storeHealthDimensions = STORE_OPS_LIGHT_DIMENSIONS;
const storeHealthDimensionLabels: Record<StoreOpsLightDimension, string> = {
  demand: "需求",
  operations: "設備",
  staffing: "清潔",
  margin: "利潤",
};

function preserveSlotMetadata(slot: unknown): Partial<StoreHealthSlotAvailability> {
  if (!slot || typeof slot !== "object" || Array.isArray(slot)) return {};
  const row = slot as Record<string, unknown>;
  const meta: Partial<StoreHealthSlotAvailability> = {};
  const spec = operationalDimensionSpec(row.dimension);
  if (spec) meta.dimension = spec.key;
  if (typeof row.label === "string" && row.label.trim()) meta.label = row.label;
  if (typeof row.unit === "string" && row.unit.trim()) meta.unit = row.unit;
  if (typeof row.window === "string" && row.window.trim()) meta.window = row.window;
  return meta;
}

function issueForecastLightDimension(candidate: Issue): StoreOpsLightDimension | null {
  if (candidate.source !== "forecastOps") return null;
  const ref = candidate.sourceRef;
  if (!ref || typeof ref !== "object") return null;
  if (ref.lightDimension && (STORE_OPS_LIGHT_DIMENSIONS as readonly string[]).includes(ref.lightDimension)) {
    return ref.lightDimension;
  }
  const spec = operationalDimensionSpec(ref.dimension);
  return spec ? spec.lightDimension : null;
}

type IssueQuickCategory = "equipment" | "voice" | "revenue" | "cost";

function classifyIssueQuickCategory(
  candidate: Issue,
  activeEvidence: EvidenceItem[],
): IssueQuickCategory | null {
  if (candidate.source === "forecastOps") {
    const forecastDim = issueForecastLightDimension(candidate);
    if (forecastDim === "operations") return "equipment";
    if (forecastDim === "staffing") return "voice";
    if (forecastDim === "margin") return "cost";
    return "revenue";
  }
  if (candidate.source === "iot") return "equipment";
  if (
    candidate.source === "googleReview" ||
    candidate.source === "csCase" ||
    candidate.source === "camera" ||
    candidate.source === "cleaning"
  ) {
    return "voice";
  }
  if (candidate.source === "payment") return "revenue";
  const kinds = new Set(
    activeEvidence
      .filter((item) => item.issueId === candidate.id)
      .map((item) => item.kind),
  );
  if (kinds.has("iot")) return "equipment";
  if (kinds.has("googleReview") || kinds.has("csCase")) return "voice";
  if (kinds.has("payment") || kinds.has("forecastOps")) return "revenue";
  return null;
}

function hasAvailableHealthSlot(value: unknown): value is StoreHealthSlotAvailability {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const slot = value as Record<string, unknown>;
  return slot.state === "available" && typeof slot.source === "string" && !!slot.source.trim()
    && (slot.reasonCode == null || typeof slot.reasonCode === "string")
    && (slot.message == null || typeof slot.message === "string")
    && (slot.recordIds === undefined || Array.isArray(slot.recordIds)
      && slot.recordIds.every((id) => typeof id === "string" && !!id.trim()));
}

function completeStoreHealth(store: Store): boolean {
  return storeHealthDimensions.every((dimension) => store.lights[dimension] !== null)
    && typeof store.riskScore === "number" && Number.isFinite(store.riskScore)
    && (!store.healthAvailability || store.healthAvailability.complete);
}

function storeHealthCoverage(stores: Store[]): StoreOpsHealthAvailability {
  const coveredCount = stores.filter(completeStoreHealth).length;
  const warningCount = stores.filter((store) => {
    const status = classifyStoreLight(store);
    return status !== null && status !== "green";
  }).length;
  const anyKnown = stores.some((store) => storeHealthDimensions.some((dimension) => store.lights[dimension] !== null)
    || store.riskScore !== null);
  return {
    state: coveredCount === stores.length ? "available" : anyKnown ? "degraded" : "unavailable",
    complete: coveredCount === stores.length,
    totalCount: stores.length, coveredCount,
    unavailableCount: stores.length - coveredCount, warningCount,
  };
}

/** API compatibility masks unsupported health only, after validating supplied shapes.
 * The canonical server verifies observations; this does not create source authority.
 */
export function normalizeStoreOpsApiHealth(payload: unknown): unknown {
  // A malformed colour, number, issue or collection is still failed data; do
  // not turn it into null merely because legacy provenance is absent.
  if (!hasStoreOpsRenderData(payload) || payloadContainsSeedData(payload)
    || isSeedDataSource(payload.source)) return payload;
  const unavailable: StoreHealthSlotAvailability = {
    state: "unavailable", source: null,
    reasonCode: "CANONICAL_KPI_SOURCE_UNAVAILABLE", message: "指標資料未取得",
  };
  const stores = payload.stores.map((store): Store => {
    const health: unknown = store.healthAvailability;
    const row = health && typeof health === "object" && !Array.isArray(health)
      ? health as Record<string, unknown> : null;
    const validRow = row && ["available", "degraded", "unavailable"].includes(String(row.state))
      && typeof row.complete === "boolean";
    const slots = validRow && row?.lights && typeof row.lights === "object" && !Array.isArray(row.lights)
      ? row.lights as Record<string, unknown> : null;
    const lights = { ...store.lights };
    const lightAvailability: StoreHealthAvailability["lights"] = {
      demand: { ...unavailable }, operations: { ...unavailable },
      staffing: { ...unavailable }, margin: { ...unavailable },
    };
    for (const dimension of storeHealthDimensions) {
      const slot = slots?.[dimension];
      const metadata = preserveSlotMetadata(slot);
      if (lights[dimension] !== null && hasAvailableHealthSlot(slot)) {
        lightAvailability[dimension] = {
          ...slot,
          ...metadata,
          ...(slot.recordIds ? { recordIds: [...slot.recordIds] } : {}),
        };
      } else {
        lights[dimension] = null;
        const slotRecord = slot && typeof slot === "object" && !Array.isArray(slot)
          ? slot as Record<string, unknown> : null;
        const reasonCode = slotRecord && typeof slotRecord.reasonCode === "string" && slotRecord.reasonCode.trim()
          ? slotRecord.reasonCode : unavailable.reasonCode;
        const message = slotRecord && typeof slotRecord.message === "string" && slotRecord.message.trim()
          ? slotRecord.message : unavailable.message;
        const source = slotRecord && typeof slotRecord.source === "string" && slotRecord.source.trim()
          ? slotRecord.source : null;
        const recordIds = slotRecord && Array.isArray(slotRecord.recordIds)
          && slotRecord.recordIds.every((id) => typeof id === "string" && !!id.trim())
          ? [...slotRecord.recordIds] : undefined;
        lightAvailability[dimension] = {
          state: "unavailable",
          source,
          reasonCode,
          message,
          ...(recordIds ? { recordIds } : {}),
          ...metadata,
        };
      }
    }
    const riskSlot = row?.riskScore;
    const riskKnown = !!validRow && typeof store.riskScore === "number"
      && Number.isFinite(store.riskScore) && hasAvailableHealthSlot(riskSlot);
    const riskScore = riskKnown ? store.riskScore : null;
    const complete = !!validRow && row?.complete === true && row?.state === "available"
      && storeHealthDimensions.every((dimension) => lights[dimension] !== null) && riskKnown;
    const anyKnown = storeHealthDimensions.some((dimension) => lights[dimension] !== null) || riskKnown;
    return {
      ...store, lights, riskScore,
      healthAvailability: {
        state: complete ? "available" : anyKnown ? "degraded" : "unavailable", complete,
        lights: lightAvailability,
        riskScore: riskKnown && hasAvailableHealthSlot(riskSlot) ? { ...riskSlot } : { ...unavailable },
      },
    };
  });
  return { ...payload, stores, healthAvailability: storeHealthCoverage(stores) };
}

function sourceEvidenceText(item: EvidenceItem, field: "title" | "summary"): string {
  const value = item[field];
  return typeof value === "string" && value.trim() ? value : "資料不可用";
}

function sourceEvidenceConfidence(item: EvidenceItem): string {
  const value = item.confidence;
  return typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= 1
    ? `${Math.round(value * 100)}%`
    : "不可用";
}

const lightStatusLabels: Record<StoreLightStatus, string> = {
  green: "綠燈",
  yellow: "黃燈",
  red: "紅燈",
};

const fullStoreLightOrder: StoreOpsFullLightStatus[] = ["red", "orange", "yellow", "green"];

const fullStoreLightMeta: Record<
  StoreOpsFullLightStatus,
  { label: string; note: string; symbol: string }
> = {
  red: { label: "紅燈", note: "需立即處置", symbol: "!" },
  orange: { label: "橙燈", note: "高風險追蹤", symbol: "▲" },
  yellow: { label: "黃燈", note: "持續觀察", symbol: "•" },
  green: { label: "綠燈", note: "營運正常", symbol: "✓" },
};

const quickFilterOptions: Array<{ key: StoreOpsQuickFilterKey; label: string }> = [
  { key: "red", label: "查看紅燈" },
  { key: "orange", label: "查看橙燈" },
  { key: "equipment", label: "設備風險" },
  { key: "voice", label: "客服聲量" },
  { key: "revenue", label: "營收偏離" },
  { key: "cost", label: "成本異常" },
];

const statusGroupOptions: Array<{ key: StoreOpsStatusGroup; label: string; statuses: Issue["status"][] }> = [
  { key: "all", label: "全部", statuses: [] },
  {
    key: "open",
    label: "待處理",
    statuses: ["new", "triaged", "assigned", "waitingapproval", "waitingevidence"],
  },
  { key: "active", label: "處置中", statuses: ["inprogress", "executed"] },
  { key: "observation", label: "觀察／成效", statuses: ["observing", "outcomeready"] },
  { key: "done", label: "結案／升級", statuses: ["closed", "escalated"] },
];

const evidenceTabLabels: Partial<Record<EvidenceItem["kind"], string>> = {
  googleReview: "Google 評價",
  csCase: "客服案件",
  camera: "Camera",
  iot: "IoT 設備",
  payment: "支付",
  forecastOps: "ForecastOps",
  cleaning: "清潔",
};

function classifyStoreLight(store: Store): StoreOpsFullLightStatus | null {
  const statuses = Object.values(store.lights);
  const yellowCount = statuses.filter((status) => status === "yellow").length;
  if (statuses.includes("red")) return "red";
  if (yellowCount >= 2 || typeof store.riskScore === "number" && Number.isFinite(store.riskScore) && store.riskScore >= 70) return "orange";
  if (yellowCount > 0) return "yellow";
  return completeStoreHealth(store) ? "green" : null;
}

const kpis = [
  { label: "高風險未指派", value: "1", note: "下一步：完成 Triage 與指派", tone: "danger" },
  { label: "已逾期 Issue", value: "1", note: "優先處理 SLA 逾期", tone: "danger" },
  { label: "即將逾期", value: "4", note: "今日期限內需完成", tone: "warn" },
  { label: "成效待判斷", value: "1", note: "請完成 Outcome Review", tone: "info" },
  { label: "待我核准", value: "4", note: "前往治理稽核・核准中心", tone: "info" },
  { label: "需升級門市", value: "1", note: "連續紅燈・店網重估", tone: "muted" },
];

const todayRows = [
  {
    id: "ISS-1021",
    title: "Kiosk 離線＋遠端重啟失敗",
    store: "皇羽自助洗衣 新莊店",
    signals: ["設備異常", "IoT", "支付"],
    state: "已指派",
    due: "已逾期 1h 24m",
    owner: "陳建宏",
    cta: "建立處置",
    tone: "danger",
  },
  {
    id: "ISS-1024",
    title: "付款機前卡住＋付款失敗＋Google 負評",
    store: "Oday 信義松仁店",
    signals: ["支付異常", "評價", "客服", "影像", "支付", "IoT"],
    state: "新進",
    due: "3h 12m",
    owner: "未指派",
    cta: "完成 Triage",
    tone: "danger",
  },
  {
    id: "ISS-1015",
    title: "地面髒亂 Camera 事件＋Google 一星評論",
    store: "Oday 大安和平店",
    signals: ["清潔品質", "影像", "評價", "清潔"],
    state: "已分類",
    due: "2h 40m",
    owner: "未指派",
    cta: "指派 Owner",
    tone: "warn",
  },
  {
    id: "ISS-1019",
    title: "烘不乾客訴增加＋乾衣機 cycle 異常",
    store: "Oday 板橋府中店",
    signals: ["設備異常", "客服", "IoT"],
    state: "處置中",
    due: "明日 18:00 前",
    owner: "陳建宏",
    cta: "提交現場回報",
    tone: "warn",
  },
  {
    id: "ISS-1008",
    title: "離峰閒置率高＋會員回訪下降",
    store: "洗多星 中壢中原店",
    signals: ["營收／需求", "預測", "支付"],
    state: "成效待判斷",
    due: "今日內判斷",
    owner: "黃仕杰",
    cta: "判斷成效",
    tone: "muted",
  },
  {
    id: "ISS-1017",
    title: "退款申請 NT$180 逾 24h 未處理",
    store: "Oday 板橋府中店",
    signals: ["支付／退款", "客服", "支付"],
    state: "已指派",
    due: "今日 16:00 前",
    owner: "張珮珊",
    cta: "建立處置",
    tone: "muted",
  },
];

const decisions = [
  { tag: "核准", time: "7/8 前", title: "SiteScore 審核：板橋府中候選點（WAIT 76）" },
  { tag: "核准", time: "7/4 18:00 前", title: "活動核准：60 天未回訪會員召回（LINE 推播）" },
  { tag: "核准", time: "今日 17:00 前", title: "退款批次核准：7 筆／NT$1,240" },
  { tag: "成效判斷", time: "今日內", title: "ISS-1008：離峰閒置率高＋會員回訪下降" },
];

const riskStores = [
  { name: "Oday 信義松仁店", note: "支付異常處理中（ISS-1024）", tone: "warn" },
  { name: "Oday 板橋府中店", note: "連續 8 週橙／紅燈・營收下滑", tone: "warn" },
  { name: "Oday 大安和平店", note: "租金壓力高・回本期延長", tone: "warn" },
  { name: "洗多星 中壢中原店", note: "連續 90 天紅燈・重配候選", tone: "danger" },
  { name: "皇羽自助洗衣 新莊店", note: "低回訪＋商圈變化・Kiosk 工單處理中", tone: "warn" },
];

const storeQueue = [
  {
    id: "ISS-1021",
    title: "Kiosk 離線＋遠端重啟失敗",
    store: "皇羽自助洗衣 新莊店",
    status: "已指派",
    due: "已逾期 1h 24m",
    tags: ["IoT", "支付"],
    owner: "陳建宏",
    tone: "danger",
    next: "建立處置",
  },
  {
    id: "ISS-1024",
    title: "付款機前卡住＋付款失敗＋Google 負評",
    store: "Oday 信義松仁店",
    status: "新進",
    due: "3h 12m",
    tags: ["評價", "客服", "影像", "支付", "IoT"],
    owner: "未指派",
    tone: "danger",
    next: "完成 Triage",
  },
  {
    id: "ISS-1015",
    title: "地面髒亂 Camera 事件＋Google 一星評論",
    store: "Oday 大安和平店",
    status: "警示",
    due: "2h 40m",
    tags: ["影像", "評價", "清潔"],
    owner: "未指派",
    tone: "warn",
    next: "指派 Owner",
  },
  {
    id: "ISS-1019",
    title: "烘不乾客訴增加＋乾衣機 cycle 異常",
    store: "Oday 板橋府中店",
    status: "警示",
    due: "明日 18:00 前",
    tags: ["客服", "IoT"],
    owner: "陳建宏",
    tone: "warn",
    next: "提交現場回報",
  },
  {
    id: "ISS-1008",
    title: "離峰閒置率高＋會員回訪下降",
    store: "洗多星 中壢中原店",
    status: "一般",
    due: "今日內判斷",
    tags: ["預測", "支付"],
    owner: "黃仕杰",
    tone: "muted",
    next: "判斷成效",
  },
];

export function DesignTodayWorkspace({
  onQueueSelect,
  kpis: propKpis,
  todayRows: propTodayRows,
  decisions: propDecisions,
  riskStores: propRiskStores,
  auditFeed: propAuditFeed,
}: DesignTodayWorkspaceProps) {
  const fixturesAllowed = operatorFixturesAllowed();
  if (!fixturesAllowed) {
    return <OperatorDataUnavailableGate status="empty" />;
  }
  const activeKpis = propKpis || kpis;
  const activeTodayRows = propTodayRows || todayRows;
  const activeDecisions = propDecisions || decisions;
  const activeRiskStores = propRiskStores || riskStores;

  return (
    <div className={styles.todayWorkspace} data-screen-label="Today 今日工作">
      <header className={styles.hero}>
        <div>
          <h1>早安，林承翰 — 營運主管</h1>
          <p>資料範圍：全品牌・12 門市・北北桃</p>
        </div>
        <div className={styles.heroMeta}>
          <span>2026/07/05 ・週日</span>
          <strong>Demo 視角：營運主管</strong>
        </div>
      </header>

      <section className={styles.kpiGrid} aria-label="Today KPI cards">
        {activeKpis.map((item) => (
          <article className={styles.kpiCard} data-tone={item.tone} key={item.label}>
            <span>{item.label}</span>
            <strong>{item.value}</strong>
            <p>{item.note || item.meta}</p>
          </article>
        ))}
      </section>

      <div className={styles.todayGrid}>
        <section className={styles.tablePanel} aria-label="今天最需要處理">
          <div className={styles.panelHeader}>
            <div>
              <h2>今天最需要處理</h2>
              <span>依嚴重度與 SLA 排序</span>
            </div>
            <span>{activeTodayRows.length} 項</span>
          </div>
          <div className={styles.issueTable}>
            {activeTodayRows.map((row) => (
              <button
                className={styles.todayRow}
                data-today-item-id={row.id}
                key={row.id}
                onClick={() => onQueueSelect("store")}
                title={row.id}
                type="button"
              >
                <i data-tone={row.tone} />
                <span className={styles.rowMain}>
                  <strong>{row.title}</strong>
                  <span>{row.store || row.storeName}</span>
                  <span className={styles.tagLine}>
                    {(row.signals || row.tags || []).map((signal: string) => (
                      <b key={signal}>{signal}</b>
                    ))}
                  </span>
                </span>
                <span className={styles.rowState}>
                  <b>{row.state || row.status}</b>
                  <em>{row.due || row.time || ""}</em>
                </span>
                <span className={styles.rowOwner}>
                  <small>Owner</small>
                  <strong>{row.owner}</strong>
                </span>
                <span className={styles.rowCta}>{row.cta || row.next || "處理"} →</span>
              </button>
            ))}
          </div>
        </section>

        <aside className={styles.todayRail}>
          <section className={styles.railPanel}>
            <div className={styles.panelHeader}>
              <h2>需要你決策</h2>
            </div>
            <div className={styles.decisionStack}>
              {activeDecisions.map((item) => (
                <button className={styles.decisionItem} key={item.title} onClick={() => onQueueSelect("govern")} type="button">
                  <span>
                    <b>{item.tag || item.cta}</b>
                    {item.time || item.status}
                  </span>
                  <strong>{item.title}</strong>
                  <em>進行核准 →</em>
                </button>
              ))}
            </div>
          </section>

          <section className={styles.railPanel}>
            <div className={styles.panelHeader}>
              <h2>門市風險快照</h2>
              <span>12 門市・示意</span>
            </div>
            <div className={styles.riskMap} aria-label="門市風險地圖示意">
              {activeRiskStores.map((store, index) => (
                <i data-tone={store.tone} key={store.name || store.label} style={{ "--x": `${18 + index * 16}%`, "--y": `${34 + (index % 3) * 14}%` } as CSSProperties} />
              ))}
            </div>
            <div className={styles.riskList}>
              {activeRiskStores.map((store) => (
                <div key={store.name || store.label}>
                  <i data-tone={store.tone} />
                  <strong>{store.name || store.label}</strong>
                  <span>{store.note || store.signal}</span>
                </div>
              ))}
            </div>
          </section>

          <section className={styles.railPanel}>
            <div className={styles.panelHeader}>
              <h2>最近動態</h2>
              <span>AUDIT FEED</span>
            </div>
            <div className={styles.auditMini}>
              {propAuditFeed ? (
                propAuditFeed.map((item, idx) => (
                  <p key={idx}><time>{item.time}</time> {item.actor ? `${item.actor}: ` : ""}{item.detail || item.message}</p>
                ))
              ) : (
                <>
                  <p><time>09:12</time> 系統 ForecastOps 捕捉連續紅燈（90 天）</p>
                  <p><time>08:44</time> 支付異常自動併入 ISS-1024</p>
                  <p><time>08:20</time> 核准中心新增 SiteScore WAIT 76</p>
                </>
              )}
            </div>
          </section>
        </aside>
      </div>
    </div>
  );
}

export function DesignStoreOpsWorkspace({
  activeRoleId,
  forecastScopeKey,
  createAuthenticatedReadGuard,
  initialIssueId,
  initialTabId,
  onOpenWorkflow,
  issues: propIssues,
}: DesignStoreOpsWorkspaceProps) {
  const fixturesAllowed = operatorFixturesAllowed();
  // 1. Get current operator role from sessionStorage if available
  const [roleId, setRoleId] = useState<OperatorRoleId>((activeRoleId as OperatorRoleId | undefined) ?? "opsLead");
  const [apiState, setApiState] = useState<StoreOpsApiState | null>(null);
  const [hasSuccessfulStoreOpsResponse, setHasSuccessfulStoreOpsResponse] = useState(false);
  const [storeOpsRefreshToken, setStoreOpsRefreshToken] = useState(0);
  const [isStoreOpsLoading, setIsStoreOpsLoading] = useState(false);
  const [storeOpsLoadState, setStoreOpsLoadState] = useState<OperatorDataAvailability>(
    fixturesAllowed ? "fixture" : "loading",
  );
  const [storeOpsLoadError, setStoreOpsLoadError] = useState<string | null>(null);
  useEffect(() => {
    // The production Console already supplies its verified persona. A stale
    // browser preference cannot replace it or make this mount touch storage.
    if (activeRoleId) { setRoleId(activeRoleId as OperatorRoleId); return; }
    if (typeof window !== "undefined") {
      const storedRole = window.sessionStorage.getItem("oday.operator.role") as OperatorRoleId;
      if (storedRole) {
        setRoleId(storedRole);
      }
    }
  }, [activeRoleId]);

  // 2. Search & filter states
  const [searchQuery, setSearchQuery] = useState("");
  const [selectedSources, setSelectedSources] = useState<string[]>([]);
  const [selectedSeverities, setSelectedSeverities] = useState<Severity[]>([]);
  const [selectedLightFilter, setSelectedLightFilter] = useState<StoreOpsLightFilter | null>(null);
  const [selectedStoreLightStatus, setSelectedStoreLightStatus] =
    useState<StoreOpsFullLightStatus | null>(null);
  const [selectedStatusGroup, setSelectedStatusGroup] = useState<StoreOpsStatusGroup>("all");
  const [activeQuickFilter, setActiveQuickFilter] = useState<StoreOpsQuickFilterKey | null>(null);
  const [activeEvidenceTab, setActiveEvidenceTab] = useState<EvidenceItem["kind"]>(
    (initialTabId as EvidenceItem["kind"]) || "googleReview",
  );
  const [mineOnly, setMineOnly] = useState(false);
  const [selectedIssueId, setSelectedIssueId] = useState<string>(initialIssueId || "");

  useEffect(() => {
    setSelectedIssueId(initialIssueId || "");
  }, [initialIssueId]);

  useEffect(() => {
    if (typeof window === "undefined") return undefined;
    const handleRefresh = () => setStoreOpsRefreshToken((token) => token + 1);
    window.addEventListener(STORE_OPS_REFRESH_EVENT, handleRefresh);
    return () => window.removeEventListener(STORE_OPS_REFRESH_EVENT, handleRefresh);
  }, []);

  useEffect(() => {
    let cancelled = false;
    const controller = new AbortController();
    const cancelStoreOpsFetch = () => {
      cancelled = true;
      controller.abort();
    };

    window.addEventListener("beforeunload", cancelStoreOpsFetch);
    window.addEventListener("pagehide", cancelStoreOpsFetch);

    async function loadStoreOpsIssues() {
      const params = new URLSearchParams();
      if (searchQuery.trim()) params.set("query", searchQuery.trim());
      selectedSources.forEach((source) => params.append("sources", source));
      selectedSeverities.forEach((severity) => params.append("severities", severity));
      const selectedStatusOption = statusGroupOptions.find((option) => option.key === selectedStatusGroup);
      selectedStatusOption?.statuses.forEach((status) => params.append("statuses", status));
      if (mineOnly) params.set("mineOnly", "true");
      params.set("roleId", roleId);
      if (selectedLightFilter) {
        params.set("light", selectedLightFilter.dimension);
        params.set("lightStatus", selectedLightFilter.status);
      }

      setIsStoreOpsLoading(true);
      if (!fixturesAllowed) setStoreOpsLoadState("loading");
      setStoreOpsLoadError(null);
      try {
        const response = await fetch(`/api/v1/operator/store-ops/issues?${params.toString()}`, {
          headers: operatorSecurityHeaders(roleId),
          signal: controller.signal,
        });
        if (!response.ok) {
          throw new Error(`Store Ops API returned ${response.status}`);
        }
        // A successful response is no longer the initial no-response demo,
        // even if its body is null, malformed, or cannot be decoded.
        if (!cancelled) {
          setHasSuccessfulStoreOpsResponse(true);
          setApiState(null);
          setStoreOpsLoadState("loading");
        }
        const data: unknown = normalizeStoreOpsApiHealth(await response.json());
        if (!cancelled) {
          const inspection = inspectStoreOpsApiPayload(data);
          const usable = hasStoreOpsRenderData(data);
          setApiState(
            usable && (inspection === "ready" || fixturesAllowed && inspection === "seed")
              ? data
              : null,
          );
          setStoreOpsLoadState(
            !usable ? "empty"
              : inspection === "ready"
              ? "ready"
              : fixturesAllowed && inspection === "seed"
                ? "fixture"
                : inspection,
          );
        }
      } catch (error) {
        const isAbort =
          cancelled ||
          controller.signal.aborted ||
          (error instanceof DOMException && error.name === "AbortError") ||
          (error instanceof Error && error.name === "AbortError");
        if (isAbort) {
          return;
        }
        console.error("Error loading Store Ops issues:", error);
        if (!cancelled) {
          setStoreOpsLoadState("error");
          setStoreOpsLoadError(
            error instanceof Error ? error.message : "Store Ops API request failed",
          );
        }
      } finally {
        if (!cancelled) {
          setIsStoreOpsLoading(false);
        }
      }
    }

    loadStoreOpsIssues();
    return () => {
      window.removeEventListener("beforeunload", cancelStoreOpsFetch);
      window.removeEventListener("pagehide", cancelStoreOpsFetch);
      cancelStoreOpsFetch();
    };
  }, [
    fixturesAllowed,
    searchQuery,
    selectedSources,
    selectedSeverities,
    selectedStatusGroup,
    mineOnly,
    roleId,
    selectedLightFilter,
    storeOpsRefreshToken,
  ]);

  // A canonical API snapshot remains canonical even when local demo mode is allowed.
  const fixturePresentation = fixturesAllowed && (
    !hasSuccessfulStoreOpsResponse || apiState !== null && (
      isSeedDataSource(apiState.source) || payloadContainsSeedData(apiState)
    )
  );

  const issueSource = apiState?.issues ?? (fixturePresentation ? propIssues ?? ISSUE_FIXTURES : []);
  const activeStores = apiState?.stores ?? (fixturePresentation ? STORE_FIXTURES : []);
  const activeEvidence = apiState?.evidence ?? (fixturePresentation ? EVIDENCE_FIXTURES : []);
  const activeAuditEvents = apiState?.auditEvents ?? (fixturePresentation ? AUDIT_EVENT_FIXTURES : []);

  // 3. Apply filters and sort (by severity + SLA)
  const filteredIssues = useMemo(() => {
    const selectedStatuses =
      statusGroupOptions.find((option) => option.key === selectedStatusGroup)?.statuses ?? [];
    const baseIssues = apiState
      ? issueSource
      : filterStoreOpsIssues(
          issueSource,
          {
            search: searchQuery,
            statuses: selectedStatuses,
            sources: selectedSources as any[],
            severities: selectedSeverities,
            mineOnly,
          },
          roleId
        );
    let result = baseIssues;
    if (selectedStoreLightStatus) {
      const matchingStoreIds = new Set(
        activeStores
          .filter((store) => classifyStoreLight(store) === selectedStoreLightStatus)
          .map((store) => store.id),
      );
      result = result.filter((candidate) => matchingStoreIds.has(candidate.storeId));
    }
    if (activeQuickFilter === "equipment" || activeQuickFilter === "voice"
      || activeQuickFilter === "revenue" || activeQuickFilter === "cost") {
      result = result.filter(
        (candidate) => classifyIssueQuickCategory(candidate, activeEvidence) === activeQuickFilter,
      );
    }
    return result;
  }, [
    activeEvidence,
    activeQuickFilter,
    activeStores,
    apiState,
    issueSource,
    mineOnly,
    roleId,
    searchQuery,
    selectedSeverities,
    selectedSources,
    selectedStatusGroup,
    selectedStoreLightStatus,
  ]);

  // 4. Resolve selected issue
  const issue = useMemo(() => {
    if (selectedIssueId) {
      return filteredIssues.find((candidate) => candidate.id === selectedIssueId) ?? EMPTY_STORE_OPS_ISSUE;
    }
    return filteredIssues[0] ??
      (fixturePresentation ? ISSUE_FIXTURES[0] : EMPTY_STORE_OPS_ISSUE);
  }, [filteredIssues, fixturePresentation, selectedIssueId]);

  const hasActualIssue = filteredIssues.some((candidate) => candidate.id === issue.id);
  const unresolvedRequestedIssue = Boolean(selectedIssueId) && !hasActualIssue;
  // One captured current owner feeds both the top warning and Forecast tab.
  const forecastRead = useStoreOpsForecastRead({
    scopeKey: forecastScopeKey ? JSON.stringify([forecastScopeKey, storeOpsRefreshToken]) : "",
    issueId: issue.id, storeId: issue.storeId, roleId: activeRoleId ?? roleId,
    createAuthenticatedReadGuard,
  }, !fixturePresentation && storeOpsLoadState === "ready" && hasActualIssue
    && (issue.source === "forecastOps" || activeEvidenceTab === "forecastOps"));
  const savedForecast = forecastRead.result?.state === "ready" ? forecastRead.result.forecast : null;
  const savedForecastAlert = savedForecast ? recordedAlertAtRun(savedForecast) : null;
  const savedForecastRecommendation = savedForecast ? recordedRecommendationAtAlert(savedForecast) : null;

  // 5. Generate 28-day revenue forecast band data based on selected store
  const forecastData = useMemo(() => {
    const baseVal = issue.storeId === "ST-014" ? 14000 : issue.storeId === "ST-021" ? 9000 : 20000;
    const points = [];
    for (let i = 0; i < 28; i++) {
      const dayOfWeek = i % 7;
      const weekendBoost = (dayOfWeek === 5 || dayOfWeek === 6) ? baseVal * 0.25 : 0;
      const wave = Math.sin(i / 3) * (baseVal * 0.08);
      const p50 = baseVal + weekendBoost + wave;
      const p90 = p50 * 1.15;
      const p10 = p50 * 0.85;

      let actual: number | undefined = undefined;
      if (i < 14) {
        actual = p50 + (Math.sin(i * 1.7) * (baseVal * 0.05));
        // Simulate revenue drop during issue peak (Day 11-13)
        if (i >= 11 && i <= 13) {
          actual = p10 * 0.82;
        }
      }
      points.push({ day: i - 14, p10, p50, p90, actual });
    }
    return points;
  }, [issue.storeId]);

  // SVG Chart layout mapping
  const chartWidth = 540;
  const chartHeight = 140;
  const paddingX = 40;
  const paddingY = 20;

  const chartParams = useMemo(() => {
    const p10Values = forecastData.map((p) => p.p10);
    const p90Values = forecastData.map((p) => p.p90);
    const actualValues = forecastData.map((p) => p.actual).filter((v): v is number => v !== undefined);

    const minY = Math.min(...p10Values, ...actualValues) * 0.9;
    const maxY = Math.max(...p90Values) * 1.1;

    const getX = (index: number) => paddingX + (index / 27) * (chartWidth - paddingX * 2);
    const getY = (value: number) => chartHeight - paddingY - ((value - minY) / (maxY - minY)) * (chartHeight - paddingY * 2);

    const bandPoints = forecastData.map((p, idx) => `${getX(idx)},${getY(p.p90)}`);
    const reverseBandPoints = [...forecastData].reverse().map((p, idx) => `${getX(27 - idx)},${getY(p.p10)}`);
    const bandPath = `M ${bandPoints.join(" L ")} L ${reverseBandPoints.join(" L ")} Z`;

    const p50Path = `M ${forecastData.map((p, idx) => `${getX(idx)},${getY(p.p50)}`).join(" L ")}`;

    const actualPoints = forecastData.filter((p) => p.actual !== undefined);
    const actualPath = `M ${actualPoints.map((p, idx) => `${getX(idx)},${getY(p.actual!)}`).join(" L ")}`;

    return { getX, getY, bandPath, p50Path, actualPath, minY, maxY };
  }, [forecastData]);

  // 6. Dynamic evidence list resolved from issue
  const issueEvidence = useMemo(() => {
    return getIssueEvidence(issue, activeEvidence);
  }, [issue, activeEvidence]);

  const supportingEvidence = useMemo(() => {
    return issueEvidence.filter((e) => e.polarity === "supporting");
  }, [issueEvidence]);

  const contraryEvidence = useMemo(() => {
    return issueEvidence.filter((e) => e.polarity === "contrary");
  }, [issueEvidence]);

  const evGoogleReview = issueEvidence.find((e) => e.kind === "googleReview");
  const evCsCase = issueEvidence.find((e) => e.kind === "csCase");
  const evCamera = issueEvidence.find((e) => e.kind === "camera");
  const cameraPurposeRecorded = hasRecordedCameraPurpose(evCamera, issue, activeAuditEvents);
  const cameraPurposeRecordPresent = hasCameraPurposeRecord(evCamera, issue, activeAuditEvents);
  const evPayment = issueEvidence.find((e) => e.kind === "payment");
  const evIot = issueEvidence.find((e) => e.kind === "iot");
  const evForecastOps = issueEvidence.find((e) => e.kind === "forecastOps");
  const availableEvidenceTabs = useMemo(
    () =>
      Array.from(new Set(issueEvidence.map((item) => item.kind))).filter(
        (kind) => evidenceTabLabels[kind],
      ),
    [issueEvidence],
  );
  const activeEvidenceItem = issueEvidence.find((item) => item.kind === activeEvidenceTab);

  useEffect(() => {
    if (availableEvidenceTabs.length === 0) return;
    if (!availableEvidenceTabs.includes(activeEvidenceTab)) {
      setActiveEvidenceTab(availableEvidenceTabs[0]);
    }
  }, [activeEvidenceTab, availableEvidenceTabs]);

  // 7. Filtered audit timelines
  const localAuditEvents = useMemo(() => {
    return getLocalAuditEvents(issue, activeAuditEvents);
  }, [issue, activeAuditEvents]);

  // 8. Store lighting status helper
  const storeObj = useMemo(() => {
    return activeStores.find((s) => s.id === issue.storeId);
  }, [activeStores, issue.storeId]);
  const nativeLabels = nativeStoreLabels(storeObj?.nativeSummary, issue.storeId);

  const storesByFullLight = useMemo(() => {
    const grouped: Record<StoreOpsFullLightStatus, Store[]> = {
      red: [],
      orange: [],
      yellow: [],
      green: [],
    };
    activeStores.forEach((store) => {
      const status = classifyStoreLight(store);
      if (status !== null) grouped[status].push(store);
    });
    return grouped;
  }, [activeStores]);

  const healthCoverage = useMemo(() => storeHealthCoverage(activeStores), [activeStores]);
  const readOnlyStores = activeStores.filter((store) =>
    (!hasActualIssue || !issueSource.some((candidate) => candidate.storeId === store.id))
    && (!selectedStoreLightStatus || classifyStoreLight(store) === selectedStoreLightStatus)
    && (!selectedLightFilter || store.lights[selectedLightFilter.dimension] === selectedLightFilter.status));

  const sourceDistribution = useMemo(() => {
    const counts = {
      equipment: 0,
      voice: 0,
      revenue: 0,
      cost: 0,
    };
    issueSource.forEach((candidate) => {
      const category = classifyIssueQuickCategory(candidate, activeEvidence);
      if (category !== null) {
        counts[category] += 1;
      }
    });
    const total = Math.max(issueSource.length, 1);
    return [
      { key: "equipment", label: "設備／維修", count: counts.equipment, pct: Math.round((counts.equipment / total) * 100) },
      { key: "voice", label: "客服／評語", count: counts.voice, pct: Math.round((counts.voice / total) * 100) },
      { key: "revenue", label: "營收偏離", count: counts.revenue, pct: Math.round((counts.revenue / total) * 100) },
      { key: "cost", label: "成本異常", count: counts.cost, pct: Math.round((counts.cost / total) * 100) },
    ];
  }, [activeEvidence, issueSource]);

  const issueTrend = useMemo(() => {
    const latestUpdatedAt = issueSource.reduce(
      (latest, candidate) =>
        candidate.updatedAt && candidate.updatedAt > latest ? candidate.updatedAt : latest,
      "",
    );
    return [
      healthCoverage.unavailableCount > 0
        ? `已觀測紅燈門市 ${storesByFullLight.red.length} 間 · PARTIAL，${healthCoverage.unavailableCount} 家資料不完整（已完整判定 ${healthCoverage.coveredCount}/${healthCoverage.totalCount}）`
        : `紅燈門市 ${storesByFullLight.red.length} 間`,
      `高風險 Issue ${issueSource.filter((candidate) => ["critical", "high"].includes(candidate.severity)).length} 件`,
      `Outcome Ready ${issueSource.filter((candidate) => candidate.status === "outcomeready").length} 件`,
      latestUpdatedAt ? `更新 ${formatCompactDateTime(latestUpdatedAt)}` : "尚無更新時間",
    ];
  }, [issueSource, storesByFullLight.red.length, healthCoverage]);

  // Interactive callbacks
  const toggleSource = (source: string) => {
    setSelectedSources((prev) =>
      prev.includes(source) ? prev.filter((s) => s !== source) : [...prev, source]
    );
  };

  const applyStoreLightFilter = (status: StoreOpsFullLightStatus) => {
    const nextStatus = selectedStoreLightStatus === status ? null : status;
    setSelectedStoreLightStatus(nextStatus);
    setActiveQuickFilter(nextStatus === "red" || nextStatus === "orange" ? nextStatus : null);
    setSelectedSources([]);
    setSelectedSeverities([]);
    setSelectedLightFilter(null);
  };

  const applyQuickFilter = (key: StoreOpsQuickFilterKey) => {
    const nextKey = activeQuickFilter === key ? null : key;
    setActiveQuickFilter(nextKey);
    setSelectedStoreLightStatus(null);
    setSelectedSources([]);
    setSelectedSeverities([]);
    setSelectedLightFilter(null);

    if (nextKey === "red" || nextKey === "orange") {
      setSelectedStoreLightStatus(nextKey);
    }
  };

  const selectStatusGroup = (group: StoreOpsStatusGroup) => {
    setSelectedStatusGroup(group);
  };

  const clearFilters = () => {
    setSelectedSources([]);
    setSelectedSeverities([]);
    setSelectedLightFilter(null);
    setSelectedStoreLightStatus(null);
    setSelectedStatusGroup("all");
    setActiveQuickFilter(null);
    setMineOnly(false);
    setSearchQuery("");
  };

  const getDialogTypeFromLabel = (label: string): StoreOpsWorkflowDialogType => {
    const normalized = label.toLowerCase();
    if (normalized.includes("triage")) return "triage";
    if (normalized.includes("assign") || normalized.includes("指派")) return "assign";
    if (normalized.includes("action") || normalized.includes("處置") || normalized.includes("工單")) return "action";
    if (normalized.includes("observation") || normalized.includes("field report") || normalized.includes("現場回報") || normalized.includes("觀察")) return "fieldReport";
    if (normalized.includes("outcome") || normalized.includes("成效") || normalized.includes("判斷")) return "outcome";
    if (normalized.includes("escalate") || normalized.includes("升級") || normalized.includes("approval") || normalized.includes("核准")) return "escalate";
    if (normalized.includes("camera") || normalized.includes("影像")) return "cameraPurpose";
    if (normalized.includes("reply") || normalized.includes("回覆")) return "replyReview";
    if (normalized.includes("transfer") || normalized.includes("audit") || normalized.includes("packet") || normalized.includes("稽核") || normalized.includes("轉交")) return "transfer";
    return "triage";
  };

  const openIssueWorkflow = (dialogType: StoreOpsWorkflowDialogType) => {
    if (hasActualIssue) onOpenWorkflow(dialogType, issue);
  };

  const handleActionClick = (label: string) => {
    const dialogType = getDialogTypeFromLabel(label);
    openIssueWorkflow(dialogType);
  };

  const primaryActionLabel = getPrimaryActionLabel(issue);
  const secondaryActionLabels = getSecondaryActionLabels(issue).filter((label) => label !== primaryActionLabel);
  const hasActiveFilters =
    Boolean(
      searchQuery ||
      selectedSources.length ||
      selectedSeverities.length ||
      selectedLightFilter ||
      selectedStoreLightStatus ||
      activeQuickFilter ||
      selectedStatusGroup !== "all" ||
      mineOnly,
    );
  const activeQuickFilterLabel =
    quickFilterOptions.find((option) => option.key === activeQuickFilter)?.label ??
    (selectedStoreLightStatus ? fullStoreLightMeta[selectedStoreLightStatus].label : "");

  const statusGroupCounts = statusGroupOptions.reduce<Record<StoreOpsStatusGroup, number>>(
    (counts, option) => {
      counts[option.key] =
        option.key === "all"
          ? issueSource.length
          : issueSource.filter((candidate) => option.statuses.includes(candidate.status)).length;
      return counts;
    },
    { all: 0, open: 0, active: 0, observation: 0, done: 0 },
  );

  if (!fixturePresentation && storeOpsLoadState !== "ready") {
    return (
      <OperatorDataUnavailableGate
        detail={storeOpsLoadError}
        onRetry={() => setStoreOpsRefreshToken((token) => token + 1)}
        status={toUnavailableOperatorStatus(storeOpsLoadState)}
      />
    );
  }

  return (
    <div
      className={styles.storeWorkspace}
      data-screen-label="Store Ops 門市營運"
      data-selected-issue-id={hasActualIssue ? issue.id : selectedIssueId || undefined}
      data-selected-tab-id={initialTabId}
    >
      <header className={styles.storeHeader}>
        <h1>門市營運</h1>
        <p>問題 → 證據 → 指派 → 處置 → 觀察 → 成效，在同一個工作台完成</p>
      </header>

      <section
        aria-label="全店四燈摘要"
        className={styles.storeOverview}
        data-screen-label="Store Ops 全店四燈摘要"
        data-health-state={healthCoverage.state}
      >
        <div className={styles.fullLightGrid}>
          {fullStoreLightOrder.map((status) => {
            const meta = fullStoreLightMeta[status];
            const active = selectedStoreLightStatus === status;
            return (
              <button
                aria-pressed={active}
                className={styles.fullLightCard}
                data-active={active}
                data-status={status}
                key={status}
                onClick={() => applyStoreLightFilter(status)}
                type="button"
              >
                <span>
                  <i aria-hidden="true">{meta.symbol}</i>
                  {meta.label}
                </span>
                <strong>{storesByFullLight[status].length}</strong>
                <small>{status === "green" && healthCoverage.unavailableCount > 0
                  ? `另有 ${healthCoverage.unavailableCount} 家指標資料未取得`
                  : meta.note}</small>
              </button>
            );
          })}
        </div>

        <div className={styles.sourceSummary}>
          <strong>主要異常來源</strong>
          <div className={styles.sourceBar} aria-label="Issue 來源分布">
            {sourceDistribution.map((source) => (
              <i
                aria-label={`${source.label} ${source.pct}%`}
                data-source={source.key}
                key={source.key}
                style={{ width: `${source.pct}%` }}
              />
            ))}
          </div>
          <div className={styles.sourceLegend}>
            {sourceDistribution.map((source) => (
              <span key={source.key}>
                <i data-source={source.key} />
                {source.label}
                <b>{source.pct}%</b>
              </span>
            ))}
          </div>
        </div>

        <div className={styles.storeTrend}>
          <strong>TREND · API SNAPSHOT</strong>
          {issueTrend.map((trend) => <span key={trend}>{trend}</span>)}
        </div>

        <div className={styles.quickFilterBar}>
          <strong>快速篩選</strong>
          {quickFilterOptions.map((option) => (
            <button
              aria-pressed={activeQuickFilter === option.key}
              className={styles.quickFilter}
              data-active={activeQuickFilter === option.key}
              key={option.key}
              onClick={() => applyQuickFilter(option.key)}
              type="button"
            >
              {option.label}
            </button>
          ))}
          {activeQuickFilterLabel ? (
            <span className={styles.quickFilterResult}>
              已套用「{activeQuickFilterLabel}」 · 佇列 {filteredIssues.length} 件
            </span>
          ) : null}
          {hasActiveFilters ? (
            <button className={styles.clearFilter} onClick={clearFilters} type="button">清除</button>
          ) : null}
        </div>
      </section>

      <div className={styles.storeGrid}>
        <aside className={styles.storeQueue} aria-label="門市 Issue queue">
          <div className={styles.queueFilters}>
            {activeQuickFilterLabel ? (
              <div className={styles.appliedFilter}>
                <span>目前篩選：{activeQuickFilterLabel}</span>
                <button onClick={clearFilters} type="button">清除</button>
              </div>
            ) : null}
            <label className={styles.designSearch}>
              <span className={styles.visuallyHidden}>搜尋事件標題、門市或編號</span>
              <input
                placeholder="搜尋標題／門市／編號"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
              />
            </label>
            <div className={styles.filterRows} aria-label="Issue 階段">
              {statusGroupOptions.map((option) => (
                <button
                  aria-pressed={selectedStatusGroup === option.key}
                  className={`${styles.filterButton} ${selectedStatusGroup === option.key ? styles.filterActive : ""}`}
                  key={option.key}
                  onClick={() => selectStatusGroup(option.key)}
                  type="button"
                >
                  {option.label} {statusGroupCounts[option.key]}
                </button>
              ))}
            </div>
            <div className={styles.filterRows} aria-label="Issue 來源">
              <span className={styles.filterLabel}>來源</span>
              <button
                type="button"
                className={`${styles.filterButton} ${mineOnly ? styles.filterActive : ""}`}
                onClick={() => setMineOnly(!mineOnly)}
              >
                只看我的
              </button>
              {[
                ["googleReview", "評價"],
                ["csCase", "客服"],
                ["camera", "影像"],
                ["iot", "設備"],
                ["payment", "支付"],
                ["forecastOps", "預測"],
              ].map(([source, label]) => (
                <button
                  className={`${styles.filterButton} ${selectedSources.includes(source) ? styles.filterActive : ""}`}
                  key={source}
                  onClick={() => toggleSource(source)}
                  type="button"
                >
                  {label}
                </button>
              ))}
              {isStoreOpsLoading ? <span className={styles.apiLoading}>API 更新中</span> : null}
            </div>
          </div>
          <div className={styles.storeQueueList}>
            {filteredIssues.map((row) => {
              const next = getPrimaryActionLabel(row);
              return (
                <button
                  aria-pressed={row.id === issue.id}
                  className={styles.storeQueueItem}
                  data-active={row.id === issue.id}
                  data-issue-id={row.id}
                  key={row.id}
                  onClick={() => setSelectedIssueId(row.id)}
                  title={row.id}
                  type="button"
                >
                  <span className={styles.storeTopline}>
                    <i aria-hidden="true" data-tone={getSeverityTone(row.severity)} />
                    <b data-tone={getSeverityTone(row.severity)}>
                      {getSeverityLabel(row.severity)}
                    </b>
                    <em>{formatSla(row.slaDueAt)}</em>
                  </span>
                  <strong>{row.title}</strong>
                  <span>{row.storeName}・{getSourceLabel(row.source)}</span>
                  <span className={styles.queueMeta}>
                    <b data-tone={getStatusTone(row.status)}>{getStatusLabel(row.status)}</b>
                    <small>{row.ownerName || "未指派"}</small>
                  </span>
                  <span className={styles.nextLine}>下一步：{next}</span>
                </button>
              );
            })}
            {filteredIssues.length === 0 && (
              <div className={styles.queueEmpty}>{issueSource.length === 0 ? "目前沒有門市事件。" : "沒有符合條件的項目，請調整篩選。"}</div>
            )}
          </div>
        </aside>

        <section className={styles.storeDetail} aria-label={hasActualIssue ? `${issue.id} detail` : "門市唯讀資訊"}>
          {unresolvedRequestedIssue ? <p role="status">指定事件不存在、無權限或不在目前篩選範圍；未開啟其他事件。</p> : null}
          {hasActualIssue ? (<>
          <section className={styles.issueHero} data-issue-id={issue.id}>
            <div className={styles.issueHeroTopline} title={issue.id}>
              <span>
                <b data-tone={getSeverityTone(issue.severity)}>{getSeverityLabel(issue.severity)}</b>
                <b data-tone={getStatusTone(issue.status)}>{getStatusLabel(issue.status)}</b>
              </span>
              <small>
                {formatIssueHeroMeta(issue, storeObj)}
              </small>
            </div>
            <h2>{issue.title}</h2>
            <p>{issue.summary}</p>
            <ol className={styles.progress}>
              {["new", "triaged", "assigned", "inprogress", "executed", "observing", "outcomeready", "closed"].map((step, index) => {
                const isActive = issue.status === step || 
                  (step === "new" && issue.status !== "new") ||
                  (step === "triaged" && !["new"].includes(issue.status)) ||
                  (step === "assigned" && !["new", "triaged"].includes(issue.status)) ||
                  (step === "inprogress" && !["new", "triaged", "assigned"].includes(issue.status)) ||
                  (step === "executed" && !["new", "triaged", "assigned", "inprogress"].includes(issue.status)) ||
                  (step === "observing" && !["new", "triaged", "assigned", "inprogress", "executed"].includes(issue.status)) ||
                  (step === "outcomeready" && !["new", "triaged", "assigned", "inprogress", "executed", "observing"].includes(issue.status));
                return (
                  <li data-active={isActive} key={step}>
                    {getStatusLabel(step as any)}
                  </li>
                );
              })}
            </ol>
            <div className={styles.nextStep}>下一步：{!fixturePresentation && issue.source === "forecastOps"
              ? savedForecastRecommendation?.state === "recorded"
                ? "查看下方保存政策建議，確認後再依既有流程建立處置。"
                : "此告警尚無可核對的保存建議。"
              : getAiRecommendation(issue)}</div>
            {!fixturePresentation ? <StoreOpsCommandLedger issueId={issue.id} ledger={apiState?.commandLedger} /> : null}
          </section>

          <section className={styles.storeStrip}>
            <span>
              <small>門市</small>
              <strong>{issue.storeName}</strong>
            </span>
            <span>
              <small>型態</small>
              <strong>{fixturePresentation ? "自助洗衣" : nativeLabels.format}</strong>
            </span>
            <span>
              <small>機台</small>
              <strong title={fixturePresentation ? undefined : nativeLabels.machineDescription}>
                {fixturePresentation ? "14 台" : nativeLabels.machines}
              </strong>
            </span>
            <span>
              <small>今日營收</small>
              <strong>
                {fixturePresentation
                  ? `NT$${issue.storeId === "ST-008" ? "18,420" : issue.storeId === "ST-014" ? "14,200" : "9,500"}`
                  : "不可用"}
              </strong>
            </span>
            <span>
              <small>FORECASTOPS 四燈</small>
              <strong className={styles.storeLightRow}>
                {storeObj
                  ? storeHealthDimensions.map((dimension) => {
                      const status = storeObj.lights[dimension];
                      const slot = storeObj.healthAvailability?.lights?.[dimension];
                      const label = slot?.label ?? storeHealthDimensionLabels[dimension];
                      return (
                        <span data-status={status ?? undefined} data-dimension={slot?.dimension ?? dimension} key={dimension} title={slot?.message ?? undefined}>
                          {status !== null ? <i aria-hidden="true">{status === "green" ? "✓" : status === "red" ? "!" : "•"}</i> : null}
                          {label} {status === null ? "資料不可用" : lightStatusLabels[status]}
                        </span>
                      );
                    })
                  : "API 未提供門市四燈"}
              </strong>
            </span>
          </section>

          <section className={styles.evidenceFusion}>
            <div className={styles.sectionTitle}>
              <h3>證據融合</h3>
              <span>EVIDENCE FUSION</span>
              <strong>證據強度 {fixturePresentation ? supportingEvidence.length >= 3 ? "強" : "中" : "不可用"}</strong>
            </div>
            {!fixturePresentation && issue.source === "forecastOps" ? <StoreOpsForecastQuality read={forecastRead} /> : null}
            <div className={styles.evidenceCards}>
              <article>
                <small>Google 評價</small>
                {evGoogleReview ? (
                  <>
                    <strong>{fixturePresentation && typeof evGoogleReview.confidence === "number"
                      && Number.isFinite(evGoogleReview.confidence) && evGoogleReview.confidence >= 0 && evGoogleReview.confidence <= 1
                      ? `★ ${(evGoogleReview.confidence * 5).toFixed(1)} 未回覆` : sourceEvidenceText(evGoogleReview, "title")}</strong>
                    <p>{sourceEvidenceText(evGoogleReview, "summary")}</p>
                  </>
                ) : (
                  <>
                    <strong style={fixturePresentation ? { color: "#087a47" } : undefined}>{fixturePresentation ? "4.8 ★ 正常" : "資料不可用"}</strong>
                    <p>{fixturePresentation ? "近期無負面評價回報" : "來源未提供評價證據"}</p>
                  </>
                )}
              </article>
              <article>
                <small>客服案件</small>
                {evCsCase ? (
                  <>
                    <strong>{fixturePresentation ? "Zendesk 異常" : sourceEvidenceText(evCsCase, "title")}</strong>
                    <p>{sourceEvidenceText(evCsCase, "summary")}</p>
                  </>
                ) : (
                  <>
                    <strong style={fixturePresentation ? { color: "#087a47" } : undefined}>{fixturePresentation ? "0 件 正常" : "資料不可用"}</strong>
                    <p>{fixturePresentation ? "客服管道運作正常" : "來源未提供客服證據"}</p>
                  </>
                )}
              </article>
              <article
                className={evCamera && evCamera.lockedReason ? styles.evidenceClickable : ""}
              >
                <small>Camera 影像</small>
                {evCamera ? (
                  !fixturePresentation ? (
                    <>
                      <strong>{cameraPurposeRecordPresent ? "調閱目的已記錄" : "影像內容不可用"}</strong>
                      <p>影像內容不可用；調閱目的紀錄不代表存取授權。</p>
                      <button className={styles.cameraTrigger} onClick={() => openIssueWorkflow("cameraPurpose")} type="button">
                        {cameraPurposeRecordPresent ? "更新調閱目的" : "填寫調閱目的"}
                      </button>
                    </>
                  ) : evCamera.lockedReason ? (
                    <>
                      <strong style={{ color: "#d18700" }}>影像鎖定 • 需授權</strong>
                      <button className={styles.cameraTrigger} onClick={() => openIssueWorkflow("cameraPurpose")} type="button">點擊填寫調閱目的</button>
                    </>
                  ) : (
                    <>
                      <strong style={cameraPurposeRecorded ? { color: "#087a47" } : undefined}>{cameraPurposeRecorded ? "影像已解鎖" : sourceEvidenceText(evCamera, "title")}</strong>
                      <p>{sourceEvidenceText(evCamera, "summary")}</p>
                    </>
                  )
                ) : (
                  <>
                    <strong style={fixturePresentation ? { color: "#087a47" } : undefined}>{fixturePresentation ? "正常" : "資料不可用"}</strong>
                    <p>{fixturePresentation ? "影像監控無异常偵測" : "來源未提供影像證據"}</p>
                  </>
                )}
              </article>
              <article>
                <small>支付</small>
                {evPayment ? (
                  <>
                    <strong>{fixturePresentation ? "交易延遲警告" : sourceEvidenceText(evPayment, "title")}</strong>
                    <p>{sourceEvidenceText(evPayment, "summary")}</p>
                  </>
                ) : (
                  <>
                    <strong style={fixturePresentation ? { color: "#087a47" } : undefined}>{fixturePresentation ? "交易正常" : "資料不可用"}</strong>
                    <p>{fixturePresentation ? "無異常交易或退款尖峰" : "來源未提供支付證據"}</p>
                  </>
                )}
              </article>
              <article>
                <small>IoT 設備</small>
                {evIot ? (
                  <>
                    <strong>{fixturePresentation ? "Telemetry 警告" : sourceEvidenceText(evIot, "title")}</strong>
                    <p>{sourceEvidenceText(evIot, "summary")}</p>
                  </>
                ) : (
                  <>
                    <strong style={fixturePresentation ? { color: "#087a47" } : undefined}>{fixturePresentation ? "設備在線" : "資料不可用"}</strong>
                    <p>{fixturePresentation ? "硬體感測器狀態健康" : "來源未提供設備證據"}</p>
                  </>
                )}
              </article>
              <article>
                <small>ForecastOps</small>
                {evForecastOps ? (
                  <>
                    <strong>{fixturePresentation ? "四燈評估警告" : sourceEvidenceText(evForecastOps, "title")}</strong>
                    <p>{sourceEvidenceText(evForecastOps, "summary")}</p>
                  </>
                ) : (
                  <>
                    <strong style={fixturePresentation ? { color: "#087a47" } : undefined}>{fixturePresentation ? "指標正常" : "資料不可用"}</strong>
                    <p>{fixturePresentation ? "需求與營運四燈皆綠" : "來源未提供 ForecastOps 證據"}</p>
                  </>
                )}
              </article>
            </div>

            <div className={styles.metricChart} aria-label="付款失敗率趨勢">
              <div>
                <small>付款失敗率</small>
                <strong>{evPayment?.paymentTrend ? `${evPayment.paymentTrend.failureRate}%` : "—"}</strong>
                <span>{evPayment?.paymentTrend ? `較 baseline +${evPayment.paymentTrend.baselineDeltaPp}pp` : "來源未提供付款失敗率序列"}</span>
                <small>{evPayment?.paymentTrend ? "近 14 日付款失敗率（相對值）" : "不以信心度代替付款失敗率"}</small>
              </div>
              <div className={styles.bars} role="img" aria-label={evPayment?.paymentTrend ? "付款失敗率每日相對值長條圖" : "付款失敗率圖表無資料"}
                data-baseline={evPayment?.paymentTrend?.baselineRelativeValue !== undefined}
                style={{ "--payment-baseline": `${Math.max(0, Math.min(100, evPayment?.paymentTrend?.baselineRelativeValue ?? 0))}%` } as CSSProperties}>
                {evPayment?.paymentTrend?.relativeValues.map((value, index) => (
                  <i key={index} style={{ height: `${Math.max(0, Math.min(100, value))}%` }} />
                ))}
              </div>
            </div>

            <div className={styles.evidenceLists}>
              <section>
                <h4>支持證據 {supportingEvidence.length}</h4>
                {supportingEvidence.map((e) => <p key={e.id}>{e.title}：{e.kind === "camera" && !fixturePresentation
                  ? "影像內容不可用；調閱目的紀錄不代表存取授權。" : e.summary}</p>)}
              </section>
              <section>
                <h4>反向證據 {contraryEvidence.length}</h4>
                {contraryEvidence.map((e) => <p key={e.id}>{e.title}：{e.kind === "camera" && !fixturePresentation
                  ? "影像內容不可用；調閱目的紀錄不代表存取授權。" : e.summary}</p>)}
                {contraryEvidence.length === 0 && <p>{fixturePresentation ? "目前無反向反駁證據" : "來源未提供反向證據"}</p>}
              </section>
            </div>
            <div className={styles.aiBox}>
              <b>AI 建議</b><small>{!fixturePresentation && issue.source === "forecastOps"
                ? "原 ForecastOps 保存政策建議 · 僅供參考" : "由證據融合產生 · 僅供參考"}</small>
              {!fixturePresentation && issue.source === "forecastOps" ? <div data-testid="forecast-saved-recommendation">
                {savedForecastAlert?.state === "recorded" ? <p>
                  保存告警：{savedForecastAlert.data.level}／{savedForecastAlert.data.reasonCode}；{savedForecastAlert.data.openedAt}
                </p> : <p>保存告警證據未提供。</p>}
                {savedForecastRecommendation?.state === "recorded" ? <>
                  {savedForecastRecommendation.data.actionIds.map(action => <p key={action}>
                    {savedForecastActionLabel(action)}（{action}）
                  </p>)}
                  <p>建議來源：{savedForecastRecommendation.data.handoffId}；{savedForecastRecommendation.data.createdAt}；
                    保存轉交狀態：{savedForecastRecommendation.data.handoffStatus}</p>
                </> : <p role="status">此告警尚無可核對的保存建議。</p>}
                <p>自動根因候選、證據強度與資料信心尚未提供。保存建議不代表因果判定、核准或已執行處置。</p>
              </div> : <p>{getAiRecommendation(issue)}</p>}
              <button onClick={() => openIssueWorkflow("action")} type="button">採用建議並建立處置</button>
            </div>
          </section>

          <section className={styles.eventTimeline} aria-label="事件與處置時間軸">
            <h3>事件與處置時間軸 <small>由系統事件與操作紀錄自動彙整</small></h3>
            <ol>
              {[{ id: `${issue.id}-created`, occurredAt: issue.createdAt, actorName: "系統", message: "建立事件" },
                ...issueEvidence.map((item) => ({ id: item.id, occurredAt: item.occurredAt, actorName: item.sourceLabel, message: item.title })),
                ...localAuditEvents,
              ].sort((a, b) => a.occurredAt.localeCompare(b.occurredAt)).map((event) => (
                <li key={event.id}><time>{formatCompactDateTime(event.occurredAt)}</time><span><strong>{event.actorName}</strong> {event.message}</span></li>
              ))}
            </ol>
          </section>

          <section className={styles.sourceDetails} aria-label="證據來源明細卡片">
            <div className={styles.evidenceTabs} role="tablist" aria-label="證據來源明細">
              {availableEvidenceTabs.map((kind) => (
                <button
                  aria-selected={activeEvidenceTab === kind}
                  aria-controls="store-evidence-panel"
                  id={`store-evidence-tab-${kind}`}
                  tabIndex={activeEvidenceTab === kind ? 0 : -1}
                  onKeyDown={(event) => {
                    const index = availableEvidenceTabs.indexOf(kind);
                    const nextIndex = event.key === "ArrowRight" ? (index + 1) % availableEvidenceTabs.length
                      : event.key === "ArrowLeft" ? (index - 1 + availableEvidenceTabs.length) % availableEvidenceTabs.length
                      : event.key === "Home" ? 0 : event.key === "End" ? availableEvidenceTabs.length - 1 : -1;
                    if (nextIndex < 0) return;
                    event.preventDefault();
                    const nextKind = availableEvidenceTabs[nextIndex];
                    setActiveEvidenceTab(nextKind);
                    document.getElementById(`store-evidence-tab-${nextKind}`)?.focus();
                  }}
                  data-active={activeEvidenceTab === kind}
                  key={kind}
                  onClick={() => setActiveEvidenceTab(kind)}
                  role="tab"
                  type="button"
                >
                  {evidenceTabLabels[kind]}
                </button>
              ))}
              <span>證據來源明細</span>
            </div>

            {activeEvidenceTab !== "forecastOps" && activeEvidenceItem ? (
              <div className={styles.evidenceDetail} role="tabpanel" id="store-evidence-panel" aria-labelledby={`store-evidence-tab-${activeEvidenceTab}`} tabIndex={0}>
                <span>
                  <small>{evidenceTabLabels[activeEvidenceItem.kind]}</small>
                  <strong>{activeEvidenceItem.title}</strong>
                </span>
                <p>{activeEvidenceItem.kind === "camera" && !fixturePresentation
                  ? "影像內容不可用；調閱目的紀錄不代表存取授權。" : activeEvidenceItem.summary}</p>
                <dl>
                  <div>
                    <dt>來源</dt>
                    <dd>{activeEvidenceItem.sourceLabel}</dd>
                  </div>
                  <div>
                    <dt>信心度</dt>
                    <dd>{sourceEvidenceConfidence(activeEvidenceItem)}</dd>
                  </div>
                  <div>
                    <dt>時間</dt>
                    <dd>{formatCompactDateTime(activeEvidenceItem.occurredAt)}</dd>
                  </div>
                </dl>
                {activeEvidenceItem.kind === "camera" && (activeEvidenceItem.lockedReason || !fixturePresentation) ? (
                  <button onClick={() => openIssueWorkflow("cameraPurpose")} type="button">
                    {fixturePresentation ? "輸入調閱目的以檢視" : hasCameraPurposeRecord(activeEvidenceItem, issue, activeAuditEvents)
                      ? "更新調閱目的" : "填寫調閱目的"}
                  </button>
                ) : null}
              </div>
            ) : null}

            {activeEvidenceTab === "forecastOps" ? (fixturePresentation ? (
              <div className={styles.forecastChartSection} role="tabpanel" id="store-evidence-panel" aria-labelledby="store-evidence-tab-forecastOps" tabIndex={0}>
              <h4>28 天門市營運營收預測與異常帶 (Forecast Band Chart)</h4>
              <svg
                width="100%"
                height={chartHeight}
                viewBox={`0 0 ${chartWidth} ${chartHeight}`}
                style={{ background: "#111a2e", borderRadius: "8px", padding: "8px" }}
              >
                <defs>
                  <linearGradient id="bandGrad" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stopColor="#3b82f6" stopOpacity="0.25" />
                    <stop offset="100%" stopColor="#3b82f6" stopOpacity="0.05" />
                  </linearGradient>
                </defs>

                {/* Grid Lines */}
                <line x1={paddingX} y1={chartParams.getY(chartParams.minY)} x2={chartWidth - paddingX} y2={chartParams.getY(chartParams.minY)} stroke="#2a3b5c" strokeWidth="1" />
                <line x1={paddingX} y1={chartParams.getY((chartParams.maxY + chartParams.minY) / 2)} x2={chartWidth - paddingX} y2={chartParams.getY((chartParams.maxY + chartParams.minY) / 2)} stroke="#2a3b5c" strokeDasharray="3,3" />
                <line x1={paddingX} y1={chartParams.getY(chartParams.maxY)} x2={chartWidth - paddingX} y2={chartParams.getY(chartParams.maxY)} stroke="#2a3b5c" strokeWidth="1" />

                {/* Prediction Band Area */}
                <path d={chartParams.bandPath} fill="url(#bandGrad)" />

                {/* P50 Median Forecast Line */}
                <path d={chartParams.p50Path} fill="none" stroke="#3b82f6" strokeWidth="2" strokeDasharray="4,4" />

                {/* Actual Revenue Line */}
                <path d={chartParams.actualPath} fill="none" stroke="#10b981" strokeWidth="2.5" />

                {/* Today vertical indicator */}
                <line x1={chartParams.getX(13)} y1={paddingY} x2={chartParams.getX(13)} y2={chartHeight - paddingY} stroke="#ef4444" strokeWidth="1.5" strokeDasharray="3,3" />
                <text x={chartParams.getX(13)} y={paddingY - 5} fill="#ef4444" fontSize="10" textAnchor="middle" fontWeight="bold">Today</text>

                {/* Pulse circle on Today Actual value if exists */}
                {forecastData[13].actual !== undefined && (
                  <>
                    <circle cx={chartParams.getX(13)} cy={chartParams.getY(forecastData[13].actual!)} r="5" fill="#ef4444" />
                    <circle cx={chartParams.getX(13)} cy={chartParams.getY(forecastData[13].actual!)} r="10" fill="none" stroke="#ef4444" strokeWidth="1.5" opacity="0.7">

                    </circle>
                  </>
                )}

                {/* Y Axis text labels */}
                <text x={paddingX - 10} y={chartParams.getY(chartParams.maxY) + 4} fill="#8190a8" fontSize="9" textAnchor="end">{(chartParams.maxY / 1000).toFixed(0)}k</text>
                <text x={paddingX - 10} y={chartParams.getY((chartParams.maxY + chartParams.minY) / 2) + 4} fill="#8190a8" fontSize="9" textAnchor="end">{((chartParams.maxY + chartParams.minY) / 2000).toFixed(0)}k</text>
                <text x={paddingX - 10} y={chartParams.getY(chartParams.minY) + 4} fill="#8190a8" fontSize="9" textAnchor="end">{(chartParams.minY / 1000).toFixed(0)}k</text>

                {/* X Axis text labels */}
                <text x={chartParams.getX(0)} y={chartHeight - 4} fill="#8190a8" fontSize="9" textAnchor="middle">D-14</text>
                <text x={chartParams.getX(7)} y={chartHeight - 4} fill="#8190a8" fontSize="9" textAnchor="middle">D-7</text>
                <text x={chartParams.getX(13)} y={chartHeight - 4} fill="#ef4444" fontSize="9" textAnchor="middle" fontWeight="bold">Today</text>
                <text x={chartParams.getX(20)} y={chartHeight - 4} fill="#8190a8" fontSize="9" textAnchor="middle">D+7</text>
                <text x={chartParams.getX(27)} y={chartHeight - 4} fill="#8190a8" fontSize="9" textAnchor="middle">D+14</text>
              </svg>
              <div className={styles.chartLegend}>
                <span className={styles.legendItem}><i style={{ background: "rgba(59, 130, 246, 0.25)" }} /> P10-P90 預測帶</span>
                <span className={styles.legendItem}><i style={{ borderTop: "2px dashed #3b82f6" }} /> P50 預測中位數</span>
                <span className={styles.legendItem}><i style={{ borderTop: "2px solid #10b981" }} /> 實際營收 (實際跌破預測帶)</span>
              </div>
              </div>
            ) : (
              <StoreOpsForecastView read={forecastRead} storeId={issue.storeId} showQuality={false} />
            )) : null}

          </section>
          </>) : null}
          {readOnlyStores.map((store) => {
            const labels = nativeStoreLabels(store.nativeSummary, store.id);
            return <section className={styles.storeStrip} key={store.id} aria-label={`${store.id} 門市唯讀資訊`}>
              <span><small>門市（唯讀）</small><strong>{store.id} · {store.name}</strong></span>
              <span><small>型態</small><strong>{labels.format}</strong></span>
              <span><small>機台</small><strong title={labels.machineDescription}>{labels.machines}</strong></span>
              <span><small>今日營收</small><strong>不可用</strong></span>
              <span><small>FORECASTOPS 四燈</small><strong className={styles.storeLightRow}>
                {storeHealthDimensions.map((dimension) => {
                  const status = store.lights[dimension];
                  const slot = store.healthAvailability?.lights?.[dimension];
                  const label = slot?.label ?? storeHealthDimensionLabels[dimension];
                  return (
                    <span data-status={status ?? undefined} data-dimension={slot?.dimension ?? dimension} key={dimension} title={slot?.message ?? undefined}>
                      {status !== null ? <i aria-hidden="true">{status === "green" ? "✓" : status === "red" ? "!" : "•"}</i> : null}
                      {label} {status === null ? "資料不可用" : lightStatusLabels[status]}
                    </span>
                  );
                })}
              </strong></span>
            </section>;
          })}
        </section>

        {hasActualIssue ? <aside className={styles.actionRail} aria-label="Action rail">
          <section>
            <h2>ACTION RAIL <span>下一步</span></h2>
            <dl>
              <div>
                <dt>狀態</dt>
                <dd>{getStatusLabel(issue.status)}</dd>
              </div>
              <div>
                <dt>Owner</dt>
                <dd>{issue.ownerName}</dd>
              </div>
              <div>
                <dt>SLA</dt>
                <dd>{formatSla(issue.slaDueAt)}</dd>
              </div>
              <div>
                <dt>期限</dt>
                <dd>{formatSlaDeadline(issue.slaDueAt)}</dd>
              </div>
            </dl>
            <button
              className={styles.primaryAction}
              onClick={() => handleActionClick(primaryActionLabel)}
              type="button"
            >
              {primaryActionLabel}
            </button>
            {secondaryActionLabels.slice(0, 1).map((label) => (
              <button
                key={label}
                className={styles.secondaryAction}
                onClick={() => handleActionClick(label)}
                type="button"
              >
                {label}
              </button>
            ))}
          </section>

          {secondaryActionLabels.length > 1 ? (
            <details className={styles.moreActions}>
              <summary>更多動作</summary>
              {secondaryActionLabels.slice(1).map((label) => (
                <button key={label} className={styles.secondaryAction} onClick={() => handleActionClick(label)} type="button">{label}</button>
              ))}
            </details>
          ) : null}

          <section>
            <h2>AUDIT TIMELINE <span>全部 →</span></h2>
            <div className={styles.auditMini}>
              {localAuditEvents.map((event) => (
                <p key={event.id}>
                  <time>{formatCompactDateTime(event.occurredAt)}</time>
                  <strong>{event.actorName}</strong> {event.message}
                </p>
              ))}
              {localAuditEvents.length === 0 && (
                <p style={{ color: "#8794aa", fontStyle: "italic" }}>目前尚無此事件的稽核日誌</p>
              )}
            </div>
          </section>
        </aside> : null}
      </div>
    </div>
  );
}
