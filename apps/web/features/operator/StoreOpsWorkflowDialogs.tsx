"use client";

import { createContext, useContext, useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { Button } from "./components";
import { useModalDialogBehavior } from "./network/useModalDialogBehavior";
import { operatorFixturesAllowed } from "./operatorDataMode";
import { OPERATOR_ROLE_IDS, type OperatorRoleId, type Severity } from "./types";
import { operatorSecurityHeaders } from "./operatorSecurityHeaders";
import { formatIssueDialogSubtitle } from "./storeOpsViewModel";
import styles from "./storeOpsWorkflows.module.css";
import { latestWorkflowRecord, confirmsWorkflowRecord, workflowActionForDialog, hasExplicitWorkflowOffset, type WorkflowRecord } from "./storeOpsWorkflowRecords";
import { latestOutcomeReview, latestReplyReview, confirmsSavedReview, type ReviewHistory, type StoredReviewSource } from "./storeOpsPersistedReviews";
import type {
  StoreOpsActionPayload,
  StoreOpsActionType,
  StoreOpsAssignPayload,
  StoreOpsCameraPurposePayload,
  StoreOpsChecklistStatus,
  StoreOpsEscalatePayload,
  StoreOpsEscalationTarget,
  StoreOpsEvidenceStrength,
  StoreOpsFieldReportPayload,
  StoreOpsFollowUpTarget,
  StoreOpsOutcomePayload,
  StoreOpsOutcomeStatus,
  StoreOpsReplyChannel,
  StoreOpsReplyDecision,
  StoreOpsReplyReviewPayload,
  StoreOpsTriageCategory,
  StoreOpsTriageDecision,
  StoreOpsTriagePayload,
  StoreOpsTransferPayload,
  StoreOpsUrgency,
  StoreOpsWorkflowCallbacks,
  StoreOpsWorkflowDialogType,
  StoreOpsWorkflowDialogsProps,
  StoreOpsWorkflowIssue,
  StoreOpsWorkflowPayloadBase,
  StoreOpsWorkflowSubmitEvent,
} from "./storeOpsWorkflowTypes";
import { STORE_OPS_REFRESH_EVENT } from "./storeOpsWorkflowTypes";

export type {
  StoreOpsActionPayload,
  StoreOpsActionType,
  StoreOpsAssignPayload,
  StoreOpsCameraPurposePayload,
  StoreOpsChecklistStatus,
  StoreOpsEscalatePayload,
  StoreOpsEscalationTarget,
  StoreOpsEvidenceStrength,
  StoreOpsFieldReportPayload,
  StoreOpsFollowUpTarget,
  StoreOpsOutcomePayload,
  StoreOpsOutcomeStatus,
  StoreOpsReplyChannel,
  StoreOpsReplyDecision,
  StoreOpsReplyReviewPayload,
  StoreOpsTriageCategory,
  StoreOpsTriageDecision,
  StoreOpsTriagePayload,
  StoreOpsTransferPayload,
  StoreOpsUrgency,
  StoreOpsWorkflowCallbacks,
  StoreOpsWorkflowDialogType,
  StoreOpsWorkflowDialogsProps,
  StoreOpsWorkflowIssue,
  StoreOpsWorkflowPayloadMap,
  StoreOpsWorkflowSubmitEvent,
} from "./storeOpsWorkflowTypes";

const fallbackIssue: StoreOpsWorkflowIssue = {
  id: "ISS-LOCAL-000",
  title: "Local fallback store ops issue",
  storeId: "store-local",
  storeName: "Fallback Store",
  status: "new",
  severity: "medium",
  source: "multiSignal",
  ownerRoleId: "opsLead",
  ownerName: "Store Ops Lead",
  slaDueAt: "2026-07-05 12:00",
  createdAt: "2026-07-05 08:00",
  updatedAt: "2026-07-05 08:20",
  evidenceIds: [],
  summary: "Fallback issue used when Store Ops workflow dialogs render before issue data is connected.",
};

const dialogMeta: Record<StoreOpsWorkflowDialogType, { eyebrow: string; title: string }> = {
  triage: { eyebrow: "Triage", title: "完成 Triage" },
  assign: { eyebrow: "Ownership", title: "指派負責人" },
  action: { eyebrow: "Execution", title: "建立處置" },
  fieldReport: { eyebrow: "Field Report", title: "提交現場回報" },
  outcome: { eyebrow: "Outcome", title: "成效判斷" },
  escalate: { eyebrow: "Escalation", title: "升級事件" },
  cameraPurpose: { eyebrow: "Evidence", title: "調閱 Camera 片段" },
  replyReview: { eyebrow: "Customer Reply", title: "回覆審查" },
  transfer: { eyebrow: "Handoff", title: "轉交事件" },
};

const dialogScreenLabels: Record<StoreOpsWorkflowDialogType, string> = {
  triage: "Dialog Triage",
  assign: "Dialog Assign",
  action: "Dialog Create Action",
  fieldReport: "Drawer Field Report",
  outcome: "Dialog Outcome Review",
  escalate: "Dialog Escalate",
  cameraPurpose: "Dialog Camera Purpose",
  replyReview: "Dialog Reply Review",
  transfer: "Dialog Transfer",
};

const roleLabels: Record<OperatorRoleId, string> = {
  opsLead: "營運主管",
  supportLead: "客服主管",
  facilitiesLead: "工務主任",
  marketingManager: "行銷主管",
  expansionManager: "展店主管",
  auditPm: "專案／稽核",
};

const roleOptions = OPERATOR_ROLE_IDS.map((roleId) => ({ label: roleLabels[roleId], value: roleId }));

const workflowActionEndpoints: Partial<Record<StoreOpsWorkflowDialogType, string>> = {
  triage: "triage",
  assign: "assign",
  action: "actions",
  fieldReport: "field-report",
  outcome: "outcome",
  escalate: "escalate",
  replyReview: "reply-review",
  transfer: "transfer",
};

async function submitStoreOpsWorkflow(
  event: StoreOpsWorkflowSubmitEvent,
  roleId: OperatorRoleId,
  idempotencyKey: string,
  securityHeaders: Record<string, string>,
) {
  const { type, payload } = event;
  const endpoint = type === "cameraPurpose" ? "camera-purpose" : workflowActionEndpoints[type];
  if (!endpoint) throw new Error("無法送出此處置。");
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), 20_000);
  try {
    const correlationId = `corr-store-ops-${crypto.randomUUID()}`;
    const response = await fetch(`/api/v1/operator/store-ops/issues/${encodeURIComponent(payload.issueId)}/${endpoint}`, {
      method: "POST",
      signal: controller.signal,
      headers: {
        "Content-Type": "application/json",
        "Idempotency-Key": idempotencyKey,
        "X-Correlation-ID": correlationId,
        ...securityHeaders,
      },
      body: JSON.stringify({ ...payload, actorRoleId: roleId, actorName: roleLabels[roleId] }),
    });
    if (!response.ok) throw new Error(`送出失敗（HTTP ${response.status}）。輸入已保留，請重試。`);
    const body = await response.json();
    if (body?.issue?.id !== payload.issueId) throw new Error("回應未確認此事件的處置結果。輸入已保留，請重試。");
    if ((type === "outcome" || type === "replyReview") && !await confirmsSavedReview(body, type, payload, correlationId, idempotencyKey)) {
      throw new Error("回應未確認已保存的審查紀錄。輸入已保留，請重試相同內容。");
    }
    const workflowAction = workflowActionForDialog(type);
    if (workflowAction && !await confirmsWorkflowRecord(body, workflowAction, payload, correlationId, idempotencyKey)) {
      throw new Error("回應未確認已保存的工作流程紀錄。輸入已保留，請重試相同內容。");
    }
    return { body, status: response.status };
  } catch (error) {
    if (error instanceof Error && (error.message.startsWith("送出失敗") || error.message.startsWith("回應未確認"))) throw error;
    throw new Error("尚未確認送出結果。輸入已保留；請重試相同內容以核對結果。");
  } finally {
    window.clearTimeout(timeout);
  }
}

const WorkflowSubmissionContext = createContext<(event: StoreOpsWorkflowSubmitEvent) => void>(() => {
  throw new Error("Store Ops submission requires its workflow panel");
});

function notifyWorkflowCallbacks(callbacks: StoreOpsWorkflowCallbacks | undefined, event: StoreOpsWorkflowSubmitEvent) {
  switch (event.type) {
    case "triage": callbacks?.onTriage?.(event.payload); break;
    case "assign": callbacks?.onAssign?.(event.payload); break;
    case "action": callbacks?.onCreateAction?.(event.payload); break;
    case "fieldReport": callbacks?.onFieldReport?.(event.payload); break;
    case "outcome": callbacks?.onOutcome?.(event.payload); break;
    case "escalate": callbacks?.onEscalate?.(event.payload); break;
    case "cameraPurpose": callbacks?.onCameraPurpose?.(event.payload); break;
    case "replyReview": callbacks?.onReplyReview?.(event.payload); break;
    case "transfer": callbacks?.onTransfer?.(event.payload); break;
  }
  callbacks?.onSubmit?.(event);
}

const severityOptions: Array<{ label: string; value: Severity }> = [
  { label: "Low", value: "low" },
  { label: "Medium", value: "medium" },
  { label: "High", value: "high" },
  { label: "Critical", value: "critical" },
];

export function StoreOpsWorkflowDialogs({
  activeDialog,
  callbacks,
  issue,
  onClose,
  onStorageFailure,
  browserStorageBlocked,
  commandScope,
  commandPrincipal,
  createAuthenticatedReadGuard,
}: StoreOpsWorkflowDialogsProps) {
  if (!activeDialog) {
    return null;
  }

  const fixturesAllowed = operatorFixturesAllowed();
  if (!issue && !fixturesAllowed) {
    return (
      <div className={styles.overlay}>
        <section
          aria-live="polite"
          className={styles.dialog}
          data-testid="store-ops-workflow-unavailable"
          role="alert"
        >
          <header className={styles.header}>
            <div className={styles.headerTitle}>
              <p className={styles.eyebrow}>Live data required</p>
              <h2>Store Ops workflow unavailable</h2>
            </div>
            <Button onClick={onClose} size="sm" variant="ghost">
              Close
            </Button>
          </header>
          <div className={styles.body}>
            <p>找不到 API issue record；Production 不會以 fallback issue 開啟工作流程。</p>
          </div>
        </section>
      </div>
    );
  }

  const effectiveIssue = issue ?? fallbackIssue;
  return <WorkflowPanel key={`${activeDialog}-${effectiveIssue.storeId}-${effectiveIssue.id}`} activeDialog={activeDialog} callbacks={callbacks} issue={effectiveIssue} onClose={onClose}
    onStorageFailure={onStorageFailure} browserStorageBlocked={browserStorageBlocked} commandScope={commandScope}
    commandPrincipal={commandPrincipal} createAuthenticatedReadGuard={createAuthenticatedReadGuard} />;
}

function WorkflowPanel({ activeDialog, callbacks, issue, onClose, onStorageFailure, browserStorageBlocked, commandScope, commandPrincipal, createAuthenticatedReadGuard }: WorkflowFormProps & { activeDialog: StoreOpsWorkflowDialogType }) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const busyRef = useRef(false);
  const ownerEpochRef = useRef(0);
  useEffect(() => { ownerEpochRef.current += 1; return () => { ownerEpochRef.current += 1; }; }, [issue.id, issue.storeId]);
  const intentRef = useRef<{ signature: string; key: string; scope?: string } | null>(null);
  const ownerScope = useRef(commandScope).current;
  const ownerPrincipal = useRef(commandPrincipal).current;
  const currentScope = useRef(commandScope); currentScope.current = commandScope;
  const contextBlocked = useRef(browserStorageBlocked); contextBlocked.current = browserStorageBlocked;
  const statusRef = useRef<HTMLParagraphElement | null>(null);
  const close = () => { if (!busyRef.current) onClose(); };
  const panelRef = useModalDialogBehavior({ dismissible: !pending, onClose: close });
  const meta = dialogMeta[activeDialog];
  const frameClass = activeDialog === "fieldReport" ? styles.drawer : styles.dialog;

  useEffect(() => {
    panelRef.current?.querySelector<HTMLElement>("input, select, textarea")?.focus();
  }, [panelRef]);
  useEffect(() => { if (pending || error) statusRef.current?.focus(); }, [pending, error]);

  async function submit(event: StoreOpsWorkflowSubmitEvent) {
    if (busyRef.current || contextBlocked.current) return;
    const reviewEpoch = ownerEpochRef.current;
    const stillOwnedReview = () => ownerEpochRef.current === reviewEpoch;
    const currentSession = createAuthenticatedReadGuard?.(() => stillOwnedReview()
      && !contextBlocked.current && ownerScope === commandScope && currentScope.current === commandScope);
    busyRef.current = true;
    setPending(true);
    setError(null);
    let result;
    try {
      if (ownerScope !== commandScope)
        throw new Error("登入範圍已變更。請返回原登入身分核對先前請求；輸入與原請求識別仍保留。");
      const readContext = () => {
        const storedRole = window.sessionStorage.getItem("oday.operator.role");
        const roleId = OPERATOR_ROLE_IDS.includes(storedRole as OperatorRoleId) ? storedRole as OperatorRoleId : "opsLead";
        return { roleId, headers: operatorSecurityHeaders(roleId) };
      };
      let context: ReturnType<typeof readContext>;
      try { context = readContext(); }
      catch {
        onStorageFailure?.(() => { readContext(); });
        throw new Error("瀏覽器無法核對操作狀態。輸入已保留，請先恢復此網站的儲存存取。");
      }
      if (intentRef.current && intentRef.current.scope !== commandScope)
        throw new Error("登入範圍已變更。請返回原登入身分核對先前請求；輸入與原請求識別仍保留。");
      const signature = JSON.stringify({ event, roleId: context.roleId });
      if (intentRef.current?.signature !== signature)
        intentRef.current = { signature, key: `idem-store-ops-${crypto.randomUUID()}`, scope: commandScope };
      if (currentSession && !await currentSession()) throw new Error("登入範圍尚未重新核對。輸入與原請求識別仍保留。");
      if (!stillOwnedReview() || contextBlocked.current || currentScope.current !== commandScope)
        throw new Error("登入範圍已變更。輸入與原請求識別仍保留。");
      result = await submitStoreOpsWorkflow(event, context.roleId, intentRef.current.key, { ...context.headers,
        ...(ownerPrincipal ? { "If-Actor-Match": ownerPrincipal.subject, "If-Tenant-Match": ownerPrincipal.tenantId } : {}) });
      if (currentSession && !await currentSession()) throw new Error("登入範圍尚未重新核對。輸入與原請求識別仍保留，尚未確認送出結果。");
    } catch (failure) {
      if (!stillOwnedReview()) return;
      setError(failure instanceof Error ? failure.message : "送出失敗，請重試。");
      busyRef.current = false;
      setPending(false);
      return;
    }
    if (!stillOwnedReview()) return;
    if (contextBlocked.current || currentScope.current !== commandScope) {
      setError("操作狀態尚未重新核對。輸入與原請求識別已保留，未確認送出結果。");
      busyRef.current = false; setPending(false); return;
    }
    // Only acknowledged writes notify consumers or dismiss the form.
    try {
      notifyWorkflowCallbacks(callbacks, event);
    } finally {
      window.dispatchEvent(new CustomEvent(STORE_OPS_REFRESH_EVENT, {
        detail: { ok: true, status: result.status, type: event.type, issueId: issue.id, body: result.body },
      }));
      busyRef.current = false;
      onClose();
    }
  }

  const scopeChanged = ownerScope !== commandScope;
  const dialogSubtitle = formatIssueDialogSubtitle(issue);
  return (
    <div className={styles.overlay} data-screen-label={dialogScreenLabels[activeDialog]}>
      <div ref={panelRef} aria-labelledby={`store-ops-workflow-${activeDialog}-title`}
        className={frameClass} data-workflow={activeDialog} role="dialog" aria-modal="true" aria-busy={pending}>
        <header className={styles.header} role="presentation">
          <div className={styles.headerTitle} style={{ flex: 1, flexWrap: "nowrap" }}>
            <h2 id={`store-ops-workflow-${activeDialog}-title`} style={{ flex: "none", whiteSpace: "nowrap" }}>{meta.title}</h2>
            {!scopeChanged && dialogSubtitle ? (
              <span
                className={styles.eyebrow}
                data-issue-id={issue.id}
                style={{ fontSize: "11px", minWidth: 0, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
                title={issue.id}
              >
                {dialogSubtitle}
              </span>
            ) : null}
          </div>
          <button aria-label="關閉對話框" className={styles.closeButton} disabled={pending} onClick={close} type="button">×</button>
        </header>
        {pending || error ? <p ref={statusRef} className={`${styles.submissionStatus} ${error ? styles.error : styles.notice}`}
          role={error ? "alert" : "status"} tabIndex={0}>{error ?? "正在送出，請稍候…"}</p> : null}
        {browserStorageBlocked || scopeChanged ? <p role="status">請先恢復並核對原登入範圍，再接續先前處理。輸入與原請求識別仍保留。</p> : null}
        <fieldset className={styles.submissionFields} disabled={pending || browserStorageBlocked || scopeChanged} hidden={scopeChanged}>
          <div className={styles.body}>
            <WorkflowSubmissionContext.Provider value={(event) => { void submit(event); }}>
              <DialogContent activeDialog={activeDialog} issue={issue} onClose={close} />
            </WorkflowSubmissionContext.Provider>
          </div>
        </fieldset>
      </div>
    </div>
  );
}

function DialogContent({
  activeDialog,
  callbacks,
  issue,
  onClose,
}: {
  activeDialog: StoreOpsWorkflowDialogType;
  callbacks?: StoreOpsWorkflowCallbacks;
  issue: StoreOpsWorkflowIssue;
  onClose: () => void;
}) {
  const key = `${activeDialog}-${issue.id}`;

  if (activeDialog === "triage") {
    return <TriageForm callbacks={callbacks} issue={issue} key={key} onClose={onClose} />;
  }
  if (activeDialog === "assign") {
    return <AssignForm callbacks={callbacks} issue={issue} key={key} onClose={onClose} />;
  }
  if (activeDialog === "action") {
    return <ActionForm callbacks={callbacks} issue={issue} key={key} onClose={onClose} />;
  }
  if (activeDialog === "fieldReport") {
    return <FieldReportForm callbacks={callbacks} issue={issue} key={key} onClose={onClose} />;
  }
  if (activeDialog === "outcome") {
    return <OutcomeForm callbacks={callbacks} issue={issue} key={key} onClose={onClose} />;
  }
  if (activeDialog === "escalate") {
    return <EscalateForm callbacks={callbacks} issue={issue} key={key} onClose={onClose} />;
  }
  if (activeDialog === "cameraPurpose") {
    return <CameraPurposeForm callbacks={callbacks} issue={issue} key={key} onClose={onClose} />;
  }
  if (activeDialog === "replyReview") {
    return <ReplyReviewForm callbacks={callbacks} issue={issue} key={key} onClose={onClose} />;
  }
  return <TransferForm callbacks={callbacks} issue={issue} key={key} onClose={onClose} />;
}

type WorkflowFormProps = {
  callbacks?: StoreOpsWorkflowCallbacks;
  issue: StoreOpsWorkflowIssue;
  onClose: () => void;
  onStorageFailure?: StoreOpsWorkflowDialogsProps["onStorageFailure"];
  browserStorageBlocked?: boolean;
  commandScope?: string;
  commandPrincipal?: StoreOpsWorkflowDialogsProps["commandPrincipal"];
  createAuthenticatedReadGuard?: StoreOpsWorkflowDialogsProps["createAuthenticatedReadGuard"];
};

function manualRoleOptions(value: string): Array<{ label: string; value: string }> {
  return OPERATOR_ROLE_IDS.includes(value as OperatorRoleId) ? roleOptions : [...roleOptions, { label: `${value}（原紀錄人工標籤）`, value }];
}

function SavedWorkflowNotice({ history }: { history: ReviewHistory<WorkflowRecord> }) {
  if (history.status === "unavailable") return <div className={styles.notice} role="status">已保存紀錄來源無法核對；未套用紀錄內容。</div>;
  if (history.status !== "available") return null;
  const record = history.latest;
  const meaning = {
    triage: "已保存人工研判；未快轉實際觀察計時。",
    assign: "已保存指派標籤；尚未驗證受派人的實際身分。",
    actions: "已保存處置方案；未執行設備命令，也未建立核准案件。",
    "field-report": "已保存回報文字與宣告檔名；回報人身分及附件實體尚未核驗。",
    escalate: "已保存升級與通知意圖；尚未送出通知或分派至其他工作台。",
    transfer: "已保存轉交標籤；未驗證受派人身分，也未建立訂閱。",
    "camera-purpose": "已保存調閱目的與稽核備註；不代表影片已下載或實際保留。",
  }[record.action];
  return <div className={styles.notice} aria-label="已保存工作流程紀錄">
    <strong>已保存工作流程紀錄</strong><br />{record.recordedAt} · {record.actorName || "名稱未提供"} · {record.actorEvidence === "authenticated_principal" ? "經登入身分保存" : "人工填報名稱（未驗證身分）"}<br />{meaning}
    {Object.values(record.submission).some(value => value === null) ? <><br />來源尚有未填欄位；請逐項確認本次輸入，表單建議值不代表既有紀錄。</> : null}
  </div>;
}

function TriageForm({ issue, onClose }: WorkflowFormProps) {
  const saved = latestWorkflowRecord(issue, "triage");
  const initial = saved.latest?.submission;
  const submitWorkflow = useContext(WorkflowSubmissionContext);
  const fixturesAllowed = operatorFixturesAllowed();
  const [severity, setSeverity] = useState<Severity>(initial?.severity ?? issue.severity);
  const [category, setCategory] = useState<StoreOpsTriageCategory>(initial?.category ?? "multiSignal");
  const [evidenceStrength, setEvidenceStrength] = useState<StoreOpsEvidenceStrength>(initial?.evidenceStrength ?? "usable");
  const [decision, setDecision] = useState<StoreOpsTriageDecision>(initial?.decision ?? "accept");
  const [observationWindow, setObservationWindow] = useState(initial?.observationWindow ?? "");
  const [needEvidence, setNeedEvidence] = useState(initial?.needEvidence ?? false);
  const [demoFastForward, setDemoFastForward] = useState(initial?.demoFastForward ?? false);
  const [notes, setNotes] = useState(initial?.notes ?? "");

  const [error, setError] = useState("");

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (saved.status === "unavailable") { setError("已保存紀錄來源無法核對，請重新載入事件。"); return; }
    const payload: StoreOpsTriagePayload = {
      ...basePayload(issue),
      severity,
      category,
      evidenceStrength,
      decision,
      observationWindow: observationWindow.trim(),
      needEvidence,
      demoFastForward,
      notes: notes.trim(),
    };
    submitWorkflow({ type: "triage", payload });
  }

  return (
    <form className={styles.form} onSubmit={submit}>
      <SavedWorkflowNotice history={saved} />
      <div className={styles.grid}>
        <SelectField<StoreOpsTriageCategory>
          label="Category"
          onChange={setCategory}
          options={[
            { label: "Service", value: "service" },
            { label: "Cleanliness", value: "cleanliness" },
            { label: "Staffing", value: "staffing" },
            { label: "Device", value: "device" },
            { label: "Payment", value: "payment" },
            { label: "Multi-signal", value: "multiSignal" },
          ]}
          value={category}
        />
        <SelectField<StoreOpsEvidenceStrength>
          label="Evidence strength"
          onChange={setEvidenceStrength}
          options={[
            { label: "Weak", value: "weak" },
            { label: "Usable", value: "usable" },
            { label: "Strong", value: "strong" },
          ]}
          value={evidenceStrength}
        />
        <TextAreaField className={styles.fullWidth} label="研判備註（選填）" onChange={setNotes} value={notes} />
      </div>
      <div className={styles.notice}>完成後狀態變更為「已分類」，下一步：指派負責人。此操作將寫入稽核紀錄。</div>
      <details className={styles.advanced}>
        <summary>進階研判與補證據</summary>
        <div className={styles.grid}>
        <SelectField<Severity> label="Severity" onChange={setSeverity} options={severityOptions} value={severity} />
        <SelectField<StoreOpsTriageDecision>
          label="Decision"
          onChange={setDecision}
          options={[
            { label: "Accept triage", value: "accept" },
            { label: "Need evidence", value: "needEvidence" },
            ...((fixturesAllowed || initial?.decision === "fastForward")
              ? [{ label: "Demo fast-forward", value: "fastForward" as const }]
              : []),
          ]}
          value={decision}
        />
        <TextField label="Observation window" onChange={setObservationWindow} value={observationWindow} />
      </div>
      <div className={styles.checkGrid}>
        <CheckboxField
          checked={needEvidence}
          description="Return the issue to waiting evidence before assignment."
          label="Need evidence"
          onChange={setNeedEvidence}
        />
        {fixturesAllowed ? (
          <CheckboxField
            checked={demoFastForward}
            description="Allow the demo shell to move past observation timers."
            label="Demo fast-forward"
            onChange={setDemoFastForward}
          />
        ) : null}
      </div>
      </details>
      {error ? <div role="alert" className={styles.error}>{error}</div> : null}
      <DialogActions onCancel={onClose} primaryLabel="完成 Triage" />
    </form>
  );
}

function AssignForm({ issue, onClose }: WorkflowFormProps) {
  const saved = latestWorkflowRecord(issue, "assign");
  const initial = saved.latest?.submission;
  const submitWorkflow = useContext(WorkflowSubmissionContext);
  const [ownerRoleId, setOwnerRoleId] = useState(initial?.ownerRoleId ?? issue.ownerRoleId);
  const [ownerName, setOwnerName] = useState(initial?.ownerName ?? issue.ownerName);
  const [slaDueAt, setSlaDueAt] = useState(initial?.slaDueAt ?? issue.slaDueAt);
  const [handoffNote, setHandoffNote] = useState(initial?.handoffNote ?? "");

  const [error, setError] = useState("");

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (saved.status === "unavailable") { setError("已保存紀錄來源無法核對，請重新載入事件。"); return; }
    if (!hasExplicitWorkflowOffset(slaDueAt)) { setError("處理期限必須填寫含時區偏移的完整時間；不會自動推定時區。"); return; }
    const payload: StoreOpsAssignPayload = {
      ...basePayload(issue),
      ownerRoleId,
      ownerName: ownerName.trim(),
      slaDueAt: slaDueAt.trim(),
      handoffNote: handoffNote.trim(),
    };
    submitWorkflow({ type: "assign", payload });
  }

  return (
    <form className={styles.form} onSubmit={submit}>
      <SavedWorkflowNotice history={saved} />
      <div className={styles.grid}>
        <SelectField<string> label="Owner role" onChange={setOwnerRoleId} options={manualRoleOptions(ownerRoleId)} value={ownerRoleId} />
        <TextField label="Owner name" onChange={setOwnerName} required value={ownerName} />
        <TextField label="SLA due" onChange={setSlaDueAt} required value={slaDueAt} />
        <TextAreaField className={styles.fullWidth} label="Handoff note" onChange={setHandoffNote} value={handoffNote} />
      </div>
      {error ? <div role="alert" className={styles.error}>{error}</div> : null}
      <DialogActions onCancel={onClose} primaryLabel="Assign Owner" />
    </form>
  );
}

/** Actions executed by an upstream device or customer-service system (server: _UPSTREAM_COMMAND_RESULT_WINDOWS). */
const UPSTREAM_COMMAND_ACTION_TYPES: ReadonlySet<StoreOpsActionType> = new Set(["iotRestart", "remoteRestart", "customerCallback"]);

function ActionForm({ issue, onClose }: WorkflowFormProps) {
  const saved = latestWorkflowRecord(issue, "actions");
  const initial = saved.latest?.submission;
  const submitWorkflow = useContext(WorkflowSubmissionContext);
  const [actionType, setActionType] = useState<StoreOpsActionType>(initial?.actionType ?? "cleaningCheck");
  const [title, setTitle] = useState(initial?.title ?? `處理 ${issue.title}`);
  const [instructions, setInstructions] = useState(initial?.instructions ?? "");
  const [checklistItems, setChecklistItems] = useState(initial?.checklistItems?.join("\n") ?? "");
  const [needEvidence, setNeedEvidence] = useState(initial?.needEvidence ?? true);
  const [requiresApproval, setRequiresApproval] = useState(initial?.requiresApproval ?? false);
  const [observationWindow, setObservationWindow] = useState(initial?.observationWindow ?? "");
  const [remoteRestartAuditNote, setRemoteRestartAuditNote] = useState(initial?.remoteRestartAuditNote ?? "");
  const [error, setError] = useState("");

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (saved.status === "unavailable") { setError("已保存紀錄來源無法核對，請重新載入事件。"); return; }
    const auditNote = remoteRestartAuditNote.trim();
    if (actionType === "remoteRestart" && !auditNote) {
      setError("遠端重啟必須填寫稽核備註。");
      return;
    }

    const payload: StoreOpsActionPayload = {
      ...basePayload(issue),
      actionType,
      title: title.trim(),
      instructions: instructions.trim(),
      checklistItems: splitList(checklistItems),
      needEvidence,
      requiresApproval,
      observationWindow: observationWindow.trim(),
      remoteRestartAuditNote: auditNote || undefined,
    };
    submitWorkflow({ type: "action", payload });
  }

  return (
    <form className={styles.form} onSubmit={submit}>
      <SavedWorkflowNotice history={saved} />
      <div className={styles.grid}>
        <SelectField
          label="Action type"
          onChange={(value) => {
            setActionType(value);
            setError("");
          }}
          options={[
            { label: "Staff briefing", value: "staffBriefing" },
            { label: "Cleaning check", value: "cleaningCheck" },
            { label: "Customer callback", value: "customerCallback" },
            { label: "IoT restart", value: "iotRestart" },
            { label: "Approval request", value: "approvalRequest" },
            { label: "Remote restart", value: "remoteRestart" },
          ]}
          value={actionType}
        />
        <TextField label="Observation window" onChange={setObservationWindow} value={observationWindow} />
        <TextAreaField
          className={styles.fullWidth}
          hint="One item per line."
          label="Checklist"
          onChange={setChecklistItems}
          value={checklistItems}
        />
        {actionType === "remoteRestart" ? <TextAreaField
          className={styles.fullWidth}
          hint="Required when action type is Remote restart."
          label="Remote restart audit note"
          onChange={(value) => {
            setRemoteRestartAuditNote(value);
            setError("");
          }}
          value={remoteRestartAuditNote}
        /> : null}
        {UPSTREAM_COMMAND_ACTION_TYPES.has(actionType) ? <p className={`${styles.notice} ${styles.fullWidth}`} data-testid="store-ops-upstream-command-notice" role="note">
          送出只記錄命令申請，不代表已執行。執行結果以上游回覆回填為準；逾時、結果未知或被拒都不算成功。
        </p> : null}
      </div>
      <details className={styles.advanced}>
        <summary>處置標題與執行說明</summary>
        <div className={styles.grid}>
          <TextField className={styles.fullWidth} label="Action title" onChange={setTitle} required value={title} />
          <TextAreaField className={styles.fullWidth} label="Instructions" onChange={setInstructions} value={instructions} />
        </div>
      </details>
      <div className={styles.checkGrid}>
        <CheckboxField
          checked={needEvidence}
          description="Keep the action open until proof is attached."
          label="Need evidence"
          onChange={setNeedEvidence}
        />
        <CheckboxField
          checked={requiresApproval}
          description="Route completion to Govern before closure."
          label="Approval request"
          onChange={setRequiresApproval}
        />
      </div>
      {error ? <div role="alert" className={styles.error}>{error}</div> : null}
      <DialogActions onCancel={onClose} primaryLabel="Create Action" />
    </form>
  );
}

function FieldReportForm({ issue, onClose }: WorkflowFormProps) {
  const saved = latestWorkflowRecord(issue, "field-report");
  const initial = saved.latest?.submission;
  const submitWorkflow = useContext(WorkflowSubmissionContext);
  const [reportedBy, setReportedBy] = useState(initial?.reportedBy ?? issue.ownerName);
  const [observedAt, setObservedAt] = useState(initial?.observedAt ?? issue.updatedAt);
  const [summary, setSummary] = useState(initial?.summary ?? "");
  const [checklistStatus, setChecklistStatus] = useState<StoreOpsChecklistStatus>(initial?.checklistStatus ?? "complete");
  const [attachmentNames, setAttachmentNames] = useState(initial?.attachmentNames?.join("\n") ?? "");
  const [blocker, setBlocker] = useState(initial?.blocker ?? "");
  const [error, setError] = useState("");

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (saved.status === "unavailable") { setError("已保存紀錄來源無法核對，請重新載入事件。"); return; }
    if (!hasExplicitWorkflowOffset(observedAt)) { setError("觀察時間必須填寫含時區偏移的完整時間；不會自動推定時區。"); return; }
    const trimmedBlocker = blocker.trim();
    if (checklistStatus === "blocked" && !trimmedBlocker) {
      setError("受阻回報必須填寫阻礙說明。");
      return;
    }

    const payload: StoreOpsFieldReportPayload = {
      ...basePayload(issue),
      reportedBy: reportedBy.trim(),
      observedAt: observedAt.trim(),
      summary: summary.trim(),
      checklistStatus,
      attachmentNames: splitList(attachmentNames),
      blocker: trimmedBlocker || undefined,
    };
    submitWorkflow({ type: "fieldReport", payload });
  }

  return (
    <form className={styles.form} onSubmit={submit}>
      <SavedWorkflowNotice history={saved} />
      <div className={styles.grid}>
        <TextField label="Reported by" onChange={setReportedBy} required value={reportedBy} />
        <TextField label="Observed at" onChange={setObservedAt} required value={observedAt} />
        <SelectField
          label="Checklist status"
          onChange={(value) => {
            setChecklistStatus(value);
            setError("");
          }}
          options={[
            { label: "Complete", value: "complete" },
            { label: "Partial", value: "partial" },
            { label: "Blocked", value: "blocked" },
          ]}
          value={checklistStatus}
        />
        <TextAreaField
          className={styles.fullWidth}
          hint="Placeholder filenames are OK for this slice."
          label="Attachments"
          onChange={setAttachmentNames}
          value={attachmentNames}
        />
        <TextAreaField className={styles.fullWidth} label="Report summary" onChange={setSummary} required value={summary} />
        <TextAreaField
          className={styles.fullWidth}
          hint="Required when checklist status is blocked."
          label="Blocker"
          onChange={(value) => {
            setBlocker(value);
            setError("");
          }}
          value={blocker}
        />
      </div>
      {error ? <div role="alert" className={styles.error}>{error}</div> : null}
      <DialogActions onCancel={onClose} primaryLabel="Submit Report" />
    </form>
  );
}

function SavedReviewNotice({ kind, history }: { kind: "outcome" | "reply"; history: ReviewHistory<StoredReviewSource> }) {
  if (history.status === "unavailable") return <div className={styles.notice} role="status">已保存紀錄來源無法核對；未套用紀錄內容。</div>;
  if (history.status === "absent") return kind === "reply"
    ? <div className={styles.notice}>尚無已保存回覆；請核對客戶原文後自行撰寫。此流程只保存審查，不會發送回覆。</div>
    : null;
  const record = history.latest;
  return <div className={styles.notice} aria-label={kind === "reply" ? "已保存回覆審查" : "已保存成效判斷"}>
    <strong>{kind === "reply" ? "已保存回覆審查" : "已保存成效判斷"}</strong><br />
    {record.recordedAt} · {record.actorName || "名稱未提供"} · {record.actorEvidence === "authenticated_principal" ? "經登入身分保存" : "人工填報名稱（未驗證身分）"}<br />
    {kind === "reply" ? "尚未發送。發布勾選僅為意圖；此紀錄不是客戶原文或寄送證明。" : "此紀錄為人工判斷；不代表已取得量測數據或因果成效證據。"}
  </div>;
}

function OutcomeForm({ issue, onClose }: WorkflowFormProps) {
  const saved = latestOutcomeReview(issue);
  const initial = saved.latest?.submission;
  const submitWorkflow = useContext(WorkflowSubmissionContext);
  const [outcome, setOutcome] = useState<StoreOpsOutcomeStatus>(initial?.outcome ?? "effective");
  const [impactSummary, setImpactSummary] = useState(initial?.impactSummary ?? "");
  const [evidenceSummary, setEvidenceSummary] = useState(initial?.evidenceSummary ?? "");
  const [followUpTarget, setFollowUpTarget] = useState<StoreOpsFollowUpTarget>(initial?.followUpTarget ?? "storeOps");
  const [followUpAction, setFollowUpAction] = useState(initial?.followUpAction ?? "");
  const [closeIssue, setCloseIssue] = useState(initial?.closeIssue ?? true);
  const [error, setError] = useState("");
  const needsFollowUp = outcome === "ineffective" || outcome === "inconclusive";

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (saved.status === "unavailable") { setError("已保存紀錄來源無法核對，請重新載入事件。"); return; }
    if (!impactSummary.trim()) { setError("請填寫判斷理由。"); return; }
    const trimmedFollowUp = followUpAction.trim();
    if (needsFollowUp && !trimmedFollowUp) {
      setError("無效或無法判定時必須填寫後續行動。");
      return;
    }

    const payload: StoreOpsOutcomePayload = {
      ...basePayload(issue),
      outcome,
      impactSummary: impactSummary.trim(),
      evidenceSummary: evidenceSummary.trim(),
      closeIssue: needsFollowUp ? false : closeIssue,
      followUpTarget: needsFollowUp ? followUpTarget : undefined,
      followUpAction: trimmedFollowUp || undefined,
    };
    submitWorkflow({ type: "outcome", payload });
  }

  return (
    <form className={styles.form} onSubmit={submit}>
      <SavedReviewNotice kind="outcome" history={saved} />
      <div className={styles.grid}>
        <table className={`${styles.comparison} ${styles.fullWidth}`}>
          <caption>處置前後指標</caption>
          <thead><tr><th>指標</th><th>處置前</th><th>處置後</th></tr></thead>
          <tbody>{issue.outcomeMetrics?.length ? issue.outcomeMetrics.map((metric) => (
            <tr key={metric.label}><th scope="row">{metric.label}</th><td>{metric.before}</td><td>{metric.after}</td></tr>
          )) : <tr><td colSpan={3}>來源未提供處置前後指標，請核對證據後記錄判斷。</td></tr>}</tbody>
        </table>
        <ChoiceField<StoreOpsOutcomeStatus>
          label="成效判斷" value={outcome}
          onChange={(value) => { setOutcome(value); setError(""); }}
          options={[
            { label: "有效", description: "指標恢復營運門檻，可於審查後結案", value: "effective" },
            { label: "無效", description: "指標未改善，必須升級或延長，不可結案", value: "ineffective" },
            { label: "無法判定", description: "證據不足或干擾因素過多，需補證據或延長觀察", value: "inconclusive" },
          ]}
        />
        {needsFollowUp ? <SelectField<StoreOpsFollowUpTarget>
          label="Follow-up target"
          onChange={setFollowUpTarget}
          options={[
            { label: "Store Ops", value: "storeOps" },
            { label: "Growth", value: "growth" },
            { label: "Network", value: "network" },
            { label: "Govern", value: "govern" },
          ]}
          value={followUpTarget}
        /> : null}
        <TextAreaField className={styles.fullWidth} label="Impact summary" onChange={setImpactSummary} required value={impactSummary} />
        <TextAreaField className={styles.fullWidth} label="Evidence summary" onChange={setEvidenceSummary} value={evidenceSummary} />
        {needsFollowUp ? <TextAreaField
          className={styles.fullWidth}
          hint="Required for ineffective or inconclusive outcomes."
          label="Follow-up action"
          onChange={(value) => {
            setFollowUpAction(value);
            setError("");
          }}
          value={followUpAction}
        /> : null}
      </div>
      {!needsFollowUp ? <CheckboxField
        checked={closeIssue}
        description={needsFollowUp ? "Disabled in payload until follow-up is resolved." : "Allow callback owner to close the issue."}
        label="Close issue after review"
        onChange={setCloseIssue}
      /> : <div className={styles.notice}>無效或無法判定不可直接結案 — 請選擇後續行動。</div>}
      {error ? <div role="alert" className={styles.error}>{error}</div> : null}
      <DialogActions onCancel={onClose} primaryLabel="Submit Outcome" />
    </form>
  );
}

function EscalateForm({ issue, onClose }: WorkflowFormProps) {
  const saved = latestWorkflowRecord(issue, "escalate");
  const initial = saved.latest?.submission;
  const submitWorkflow = useContext(WorkflowSubmissionContext);
  const [target, setTarget] = useState<StoreOpsEscalationTarget>(initial?.target ?? "growth");
  const [urgency, setUrgency] = useState<StoreOpsUrgency>(initial?.urgency ?? "high");
  const [reason, setReason] = useState(initial?.reason ?? "");
  const [requestedOutcome, setRequestedOutcome] = useState(initial?.requestedOutcome ?? "");
  const [notifyOwner, setNotifyOwner] = useState(initial?.notifyOwner ?? true);

  const [error, setError] = useState("");

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (saved.status === "unavailable") { setError("已保存紀錄來源無法核對，請重新載入事件。"); return; }
    const payload: StoreOpsEscalatePayload = {
      ...basePayload(issue),
      target,
      urgency,
      reason: reason.trim(),
      requestedOutcome: requestedOutcome.trim(),
      notifyOwner,
    };
    submitWorkflow({ type: "escalate", payload });
  }

  return (
    <form className={styles.form} onSubmit={submit}>
      <SavedWorkflowNotice history={saved} />
      <div className={styles.grid}>
        <ChoiceField<StoreOpsEscalationTarget>
          label="升級目標" onChange={setTarget} value={target}
          options={[
            { label: "營收成長", description: "促銷、會員召回與營收改善", value: "growth" },
            { label: "展店與店網", description: "門市體質重估與店網方案", value: "network" },
            { label: "治理稽核", description: "跨部門核准與稽核檢討", value: "govern" },
          ]}
        />
        <TextAreaField className={styles.fullWidth} label="Escalation reason" onChange={setReason} required value={reason} />
      </div>
      <details className={styles.advanced}>
        <summary>緊急程度與通知設定</summary>
        <div className={styles.grid}>
        <SelectField<StoreOpsUrgency>
          label="Urgency"
          onChange={setUrgency}
          options={[
            { label: "Normal", value: "normal" },
            { label: "High", value: "high" },
            { label: "Critical", value: "critical" },
          ]}
          value={urgency}
        />
        <TextAreaField
          className={styles.fullWidth}
          label="Requested outcome"
          onChange={setRequestedOutcome}
          required
          value={requestedOutcome}
        />
      </div>
      <CheckboxField
        checked={notifyOwner}
        description="Include current owner in the callback payload."
        label="Notify current owner"
        onChange={setNotifyOwner}
      />
      </details>
      {error ? <div role="alert" className={styles.error}>{error}</div> : null}
      <DialogActions onCancel={onClose} primaryLabel="Escalate" />
    </form>
  );
}

function CameraPurposeForm({ issue, onClose }: WorkflowFormProps) {
  const saved = latestWorkflowRecord(issue, "camera-purpose");
  const initial = saved.latest?.submission;
  const submitWorkflow = useContext(WorkflowSubmissionContext);
  const [purpose, setPurpose] = useState(initial?.purpose ?? "");
  const [cameraLocation, setCameraLocation] = useState(initial?.cameraLocation ?? "");
  const [timeWindow, setTimeWindow] = useState(initial?.timeWindow ?? "");
  const [retentionHours, setRetentionHours] = useState(initial?.retentionHours ?? 24);
  const [privacyAcknowledged, setPrivacyAcknowledged] = useState(false);
  const [auditNote, setAuditNote] = useState(initial?.auditNote ?? "");
  const [error, setError] = useState("");

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (saved.status === "unavailable") { setError("已保存紀錄來源無法核對，請重新載入事件。"); return; }
    const trimmedPurpose = purpose.trim();
    if (!trimmedPurpose) {
      setError("必須填寫影像調閱目的。");
      return;
    }
    if (!privacyAcknowledged) {
      setError("必須確認隱私與稽核告知。");
      return;
    }

    const payload: StoreOpsCameraPurposePayload = {
      ...basePayload(issue),
      purpose: trimmedPurpose,
      cameraLocation: cameraLocation.trim(),
      timeWindow: timeWindow.trim(),
      retentionHours,
      privacyAcknowledged,
      auditNote: auditNote.trim(),
    };
    submitWorkflow({ type: "cameraPurpose", payload });
  }

  return (
    <form className={styles.form} onSubmit={submit}>
      <SavedWorkflowNotice history={saved} />
      <div className={styles.warning}>
        此調閱僅限場域事件確認，不含人臉辨識與身份追蹤。調閱者、目的、時段與保留時數將寫入稽核紀錄。
      </div>
      <div className={styles.grid}>
        <TextAreaField
          className={styles.fullWidth}
          hint="Required before any camera evidence can be opened."
          label="Purpose"
          onChange={(value) => {
            setPurpose(value);
            setError("");
          }}
          required
          value={purpose}
        />
        <TextAreaField className={styles.fullWidth} label="Audit note" onChange={setAuditNote} value={auditNote} />
      </div>
      <details className={styles.advanced}>
        <summary>調閱範圍與保留設定</summary>
        <div className={styles.grid}>
          <TextField label="Camera location" onChange={setCameraLocation} required value={cameraLocation} />
          <TextField label="Time window" onChange={setTimeWindow} required value={timeWindow} />
          <NumberField label="Retention hours" max={72} min={1} onChange={setRetentionHours} value={retentionHours} />
        </div>
      </details>
      <CheckboxField
        checked={privacyAcknowledged}
        description="I understand this access is logged and purpose-limited."
        label="Acknowledge privacy and audit warning"
        onChange={(value) => {
          setPrivacyAcknowledged(value);
          setError("");
        }}
      />
      {error ? <div role="alert" className={styles.error}>{error}</div> : null}
      <DialogActions onCancel={onClose} primaryLabel="Record Purpose" />
    </form>
  );
}

function ReplyReviewForm({ issue, onClose }: WorkflowFormProps) {
  const saved = latestReplyReview(issue);
  const initial = saved.latest?.submission;
  const submitWorkflow = useContext(WorkflowSubmissionContext);
  const [channel, setChannel] = useState<StoreOpsReplyChannel>(initial?.channel ?? "google");
  const [decision, setDecision] = useState<StoreOpsReplyDecision>(initial?.decision ?? "approve");
  const [draftReply, setDraftReply] = useState(initial?.draftReply ?? "");
  const [reviewerNote, setReviewerNote] = useState(initial?.reviewerNote ?? "");
  const [publishAfterApproval, setPublishAfterApproval] = useState(initial?.publishAfterApproval ?? false);
  const [error, setError] = useState("");
  const needsReason = decision === "return" || decision === "reject";

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (saved.status === "unavailable") { setError("已保存紀錄來源無法核對，請重新載入事件。"); return; }
    const trimmedNote = reviewerNote.trim();
    if (needsReason && !trimmedNote) {
      setError("退回或拒絕必須填寫審查備註。");
      return;
    }

    if (!draftReply.trim()) { setError("請填寫回覆內容。"); return; }
    if (publishAfterApproval && decision !== "approve") { setError("只有核准回覆可記錄核准後發布意圖。"); return; }

    const payload: StoreOpsReplyReviewPayload = {
      ...basePayload(issue),
      channel,
      decision,
      draftReply: draftReply.trim(),
      reviewerNote: trimmedNote || undefined,
      publishAfterApproval,
    };
    submitWorkflow({ type: "replyReview", payload });
  }

  return (
    <form className={styles.form} onSubmit={submit}>
      <div className={styles.notice}><strong>事件摘要</strong><br />{issue.summary}</div>
      <SavedReviewNotice kind="reply" history={saved} />
      <TextAreaField label="Draft reply" onChange={setDraftReply} required value={draftReply} />
      <details className={styles.advanced} open={needsReason || undefined}>
        <summary>回覆管道與審查設定</summary>
        <div className={styles.grid}>
        <SelectField<StoreOpsReplyChannel>
          label="Reply channel"
          onChange={setChannel}
          options={[
            { label: "Google review", value: "google" },
            { label: "Customer service", value: "customerService" },
          ]}
          value={channel}
        />
        <SelectField
          label="Decision"
          onChange={(value) => {
            setDecision(value);
            setError("");
          }}
          options={[
            { label: "Approve", value: "approve" },
            { label: "Return", value: "return" },
            { label: "Reject", value: "reject" },
          ]}
          value={decision}
        />
        <TextAreaField
          className={styles.fullWidth}
          hint="Required for return or reject."
          label="Reviewer note"
          onChange={(value) => {
            setReviewerNote(value);
            setError("");
          }}
          value={reviewerNote}
        />
      </div>
      <CheckboxField
        checked={publishAfterApproval}
        description="僅保存核准後發布意圖；此流程不會發送回覆。"
        label="Publish after approval"
        onChange={setPublishAfterApproval}
      />
      </details>
      {error ? <div role="alert" className={styles.error}>{error}</div> : null}
      <DialogActions onCancel={onClose} primaryLabel="Submit Review" />
    </form>
  );
}

function TransferForm({ issue, onClose }: WorkflowFormProps) {
  const saved = latestWorkflowRecord(issue, "transfer");
  const initial = saved.latest?.submission;
  const submitWorkflow = useContext(WorkflowSubmissionContext);
  const [targetRoleId, setTargetRoleId] = useState(initial?.targetRoleId ?? "supportLead");
  const [targetOwnerName, setTargetOwnerName] = useState(initial?.targetOwnerName ?? "");
  const [reason, setReason] = useState(initial?.reason ?? "");
  const [handoffNote, setHandoffNote] = useState(initial?.handoffNote ?? "");
  const [keepWatching, setKeepWatching] = useState(initial?.keepWatching ?? true);

  const [error, setError] = useState("");

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (saved.status === "unavailable") { setError("已保存紀錄來源無法核對，請重新載入事件。"); return; }
    const payload: StoreOpsTransferPayload = {
      ...basePayload(issue),
      targetRoleId,
      targetOwnerName: targetOwnerName.trim(),
      reason: reason.trim(),
      handoffNote: handoffNote.trim(),
      keepWatching,
    };
    submitWorkflow({ type: "transfer", payload });
  }

  return (
    <form className={styles.form} onSubmit={submit}>
      <SavedWorkflowNotice history={saved} />
      <div className={styles.grid}>
        <SelectField<string> label="Target role" onChange={setTargetRoleId} options={manualRoleOptions(targetRoleId)} value={targetRoleId} />
        <TextField label="Target owner" onChange={setTargetOwnerName} required value={targetOwnerName} />
        <TextAreaField className={styles.fullWidth} label="Transfer reason" onChange={setReason} required value={reason} />
        <TextAreaField className={styles.fullWidth} label="Handoff note" onChange={setHandoffNote} value={handoffNote} />
      </div>
      <CheckboxField
        checked={keepWatching}
        description="Keep the source team subscribed to updates."
        label="Keep watching"
        onChange={setKeepWatching}
      />
      {error ? <div role="alert" className={styles.error}>{error}</div> : null}
      <DialogActions onCancel={onClose} primaryLabel="Transfer" />
    </form>
  );
}

// Translate display text only; API enum values and payload contracts stay unchanged.
const workflowCopy: Record<string, string> = {
  "Severity": "嚴重度", "Category": "根因分類", "Evidence strength": "信心度", "Decision": "審查決策",
  "Low": "低", "Medium": "中", "High": "高", "Critical": "嚴重",
  "Service": "客服流程", "Cleanliness": "清潔品質", "Staffing": "人力配置", "Device": "設備故障", "Payment": "支付金流", "Multi-signal": "多來源訊號",
  "Weak": "低 — 證據不足", "Usable": "中 — 需現場確認", "Strong": "高 — 多來源證據一致",
  "Accept triage": "接受研判", "Need evidence": "需補證據", "Demo fast-forward": "示範快轉", "Observation window": "觀察窗",
  "Return the issue to waiting evidence before assignment.": "指派前先將事件退回待補證據。",
  "Allow the demo shell to move past observation timers.": "僅示範模式可略過觀察計時。",
  "Owner role": "負責角色", "Owner name": "負責人", "SLA due": "處理期限", "Handoff note": "交辦備註（選填）", "Assign Owner": "確認指派",
  "Action type": "處置類型", "Action title": "處置標題", "Instructions": "執行說明", "Checklist": "檢查清單", "One item per line.": "每行一項。",
  "Staff briefing": "人員交辦", "Cleaning check": "清潔加強", "Customer callback": "客服回訪", "IoT restart": "設備重啟", "Approval request": "需核准", "Remote restart": "遠端重啟",
  "Remote restart audit note": "遠端重啟稽核備註", "Required when action type is Remote restart.": "遠端重啟時必填。",
  "Keep the action open until proof is attached.": "附上證據後才可完成處置。", "Route completion to Govern before closure.": "結案前先送治理核准。", "Create Action": "建立處置",
  "Reported by": "回報人", "Observed at": "觀察時間", "Checklist status": "清單狀態", "Complete": "已完成", "Partial": "部分完成", "Blocked": "受阻",
  "Attachments": "附件", "Placeholder filenames are OK for this slice.": "填寫附件檔名。", "Report summary": "回報摘要", "Blocker": "阻礙說明", "Required when checklist status is blocked.": "受阻時必填。", "Submit Report": "送出回報",
  "Outcome": "成效判斷", "Effective": "有效", "Ineffective": "無效", "Inconclusive": "無法判定", "Follow-up target": "後續工作台", "Follow-up action": "後續行動",
  "Store Ops": "門市營運", "Growth": "營收成長", "Network": "展店與店網", "Govern": "治理稽核", "Impact summary": "判斷理由", "Evidence summary": "證據核對摘要",
  "Required for ineffective or inconclusive outcomes.": "無效或無法判定時必填。", "Close issue after review": "審查後結案",
  "Disabled in payload until follow-up is resolved.": "後續行動未解決前不得結案。", "Allow callback owner to close the issue.": "允許負責人於審查後結案。", "Submit Outcome": "送出成效判斷",
  "Target workspace": "升級目標", "Urgency": "緊急程度", "Normal": "一般", "Escalation reason": "升級理由", "Requested outcome": "期望結果",
  "Notify current owner": "通知目前負責人", "Include current owner in the callback payload.": "一併通知目前負責人。", "Escalate": "確認升級",
  "Purpose": "調閱目的（必填）", "Required before any camera evidence can be opened.": "調閱影像前必須填寫。", "Camera location": "攝影機位置", "Time window": "調閱時段", "Retention hours": "保留時數", "Audit note": "稽核備註",
  "Acknowledge privacy and audit warning": "確認隱私與稽核告知", "I understand this access is logged and purpose-limited.": "我了解此次調閱限於所填目的並留下紀錄。", "Record Purpose": "記錄目的並檢視",
  "Reply channel": "回覆管道", "Google review": "Google 評價", "Customer service": "客服案件", "Approve": "核准", "Return": "退回", "Reject": "拒絕", "Draft reply": "回覆內容（可編輯）", "Reviewer note": "審查備註",
  "Required for return or reject.": "退回或拒絕時必填。", "Publish after approval": "核准後發布", "Callback payload marks this as ready for Google reply publish.": "僅在核准後標記為可發布。", "Submit Review": "送出回覆審查",
  "Target role": "接手角色", "Target owner": "接手負責人", "Transfer reason": "轉交理由", "Keep watching": "持續追蹤", "Keep the source team subscribed to updates.": "原團隊繼續接收更新。", "Transfer": "確認轉交",
};
function workflowText(value: string) { return workflowCopy[value] ?? value; }

function DialogActions({ onCancel, primaryLabel }: { onCancel: () => void; primaryLabel: string }) {
  return (
    <div className={styles.actions}>
      <Button onClick={onCancel} variant="secondary">
        取消
      </Button>
      <Button type="submit" variant="primary">
        {workflowText(primaryLabel)}
      </Button>
    </div>
  );
}

function TextField({
  className,
  hint,
  label,
  onChange,
  required,
  value,
}: {
  className?: string;
  hint?: string;
  label: string;
  onChange: (value: string) => void;
  required?: boolean;
  value: string;
}) {
  return (
    <label className={className ? `${styles.field} ${className}` : styles.field}>
      <span>{workflowText(label)}</span>
      <input onChange={(event) => onChange(event.target.value)} required={required} value={value} />
      {hint ? <small>{workflowText(hint)}</small> : null}
    </label>
  );
}

function NumberField({
  label,
  max,
  min,
  onChange,
  value,
}: {
  label: string;
  max?: number;
  min?: number;
  onChange: (value: number) => void;
  value: number;
}) {
  return (
    <label className={styles.field}>
      <span>{workflowText(label)}</span>
      <input
        max={max}
        min={min}
        onChange={(event) => onChange(Number(event.target.value))}
        required
        type="number"
        value={value}
      />
    </label>
  );
}

function TextAreaField({
  className,
  hint,
  label,
  onChange,
  required,
  value,
}: {
  className?: string;
  hint?: string;
  label: string;
  onChange: (value: string) => void;
  required?: boolean;
  value: string;
}) {
  return (
    <label className={className ? `${styles.field} ${className}` : styles.field}>
      <span>{workflowText(label)}</span>
      <textarea data-autofocus onChange={(event) => onChange(event.target.value)} required={required} value={value} />
      {hint ? <small>{workflowText(hint)}</small> : null}
    </label>
  );
}

function SelectField<TValue extends string>({
  label,
  onChange,
  options,
  value,
}: {
  label: string;
  onChange: (value: TValue) => void;
  options: Array<{ label: string; value: TValue }>;
  value: TValue;
}) {
  return (
    <label className={styles.field}>
      <span>{workflowText(label)}</span>
      <select data-autofocus onChange={(event) => onChange(event.target.value as TValue)} value={value}>
        {options.map((option) => (
          <option key={option.value} value={option.value}>
            {workflowText(option.label)}
          </option>
        ))}
      </select>
    </label>
  );
}

function ChoiceField<TValue extends string>({ label, onChange, options, value }: {
  label: string;
  onChange: (value: TValue) => void;
  options: Array<{ label: string; description: string; value: TValue }>;
  value: TValue;
}) {
  return <fieldset className={`${styles.choices} ${styles.fullWidth}`}>
    <legend>{label}</legend>
    {options.map((option) => <label key={option.value} data-selected={value === option.value}>
      <input data-autofocus type="radio" name={label} checked={value === option.value} onChange={() => onChange(option.value)} />
      <span><strong>{option.label}</strong><small>{option.description}</small></span>
    </label>)}
  </fieldset>;
}

function CheckboxField({
  checked,
  description,
  label,
  onChange,
}: {
  checked: boolean;
  description?: string;
  label: string;
  onChange: (value: boolean) => void;
}) {
  return (
    <label className={styles.checkbox}>
      <input checked={checked} onChange={(event) => onChange(event.target.checked)} type="checkbox" />
      <span>
        {workflowText(label)}
        {description ? <small>{workflowText(description)}</small> : null}
      </span>
    </label>
  );
}

function basePayload(issue: StoreOpsWorkflowIssue): StoreOpsWorkflowPayloadBase {
  return {
    issueId: issue.id,
    issueTitle: issue.title,
    storeId: issue.storeId,
    storeName: issue.storeName,
  };
}

function splitList(value: string) {
  return value
    .split(/\n|,/)
    .map((item) => item.trim())
    .filter(Boolean);
}


