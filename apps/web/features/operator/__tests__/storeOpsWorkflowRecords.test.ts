import { webcrypto } from "node:crypto";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { STORE_OPS_COMMAND_STATUS_LABELS, UPSTREAM_COMMAND_ACTION_LABELS, confirmsWorkflowRecord, hasExplicitWorkflowOffset, isUpstreamCommandAction, latestWorkflowRecord, normalizeWorkflowSubmission, storeOpsCommandEntries, type WorkflowRecord } from "../storeOpsWorkflowRecords";
import { digestRecord, nativeWorkflowRecordCases, reviewIssue, workflowReceiptForRecord } from "./storeOpsPersistedReviews.fixtures";
describe("actual native seven-action manual record contract", () => {
  beforeEach(() => vi.stubGlobal("crypto", webcrypto)); afterEach(() => vi.unstubAllGlobals());
  it.each(nativeWorkflowRecordCases)("accepts actual native $action model record/hash and submitted values", async row => {
    const receipt = workflowReceiptForRecord(reviewIssue, row.record); receipt.auditEvent.metadata.reviewRecordHash = row.recordHash;
    expect(latestWorkflowRecord(receipt.issue, row.action).latest).toEqual(row.record);
    expect(await confirmsWorkflowRecord(receipt, row.action, { issueId: reviewIssue.id, storeId: reviewIssue.storeId, ...row.payload }, row.record.correlationId, "key-original")).toBe(true);
  });
  it.each(nativeWorkflowRecordCases)("preserves actual native nullable $action fields without invented defaults", async row => {
    const record = row.nullableRecord, receipt = workflowReceiptForRecord(reviewIssue, record); receipt.auditEvent.metadata.reviewRecordHash = row.nullableRecordHash;
    expect(latestWorkflowRecord(receipt.issue, row.action).latest?.submission).toEqual(record.submission);
    const payload = row.action === "camera-purpose" ? { purpose: "明確目的", privacyAcknowledged: true } : {};
    expect(await confirmsWorkflowRecord(receipt, row.action, { issueId: reviewIssue.id, storeId: reviewIssue.storeId, ...payload }, record.correlationId, "key-original")).toBe(true);
  });
  it("refuses every forged operational truth flag", () => {
    for (const row of nativeWorkflowRecordCases) {
      const record = row.record as WorkflowRecord & Record<string, unknown>;
      for (const key of Object.keys(record).filter(k => /Status$|clockAdvanced/.test(k))) {
        expect(latestWorkflowRecord({ ...reviewIssue, workflowRecords: [{ ...record, [key]: key === "clockAdvanced" ? true : "completed" }] }, row.action).status, row.action + key).toBe("unavailable");
      }
    }
  });
  it("validates whole history, rejects foreign owner/duplicate/missing nullable key", () => {
    const a = nativeWorkflowRecordCases[0];
    expect(latestWorkflowRecord({ ...reviewIssue, workflowRecords: [{ ...a.record, storeId: "FOREIGN" }, nativeWorkflowRecordCases[1].record] }, "assign").status).toBe("unavailable");
    expect(latestWorkflowRecord({ ...reviewIssue, workflowRecords: [a.record, a.record] }, a.action).status).toBe("unavailable");
    const submission = { ...a.record.submission } as Record<string, unknown>; delete submission.notes;
    expect(latestWorkflowRecord({ ...reviewIssue, workflowRecords: [{ ...a.record, submission }] }, a.action).status).toBe("unavailable");
    expect(latestWorkflowRecord(reviewIssue, "triage").status).toBe("absent");
  });
  it("keeps exact action-specific native append order and original replay operation", async () => {
    const row = nativeWorkflowRecordCases.find(r => r.action === "escalate")!;
    const first = row.record, later = { ...first, id: "AUD-LATER", workflowAuditId: "AUD-LATER", submission: { ...first.submission, reason: "later reason" } } as WorkflowRecord;
    const receipt = workflowReceiptForRecord(reviewIssue, first); receipt.issue.workflowRecords = [first, nativeWorkflowRecordCases[1].record, later]; receipt.idempotentReplay = true;
    expect(latestWorkflowRecord(receipt.issue, row.action).latest?.id).toBe("AUD-LATER");
    expect(await confirmsWorkflowRecord(receipt, row.action, { issueId: reviewIssue.id, storeId: reviewIssue.storeId, ...row.payload }, "new-attempt-CID", "key-original")).toBe(true);
    expect(await confirmsWorkflowRecord(receipt, row.action, { issueId: reviewIssue.id, storeId: reviewIssue.storeId, ...row.payload, reason: "later reason" }, "new-attempt-CID", "key-original")).toBe(false);
  });
  it("refuses bare HTTP issue, wrong action/audit/key/CID/digest and shared-audit alias", async () => {
    const row = nativeWorkflowRecordCases[0], p = { issueId: reviewIssue.id, storeId: reviewIssue.storeId, ...row.payload };
    expect(await confirmsWorkflowRecord({ issue: reviewIssue }, row.action, p, row.record.correlationId, "key-original")).toBe(false);
    const receipt = workflowReceiptForRecord(reviewIssue, row.record);
    expect(await confirmsWorkflowRecord(receipt, row.action, p, "wrong-CID", "key-original")).toBe(false);
    expect(await confirmsWorkflowRecord(receipt, row.action, p, row.record.correlationId, "wrong-key")).toBe(false);
    receipt.auditEvent.metadata.reviewRecordHash = "0".repeat(64);
    expect(await confirmsWorkflowRecord(receipt, row.action, p, row.record.correlationId, "key-original")).toBe(false);
    receipt.auditEvent.metadata.reviewRecordHash = digestRecord(row.record); receipt.auditEvent.id = row.record.auditEventId;
    expect(await confirmsWorkflowRecord(receipt, row.action, p, row.record.correlationId, "key-original")).toBe(false);
  });
  it("distinguishes false from null, validates integer retention, and never infers a timezone", () => {
    const a = nativeWorkflowRecordCases.find(r => r.action === "actions")!;
    expect(normalizeWorkflowSubmission(a.action, a.payload).needEvidence).toBe(false);
    expect(normalizeWorkflowSubmission(a.action, {}).needEvidence).toBeNull();
    const c = nativeWorkflowRecordCases.find(r => r.action === "camera-purpose")!;
    expect(latestWorkflowRecord({ ...reviewIssue, workflowRecords: [{ ...c.record, submission: { ...c.record.submission, retentionHours: 1.5 } }] }, c.action).status).toBe("unavailable");
    expect(hasExplicitWorkflowOffset("2026-10-20 09:00:00.000900+08:00")).toBe(true);
    expect(hasExplicitWorkflowOffset("2026-10-20 09:00")).toBe(false);
    expect(hasExplicitWorkflowOffset("2026-10-20")).toBe(false);
    expect(hasExplicitWorkflowOffset("2026-10-20T09:00:00+00:00.5")).toBe(true);
  });
});
describe("upstream command ledger: refund and device commands", () => {
  const sha = "ab".repeat(32);
  const entry = (actionType: string, status: string, overrides: Record<string, unknown> = {}) => ({
    commandId: `AUD-${actionType}-${status}`, actionType, requestedAt: "2026-12-22T00:00:00+00:00",
    resultDeadlineAt: "2026-12-23T00:00:00+00:00", status, executionConfirmed: status === "succeeded",
    timeoutSource: status === "timeout" ? "upstream_reported" : null,
    resultRecordIds: ["AUD-R1"], upstreamConnection: "not_verified",
    latestResult: { id: "AUD-R1", resultStatus: status, reportedAt: "2026-12-22T00:05:00+00:00", recordedAt: "2026-12-22T00:05:01+00:00",
      upstreamReference: "SIM-1", receivedAfterDeadline: false, attachments: [{ id: "ATT-0001", contentSha256: sha }] },
    ...overrides,
  });
  it("accepts a persisted refund command request, matching the server action contract", () => {
    const a = nativeWorkflowRecordCases.find(r => r.action === "actions")!;
    const record = { ...a.record, submission: { ...a.record.submission, actionType: "refund" } } as WorkflowRecord;
    expect(latestWorkflowRecord({ ...reviewIssue, workflowRecords: [record] }, "actions").latest?.submission).toMatchObject({ actionType: "refund" });
    expect(isUpstreamCommandAction("refund")).toBe(true);
    expect(isUpstreamCommandAction("cleaningCheck")).toBe(false);
    expect(UPSTREAM_COMMAND_ACTION_LABELS.refund).toBe("退款");
  });
  it.each(["refund", "iotRestart"].flatMap(actionType => ["succeeded", "timeout", "unknown", "rejected"].map(status => ({ actionType, status }))))(
    "$actionType $status: only an upstream success reads as executed, the attachment hash reads back",
    ({ actionType, status }) => {
      const [parsed] = storeOpsCommandEntries({ "ISS-1": [entry(actionType, status)] }, "ISS-1")!;
      expect(parsed.executionConfirmed).toBe(status === "succeeded");
      expect(parsed.latestResult?.attachments).toEqual([{ id: "ATT-0001", contentSha256: sha }]);
      const label = STORE_OPS_COMMAND_STATUS_LABELS[parsed.status];
      if (status === "succeeded") expect(label).toContain("執行成功");
      else expect(label).not.toContain("成功");
    });
  it("keeps a requested command apart from an execution and reads an elapsed window as timeout", () => {
    const requested = entry("refund", "requested", { latestResult: null, resultRecordIds: [] });
    const elapsed = entry("iotRestart", "timeout", { latestResult: null, resultRecordIds: [], timeoutSource: "reply_window_elapsed" });
    const parsed = storeOpsCommandEntries({ "ISS-1": [requested, elapsed] }, "ISS-1")!;
    expect(parsed.map(row => [row.status, row.executionConfirmed])).toEqual([["requested", false], ["timeout", false]]);
    expect(STORE_OPS_COMMAND_STATUS_LABELS.requested).toContain("尚未確認執行");
  });
  it("refuses a ledger that claims success it does not have", () => {
    for (const forged of [
      entry("refund", "timeout", { executionConfirmed: true }),
      entry("refund", "unknown", { latestResult: { ...entry("refund", "unknown").latestResult, resultStatus: "succeeded" } }),
      entry("iotRestart", "rejected", { latestResult: null }),
      entry("refund", "succeeded", { latestResult: { ...entry("refund", "succeeded").latestResult, attachments: [{ id: "ATT-0001", contentSha256: "not-a-hash" }] } }),
      entry("cleaningCheck", "succeeded"),
    ]) expect(storeOpsCommandEntries({ "ISS-1": [forged] }, "ISS-1")).toBeNull();
    expect(storeOpsCommandEntries({ "ISS-1": [entry("refund", "unknown"), entry("refund", "unknown")] }, "ISS-1")).toBeNull();
    expect(storeOpsCommandEntries(undefined, "ISS-1")).toEqual([]);
    expect(storeOpsCommandEntries({ "ISS-2": [] }, "ISS-1")).toEqual([]);
    expect(storeOpsCommandEntries([], "ISS-1")).toBeNull();
  });
});
