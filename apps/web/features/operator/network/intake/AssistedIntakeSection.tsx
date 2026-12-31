"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useRouter, usePathname, useSearchParams } from "next/navigation";
import { parseUrlState, serializeUrlState, intakePathSelection, buildInboxReturnHref, buildDurableDetailHref, intakeNavigationHash } from "./urlState";
import { parseInboxUrlState, serializeInboxUrlState, toIntakeInboxQuery, type IntakeInboxFilterState } from "./inboxUrlState";
import type {
  AssistedIntake,
  AssignmentReceipt,
  IntakeCorrectableField,
  IntakeFieldValue,
  IntakeInboxPage,
  IntakeInboxQuery,
  IntakeDecidePayload,
  JobReceipt,
  PromotionDecisionReceipt,
  SlaReceipt,
} from "@oday-plus/openapi-client";
import type { OperatorRoleId } from "../../navigation";
import { getOperatorRole } from "../../navigation";
import styles from "./intake.module.css";
import type { IntakeHeatZoneOptions } from "./AddListingFromUrlDialog";
import { ListingInboxIntakeView } from "./ListingInboxIntakeView";
import { IntakeDecisionDialog, type IntakeDecisionDraft } from "./IntakeDecisionDialog";
import { IntakeProcessingDetail } from "./IntakeProcessingDetail";
import { IntakeFieldFixDialog } from "./IntakeFieldFixDialog";
import type {
  PromotionRequestInput,
  PromotionReviewInput,
} from "./PromotionReviewPanel";
import type { ScoreReplayInput } from "./SiteScoreJobStatus";
import { TransferIntakeDialog, type TransferTargetOption } from "./TransferIntakeDialog";
import { PauseSlaDialog } from "./PauseSlaDialog";
import {
  buildIntakeClient,
  intakeApi,
  missingClientError,
  newIntakeActionIdempotencyKey,
  newCorrelationId,
  toIntakeApiError,
  type IntakeApiError,
} from "./intakeClient";
import { canPerform, canView } from "./intakePermissions";
import { operatorSubjectId } from "../../operatorSecurityHeaders";
import { isOperatorProductionMode } from "../../operatorDataMode";
import { DECISION_API_ACTION, type IntakeDecisionKind } from "./intakeTypes";
import type { IntakeUrlState } from "./types";
import type { TargetListingData } from "./ListingCompareTable";

// Container for the assisted listing intake slice (ODP-OC-R5-011).
//
// Owned layer  : intake queue state, dialog routing (incl. the #intake/<id>
//                deep link), and every write through the typed client.
// Not changing : the surrounding Listing Radar panel's own data flow.
//
// There is deliberately NO fixture fallback here. Other network panels may
// fall back to bundled fixtures in local/POC mode, but an intake queue records
// real human submissions and governance decisions. Showing synthetic rows in its
// place would present fabricated evidence, so an unreachable backend renders
// an explicit error state instead.

export function AssistedIntakeSection({
  activeRoleId,
  activeSubjectId,
  initialDialog,
  initialSelectedId,
  selectedHeatZoneId,
  canonicalIntakeAvailable = false,
  targetListings = [],
}: {
  activeRoleId: OperatorRoleId;
  activeSubjectId?: string;
  initialDialog?: IntakeUrlState["dialog"];
  initialSelectedId?: string;
  selectedHeatZoneId?: string;
  heatZoneOptions?: IntakeHeatZoneOptions;
  canonicalIntakeAvailable?: boolean;
  targetListings?: TargetListingData[];
}) {
  const router = useRouter();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const [sessionSubjectId, setSessionSubjectId] = useState<string | undefined>(
    activeSubjectId,
  );

  useEffect(() => {
    if (activeSubjectId) {
      setSessionSubjectId(activeSubjectId);
      return;
    }
    if (!isOperatorProductionMode()) return;

    let cancelled = false;
    void fetch("/auth/session", {
      headers: { accept: "application/json" },
      cache: "no-store",
    })
      .then(async (response) => {
        if (!response.ok) return null;
        return (await response.json()) as { subject?: string };
      })
      .then((payload) => {
        if (!cancelled && payload?.subject) {
          setSessionSubjectId(payload.subject);
        }
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [activeSubjectId]);

  const urlState = useMemo(() => parseUrlState(searchParams), [searchParams]);
  const durableRouteSelectedId = useMemo(() => intakePathSelection(pathname), [pathname]);

  const selectedId = durableRouteSelectedId !== undefined
    ? durableRouteSelectedId
    : (searchParams.has("selected") ? urlState.selectedId : initialSelectedId) ?? null;
  const dialog =
    (searchParams.has("dialog") ? urlState.dialog : initialDialog) ??
    (durableRouteSelectedId !== undefined ? "detail" : null);
  const fixFieldKey = urlState.fixFieldKey;
  const decisionKind = urlState.decisionKind as any;
  const asgKind = urlState.decisionKind === "transfer" ? "transfer" : urlState.decisionKind === "pause" ? "pause" : null;

  const [records, setRecords] = useState<AssistedIntake[]>([]);
  const [pageData, setPageData] = useState<IntakeInboxPage | undefined>();
  const queryString = searchParams.toString();
  const inboxFilters = useMemo(() => ({ ...parseInboxUrlState(new URLSearchParams(queryString)),
    selectedIntakeId: selectedId }), [queryString, selectedId]);
  const inboxQuery: IntakeInboxQuery = useMemo(() => toIntakeInboxQuery(inboxFilters, selectedHeatZoneId), [inboxFilters, selectedHeatZoneId]);
  const [loadState, setLoadState] = useState<"loading" | "ready" | "error">("loading");
  const [loadError, setLoadError] = useState<IntakeApiError | null>(null);
  const [detailLoadState, setDetailLoadState] = useState<"idle" | "loading" | "ready" | "error">("idle");
  const [otherCommandBusy, setBusy] = useState(false);
  const [actionError, setActionError] = useState<IntakeApiError | null>(null);
  const [toast, setToast] = useState<string | null>(null);
  const [assignmentReceipts, setAssignmentReceipts] = useState<Record<string, AssignmentReceipt>>({});
  const [slaReceipts, setSlaReceipts] = useState<Record<string, SlaReceipt>>({});
  const [transferTargets, setTransferTargets] = useState<{
    client: ReturnType<typeof buildIntakeClient>;
    assignmentId: string | null; version: number | null;
    options: TransferTargetOption[]; loading: boolean; error: string | null;
  }>({ client: null, assignmentId: null, version: null, options: [], loading: false, error: null });
  const [transferTargetsRefresh, setTransferTargetsRefresh] = useState(0);

  // ---- Candidate promotion saga (ODP-INTAKE-UX-PROMOTION-001) -------------
  // Receipts are keyed by intake id and only ever set from server responses:
  // the saga's state lives on the server, never optimistically here.
  const [promotionReceipts, setPromotionReceipts] = useState<Record<string, PromotionDecisionReceipt>>({});
  const [scoreJobs, setScoreJobs] = useState<Record<string, JobReceipt>>({});
  const [promotionBusy, setPromotionBusy] = useState(false);
  const [promotionError, setPromotionError] = useState<IntakeApiError | null>(null);
  const [promotionReplayed, setPromotionReplayed] = useState(false);
  const [gateSnapshots, setGateSnapshots] = useState<Record<string, string>>({});
  const [promotionHydration, setPromotionHydration] = useState<{
    intakeId: string | null;
    state: "idle" | "loading" | "ready";
  }>({ intakeId: null, state: "idle" });

  const navigationParams = useRef(new URLSearchParams(queryString));
  const observedQuery = useRef(queryString);
  if (observedQuery.current !== queryString) {
    observedQuery.current = queryString;
    navigationParams.current = new URLSearchParams(queryString);
  }
  const updateUrlState = useCallback((
    updates: Partial<typeof urlState>,
    historyMode: "push" | "replace" = "replace",
  ) => {
    const live = parseUrlState(navigationParams.current);
    const nextState = {
      ...live,
      selectedId: durableRouteSelectedId !== undefined ? durableRouteSelectedId
        : navigationParams.current.has("selected") ? live.selectedId : selectedId,
      dialog: navigationParams.current.has("dialog") ? live.dialog : dialog,
      ...updates,
    };
    const newParams = serializeUrlState(nextState, navigationParams.current);
    navigationParams.current = newParams;
    const hash = intakeNavigationHash(window.location.hash);
    router[historyMode](nextState.intakeKind === "canonical"
      ? buildInboxReturnHref(nextState, newParams, hash)
      : `${pathname}?${newParams.toString()}${hash}`, { scroll: false });
  }, [selectedId, dialog, pathname, router, durableRouteSelectedId]);
  const updateInboxFilters = useCallback((next: IntakeInboxFilterState) => {
    const params = serializeInboxUrlState(next, navigationParams.current);
    navigationParams.current = params;
    router.push(`${pathname}?${params.toString()}${window.location.hash}`, { scroll: false });
  }, [pathname, router]);

  const role = getOperatorRole(activeRoleId);
  const client = useMemo(
    () => buildIntakeClient(activeRoleId, sessionSubjectId),
    [activeRoleId, sessionSubjectId],
  );
  const activeClient = useRef(client);
  activeClient.current = client;
  // Object identity is an intent epoch: A -> B -> A creates a fresh scope.
  // A list omission or failed direct GET must not discard this exact draft.
  // `observed` is the case last read for this scope; it keeps the open dialog
  // mounted while the direct reader resolves a list that omits the case.
  const decisionScope = useMemo(() => ({
    client, activeRoleId, activeSubjectId, selectedId, decisionKind, dialog,
    command: null as {
      idempotencyKey: string; correlationId: string; ifMatch: string;
      payload: IntakeDecidePayload; record: AssistedIntake;
    } | null,
    observed: null as AssistedIntake | null,
  }), [client, activeRoleId, activeSubjectId, selectedId, decisionKind, dialog]);
  const currentDecisionScope = useRef<typeof decisionScope | null>(decisionScope);
  currentDecisionScope.current = decisionScope;
  useEffect(() => {
    currentDecisionScope.current = decisionScope;
    return () => {
      if (currentDecisionScope.current === decisionScope) currentDecisionScope.current = null;
    };
  }, [decisionScope]);
  const [decisionDraft, setDecisionDraft] = useState<(IntakeDecisionDraft & {
    scope: typeof decisionScope;
  }) | null>(null);
  const [pendingDecision, setPendingDecision] = useState<typeof decisionScope | null>(null);
  const [decisionError, setDecisionError] = useState<{
    scope: typeof decisionScope; error: IntakeApiError;
  } | null>(null);
  const busy = otherCommandBusy || pendingDecision === decisionScope;
  // Old add links and the Inbox button enter the same native URL form. There
  // is no legacy writer fallback when the account-bound reader is unavailable.
  useEffect(() => {
    if (dialog !== "add" || urlState.intakeKind || !canonicalIntakeAvailable || !canPerform("submit", activeRoleId) || busy) return;
    updateUrlState({ intakeKind: "canonical", canonicalCursor: "", selectedId: null,
      dialog: "add", fixFieldKey: null, decisionKind: null, receiptId: null });
  }, [dialog, urlState.intakeKind, canonicalIntakeAvailable, activeRoleId, busy, updateUrlState]);
  const currentDecisionDraft = decisionDraft?.scope === decisionScope
    ? decisionDraft : { reason: "", riskAcknowledged: false };
  const commandContext = JSON.stringify([selectedId, dialog, asgKind]);
  const activeCommandContext = useRef({ value: commandContext, generation: 0 });
  if (activeCommandContext.current.value !== commandContext) {
    activeCommandContext.current = { value: commandContext, generation: activeCommandContext.current.generation + 1 };
  }
  const resourceIntents = useRef(new Map<string, {
    key: string; correlationId: string; version: number; conflict: boolean;
  }>());
  const resourceCommandPending = useRef(false);
  const retryKeys = useRef(new Map<string, string>());
  const refreshGeneration = useRef(0);
  const recordsClient = useRef<typeof client>(null);
  const correctionKeyRef = useRef<string | null>(null);
  const assistedEntryKeyRef = useRef<string | null>(null);

  const refresh = useCallback(async () => {
    // Keep the Inbox invoker mounted beneath native collection/add dialogs,
    // but never resolve native navigation through the legacy list reader.
    // Drop cached rows rather than exposing an old resource/context on return.
    if (urlState.intakeKind) {
      setRecords([]);
      setPageData(undefined);
      setLoadState("loading");
      setLoadError(null);
      return;
    }
    // A role without listing:VIEW would get a guaranteed 403. That is a
    // permission state, not a failure, so don't issue the request at all.
    if (!canView(activeRoleId)) return;
    if (!client) {
      setLoadState("error");
      setLoadError(missingClientError());
      return;
    }
    setLoadState("loading");
    const generation = ++refreshGeneration.current;
    const result = await intakeApi.list(client, inboxQuery);
    if (generation !== refreshGeneration.current || client !== activeClient.current) return;
    if (result.ok) {
      recordsClient.current = client;
      setRecords((current) => {
        // Only the detail view retains an off-page selection. Command dialogs
        // must resolve list omissions through the direct reader; the parent's
        // decision scope retains the open dialog, draft and same-key retry.
        if (dialog !== "detail" || !selectedId) return result.value.items;
        if (result.value.items.some((item) => item.id === selectedId)) {
          return result.value.items;
        }
        const durableSelection = current.find((item) => item.id === selectedId);
        return durableSelection
          ? [durableSelection, ...result.value.items]
          : result.value.items;
      });
      setPageData(result.value);
      setLoadState("ready");
      setLoadError(null);
    } else {
      setLoadState("error");
      setLoadError(result.error);
    }
  }, [
    activeRoleId,
    client,
    dialog,
    inboxQuery,
    selectedId,
    urlState.intakeKind,
  ]);

  useEffect(() => {
    void refresh();
    return () => { refreshGeneration.current += 1; };
  }, [refresh]);

  // Durable deep link: #intake/<id> opens the detail dialog on load, so an
  // operator can leave and come back to the record (design §4 requirement).
  useEffect(() => {
    function openFromHash() {
      if (durableRouteSelectedId !== undefined || navigationParams.current.has("selected")) return;
      const match = /^#intake\/([^/]+)$/.exec(window.location.hash);
      if (match) {
        try { updateUrlState({ dialog: "detail", selectedId: decodeURIComponent(match[1]) }); }
        catch { /* A malformed legacy identifier must not select another record. */ }
      }
    }
    openFromHash();
    window.addEventListener("hashchange", openFromHash);
    return () => window.removeEventListener("hashchange", openFromHash);
  }, [updateUrlState, durableRouteSelectedId]);

  useEffect(() => {
    if (!toast) return undefined;
    const timer = window.setTimeout(() => setToast(null), 4000);
    return () => window.clearTimeout(timer);
  }, [toast]);

  useEffect(() => {
    correctionKeyRef.current = null;
    assistedEntryKeyRef.current = null;
    setPromotionError(null);
    setPromotionReplayed(false);
    setActionError(null);
  }, [selectedId]);

  const selected = records.find((record) => record.id === selectedId) ?? null;
  // Rows cached for an earlier principal are not evidence for this scope.
  useEffect(() => {
    if (selected && recordsClient.current === client) decisionScope.observed = selected;
  }, [selected, client, decisionScope]);
  // A refused or failed direct read closes the dialog: nothing can be sent for
  // a case the backend no longer confirms. Its error panel is shown instead.
  const decisionRecord = selected
    ?? (dialog === "decide" && detailLoadState !== "error" ? decisionScope.observed : null);

  // A durable detail link may point to a record outside the current inbox
  // page. Resolve that record directly instead of depending on list pagination.
  useEffect(() => {
    if (!["detail", "fix", "decide", "assignmentSla"].includes(dialog ?? "") || !selectedId) {
      setDetailLoadState("idle");
      return undefined;
    }
    if (selected) {
      setDetailLoadState("ready");
      return undefined;
    }
    if (!client) {
      setDetailLoadState("error");
      return undefined;
    }

    let cancelled = false;
    setDetailLoadState("loading");
    void intakeApi.get(client, selectedId).then((result) => {
      if (cancelled) return;
      if (result.ok) {
        recordsClient.current = client;
        setRecords((current) => {
          const index = current.findIndex((item) => item.id === result.value.id);
          if (index === -1) return [result.value, ...current];
          const next = [...current];
          next[index] = result.value;
          return next;
        });
        setActionError(null);
        setDetailLoadState("ready");
      } else {
        setActionError(result.error);
        setDetailLoadState("error");
      }
    });
    return () => {
      cancelled = true;
    };
  }, [client, dialog, selected, selectedId]);

  // Restore the durable promotion saga whenever a deep link or reloaded inbox
  // opens an intake. Until this lookup finishes the request form stays closed,
  // preventing a stale page from offering a second promotion request.
  useEffect(() => {
    if (!client || !selected?.id) {
      setPromotionHydration({ intakeId: null, state: "idle" });
      return undefined;
    }
    const intakeId = selected.id;
    let cancelled = false;
    setPromotionHydration({ intakeId, state: "loading" });

    void (async () => {
      const result = await intakeApi.getPromotionForIntake(client, intakeId);
      if (cancelled) return;
      if (result.ok) {
        setPromotionReceipts((current) => ({ ...current, [intakeId]: result.value }));
        if (result.value.site_score_job_id) {
          const jobResult = await intakeApi.getScoreJob(client, result.value.site_score_job_id);
          if (cancelled) return;
          if (jobResult.ok) {
            setScoreJobs((current) => ({ ...current, [intakeId]: jobResult.value }));
          } else {
            setPromotionError(jobResult.error);
          }
        }
      } else if (result.error.status !== 404) {
        setPromotionError(result.error);
      }
      if (!cancelled) setPromotionHydration({ intakeId, state: "ready" });
    })();

    return () => {
      cancelled = true;
    };
  }, [client, selected?.id]);

  // Bind the request to the exact version and gate facts displayed by this UI.
  // The backend retains this digest for lineage; it remains responsible for
  // re-validating the authoritative promotion gates before execution.
  const gateKey = selected ? `${selected.id}:v${selected.version}` : null;
  useEffect(() => {
    if (!selected || selected.stage !== "READY" || !gateKey) return undefined;
    if (gateSnapshots[gateKey]) return undefined;
    let cancelled = false;
    const canonical = JSON.stringify({
      intakeId: selected.id,
      version: selected.version,
      stage: selected.stage,
      policy: selected.policy,
      matchOutcome: selected.matchResult?.outcome ?? null,
    });
    void crypto.subtle.digest("SHA-256", new TextEncoder().encode(canonical)).then((digest) => {
      if (cancelled) return;
      const hex = Array.from(new Uint8Array(digest))
        .map((byte) => byte.toString(16).padStart(2, "0"))
        .join("");
      setGateSnapshots((prev) => ({ ...prev, [gateKey]: hex }));
    });
    return () => {
      cancelled = true;
    };
  }, [selected, gateKey, gateSnapshots]);

  function closeDialog() {
    if (durableRouteSelectedId !== undefined) {
      router.replace(buildInboxReturnHref({
        ...urlState,
        selectedId,
        dialog: null,
        fixFieldKey: null,
        decisionKind: null,
        receiptId: null,
      }, searchParams));
      return;
    }
    updateUrlState({ dialog: null, selectedId, fixFieldKey: null, decisionKind: null, receiptId: null });
    setActionError(null);
    correctionKeyRef.current = null;
    assistedEntryKeyRef.current = null;
  }

  function openDetail(intakeId: string) {
    updateUrlState({ dialog: "detail", selectedId: intakeId }, "push");
    setActionError(null);
  }

  /** Apply a receipt without replacing a newer observed version of this Intake. */
  function applyRecord(record: AssistedIntake, source: "receipt" | "read") {
    if (client !== activeClient.current) return;
    setRecords((current) => {
      const index = current.findIndex((item) => item.id === record.id);
      if (index === -1) return [record, ...current];
      const observedVersion = validResourceVersion(current[index].version);
      const receiptVersion = validResourceVersion(record.version);
      if (observedVersion !== null && (receiptVersion === null || receiptVersion < observedVersion
        || (source === "receipt" && receiptVersion === observedVersion))) return current;
      const next = [...current];
      next[index] = record;
      return next;
    });
    updateUrlState({ selectedId: record.id });
  }

  async function handleFix({
    value,
    reason,
    riskSummary,
    riskAcknowledged,
  }: {
    value: string;
    reason: string;
    riskSummary: string;
    riskAcknowledged: boolean;
  }) {
    if (!client || !selected || !fixFieldKey || busy) return;
    setBusy(true);
    setActionError(null);
    if (!correctionKeyRef.current) {
      correctionKeyRef.current = newIntakeActionIdempotencyKey(selected.id, "correct", fixFieldKey);
    }
    const result = await intakeApi.correct(
      client,
      selected.id,
      {
        fields: { [fixFieldKey as IntakeCorrectableField]: value as IntakeFieldValue },
        reason: reason || null,
        riskSummary,
        riskAcknowledged,
      },
      { idempotencyKey: correctionKeyRef.current },
    );
    setBusy(false);

    if (!result.ok) {
      setActionError(result.error);
      return;
    }
    correctionKeyRef.current = null;
    applyRecord(result.value, "receipt");
    updateUrlState({ dialog: "detail", fixFieldKey: null });
    setToast("已記錄人工修正（前後值已寫入 Audit）");
  }

  async function handleAssistedEntry({
    fields,
    riskSummary,
    riskAcknowledged,
  }: {
    fields: Record<string, string>;
    riskSummary: string;
    riskAcknowledged: boolean;
  }) {
    if (!client || !selected || busy) return;
    setBusy(true);
    setActionError(null);
    if (!assistedEntryKeyRef.current) {
      assistedEntryKeyRef.current = newIntakeActionIdempotencyKey(selected.id, "assisted-entry");
    }
    const result = await intakeApi.correct(
      client,
      selected.id,
      {
        fields: fields as Partial<Record<IntakeCorrectableField, IntakeFieldValue>>,
        reason: "人工補錄：此來源未經核准擷取，依來源頁內容補錄必要欄位",
        riskSummary,
        riskAcknowledged,
      },
      { idempotencyKey: assistedEntryKeyRef.current },
    );
    setBusy(false);

    if (!result.ok) {
      setActionError(result.error);
      return;
    }
    assistedEntryKeyRef.current = null;
    applyRecord(result.value, "receipt");
    setToast("補錄完成 — 已進入比對");
    void refresh();
  }

  async function handleDecide({
    reason,
    riskSummary,
    riskAcknowledged,
  }: {
    reason: string;
    riskSummary: string;
    riskAcknowledged: boolean;
  }) {
    if (!client || !decisionRecord || !decisionKind || busy) return;
    const scope = decisionScope;
    if (currentDecisionScope.current !== scope || client !== activeClient.current) return;
    if (!scope.command) {
      const version = validResourceVersion(decisionRecord.version);
      if (version === null) {
        setDecisionError({ scope, error: unavailableResourceError("RESOURCE_VERSION_UNAVAILABLE", "Intake resource version") });
        return;
      }
      scope.command = {
        idempotencyKey: newIntakeActionIdempotencyKey(decisionRecord.id, `decide-${decisionKind}`),
        correlationId: newCorrelationId(), ifMatch: `W/"${version}"`,
        payload: { action: DECISION_API_ACTION[decisionKind as IntakeDecisionKind],
          reason, riskSummary, riskAcknowledged },
        record: structuredClone(decisionRecord),
      };
    }
    const command = scope.command;
    setPendingDecision(scope);
    setDecisionError(null);
    const result = await intakeApi.decide(
      client,
      command.record.id,
      command.payload,
      command,
    );
    // Abandoned principal/intent results cannot clear a newer dialog or draft.
    if (currentDecisionScope.current !== scope || client !== activeClient.current) return;
    setPendingDecision(null);

    if (!result.ok) {
      // Keep the dialog open and the reason typed — no optimistic close.
      setDecisionError({ scope, error: result.error });
      return;
    }
    scope.command = null;
    setDecisionDraft(null);
    applyRecord(result.value, "receipt");
    updateUrlState({ dialog: "detail", decisionKind: null });
    setToast(`決策已寫入 — ${result.value.stage} · 已記錄於 Audit Trail`);
    void refresh();
  }

  /** Retry one case from the inbox or its detail. */
  async function handleRetry(intakeId: string) {
    if (!client || busy) return;
    setBusy(true);
    setActionError(null);
    // One key per case version until a receipt arrives, so pressing again after
    // a lost response reads that receipt instead of asking for a second replay.
    const version = records.find((record) => record.id === intakeId)?.version;
    const intent = JSON.stringify([operatorSubjectId(activeRoleId, sessionSubjectId), activeRoleId, intakeId, version]);
    const idempotencyKey = retryKeys.current.get(intent) ?? newIntakeActionIdempotencyKey(intakeId, "retry");
    retryKeys.current.set(intent, idempotencyKey);
    const result = await intakeApi.retry(client, intakeId, activeRoleId, { idempotencyKey });
    setBusy(false);
    if (result.ok) {
      retryKeys.current.delete(intent);
      applyRecord(result.value, "receipt");
      setToast(`收件 ${intakeId} 已重試 — 將重新擷取並解析；完成後請重新核對人工修正`);
    } else {
      setActionError(result.error);
    }
    // A refusal can also mean the case moved on; read what the backend says now.
    void refresh();
  }

  async function runResourceCommand<T extends AssignmentReceipt | SlaReceipt>(input: {
    kind: "assignment" | "sla";
    action: string;
    authority: { id: string; version: number };
    payload: object;
    send: (options: { idempotencyKey: string; correlationId: string; ifMatch: string }) => Promise<T>;
    successMessage: string;
    closeDialog?: boolean;
  }) {
    if (!client || !selected || busy || resourceCommandPending.current) return;
    const intakeId = selected.id;
    const contextGeneration = activeCommandContext.current.generation;
    const isCurrent = () => client === activeClient.current && contextGeneration === activeCommandContext.current.generation;
    const signature = JSON.stringify([
      operatorSubjectId(activeRoleId, sessionSubjectId), activeRoleId, intakeId,
      input.kind, input.authority.id, input.action, input.payload,
    ]);
    let intent = resourceIntents.current.get(signature);
    // Unknown outcomes keep the original If-Match even if a subsequent read
    // has advanced: that read alone does not prove which command committed.
    // Only a confirmed conflict plus a new resource version starts a new try.
    if (!intent || (intent.conflict && intent.version !== input.authority.version)) {
      intent = { key: newIntakeActionIdempotencyKey(intakeId, input.action),
        correlationId: newCorrelationId(), version: input.authority.version, conflict: false };
      resourceIntents.current.set(signature, intent);
    }
    resourceCommandPending.current = true;
    setBusy(true);
    setActionError(null);
    try {
      const receipt = await input.send({ idempotencyKey: intent.key,
        correlationId: intent.correlationId, ifMatch: `W/"${intent.version}"` });
      const receiptId = receipt && (input.kind === "assignment"
        ? (receipt as AssignmentReceipt).assignment_id : (receipt as SlaReceipt).sla_instance_id);
      if (receiptId !== input.authority.id || validResourceVersion(receipt?.version) === null) {
        if (isCurrent()) setActionError({ status: 0, code: "ODP-INTAKE-ACK-MISMATCH",
          summary: "回覆收據與本次操作資源不符，操作結果尚未確認。",
          nextAction: "請保留輸入並查詢狀態，或使用同一 Idempotency-Key 重試。",
          occurredAt: new Date().toISOString(), correlationId: intent.correlationId, retryable: true });
        return;
      }
      resourceIntents.current.delete(signature);
      if (!isCurrent()) return;
      if (input.kind === "assignment") {
        setAssignmentReceipts((previous) => ({ ...previous, [intakeId]: receipt as AssignmentReceipt }));
      } else {
        setSlaReceipts((previous) => ({ ...previous, [intakeId]: receipt as SlaReceipt }));
      }
      setToast(input.successMessage);
      const getResult = await intakeApi.get(client, intakeId);
      if (!isCurrent()) return;
      if (getResult.ok) applyRecord(getResult.value, "read");
      if (input.closeDialog) updateUrlState({ dialog: "detail" });
      void refresh();
    } catch (error: unknown) {
      const mapped = toIntakeApiError(error);
      if (mapped.status === 409) intent.conflict = true;
      if (isCurrent()) setActionError(mapped.status === 409 ? {
        ...mapped, nextAction: "請重新整理資源狀態與版本；已輸入的內容會保留。",
      } : mapped);
    } finally {
      resourceCommandPending.current = false;
      setBusy(false);
    }
  }

  async function handleClaim() {
    if (!client || !selected || busy) return;
    const authority = guardAssignmentResource(selected, assignmentReceipts[selected.id]);
    const subjectId = operatorSubjectId(activeRoleId, sessionSubjectId);
    if (!authority.ok) { setActionError(authority.error); return; }
    if (!isClaimableAssignmentStatus(selected.assignmentStatus) ||
        !canPerform("correct", activeRoleId) || !subjectId) return;
    const payload = { reason: "Claiming existing assignment" };
    await runResourceCommand({ kind: "assignment", action: "claim-asg", authority, payload,
      send: (options) => client.claimAssignment(authority.id, payload, options),
      successMessage: `已成功認領收件！指派 ID: ${authority.id}` });
  }

  async function handleTransferSubmit(payload: {
    target_owner_subject_id: string; target_owner_role: string; handoff_note: string;
  }) {
    if (!client || !selected || busy) return;
    const authority = guardAssignmentResource(selected, assignmentReceipts[selected.id]);
    if (!authority.ok) { setActionError(authority.error); return; }
    const body = { target_owner_subject_id: payload.target_owner_subject_id,
      target_owner_role: payload.target_owner_role, handoff_note: payload.handoff_note, reason: payload.handoff_note };
    await runResourceCommand({ kind: "assignment", action: "transfer-asg", authority, payload: body,
      send: (options) => client.transferAssignment(authority.id, body, options),
      successMessage: "已成功轉交收件！", closeDialog: true });
  }

  async function handlePauseSubmit(payload: { expected_resume_at: string; reason: string }) {
    if (!client || !selected || busy) return;
    const authority = guardSlaResource(selected, slaReceipts[selected.id]);
    if (!authority.ok) { setActionError(authority.error); return; }
    if (!isActiveSlaState(selected.slaState)) return;
    const body = { reason: payload.reason, expected_resume_at: payload.expected_resume_at };
    await runResourceCommand({ kind: "sla", action: "pause-sla", authority, payload: body,
      send: (options) => client.pauseSla(authority.id, body, options),
      successMessage: "SLA 已暫停！", closeDialog: true });
  }

  async function handleResumeSla() {
    if (!client || !selected || busy) return;
    const authority = guardSlaResource(selected, slaReceipts[selected.id]);
    if (!authority.ok) { setActionError(authority.error); return; }
    if (selected.slaState !== "PAUSED") return;
    const payload = { reason: "Manual resume SLA" };
    await runResourceCommand({ kind: "sla", action: "resume-sla", authority, payload,
      send: (options) => client.resumeSla(authority.id, payload, options), successMessage: "SLA 已恢復計時！" });
  }

  // ---- Promotion saga handlers (all four v1 calls go through intakeApi) ---

  async function handleRequestPromotion(input: PromotionRequestInput) {
    if (!client || !selected || promotionBusy) return;
    setPromotionBusy(true);
    setPromotionError(null);
    const result = await intakeApi.requestPromotion(
      client,
      selected.id,
      {
        target_format_code: input.targetFormatCode,
        reason: input.reason,
        gate_snapshot_sha256: input.gateSnapshotSha256,
        risk_acknowledged: input.riskAcknowledged,
        requested_reviewer_id: input.requestedReviewerId ?? null,
      },
      { idempotencyKey: input.idempotencyKey, ifMatch: input.ifMatch },
    );
    setPromotionBusy(false);
    if (!result.ok) {
      setPromotionError(result.error);
      return;
    }
    setPromotionReplayed(result.value.idempotencyReplayed);
    setPromotionReceipts((prev) => ({ ...prev, [selected.id]: result.value.receipt }));
    setToast(
      result.value.idempotencyReplayed
        ? "伺服器以原持久化收據回應（Idempotency-Replayed）— 未重複建立申請"
        : `晉升申請已送出（${result.value.receipt.status}）— 等待第二人審查`,
    );
    // The request consumed the intake's If-Match; refetch for the new version.
    const getResult = await intakeApi.get(client, selected.id);
    if (getResult.ok) applyRecord(getResult.value, "read");
  }

  async function handleReviewPromotion(input: PromotionReviewInput) {
    if (!client || !selected || promotionBusy) return;
    const current = promotionReceipts[selected.id];
    if (!current) return;
    setPromotionBusy(true);
    setPromotionError(null);
    const result = await intakeApi.reviewPromotion(
      client,
      current.promotion_decision_id,
      {
        decision: input.decision,
        reason: input.reason,
        risk_acknowledged: input.riskAcknowledged,
        requested_changes: input.requestedChanges,
      },
      { idempotencyKey: input.idempotencyKey, ifMatch: input.ifMatch },
    );
    setPromotionBusy(false);
    if (!result.ok) {
      setPromotionError(result.error);
      return;
    }
    setPromotionReplayed(result.value.idempotencyReplayed);
    setPromotionReceipts((prev) => ({ ...prev, [selected.id]: result.value.receipt }));
    if (result.value.receipt.site_score_job_id) {
      const jobResult = await intakeApi.getScoreJob(client, result.value.receipt.site_score_job_id);
      if (jobResult.ok) {
        setScoreJobs((prev) => ({ ...prev, [selected.id]: jobResult.value }));
      } else {
        setPromotionError(jobResult.error);
      }
    }
    setToast(`審查已寫入 — 決策狀態 ${result.value.receipt.status}`);
  }

  async function handleLookupPromotionDecision() {
    if (!client || !selected) return;
    const current = promotionReceipts[selected.id];
    if (!current) return;
    setPromotionBusy(true);
    const result = await intakeApi.getPromotionDecision(client, current.promotion_decision_id);
    setPromotionBusy(false);
    if (!result.ok) {
      setPromotionError(result.error);
      return;
    }
    // A successful lookup resolves the lost-response state without resending.
    setPromotionError(null);
    setPromotionReplayed(false);
    setPromotionReceipts((prev) => ({ ...prev, [selected.id]: result.value }));
    if (result.value.site_score_job_id) {
      const jobResult = await intakeApi.getScoreJob(client, result.value.site_score_job_id);
      if (jobResult.ok) {
        setScoreJobs((prev) => ({ ...prev, [selected.id]: jobResult.value }));
      } else {
        setPromotionError(jobResult.error);
      }
    }
    setToast(`已查得決策狀態 ${result.value.status}（未重送任何寫入）`);
  }

  async function handleReplayScore(input: ScoreReplayInput) {
    if (!client || !selected || promotionBusy) return;
    setPromotionBusy(true);
    setPromotionError(null);
    const result = await intakeApi.retryScoreJob(
      client,
      input.jobId,
      {
        checkpoint: input.checkpoint,
        reason: input.reason,
        risk_acknowledged: input.riskAcknowledged,
      },
      { idempotencyKey: input.idempotencyKey, ifMatch: input.ifMatch },
    );
    setPromotionBusy(false);
    if (!result.ok) {
      setPromotionError(result.error);
      return;
    }
    setPromotionReplayed(result.value.idempotencyReplayed);
    setScoreJobs((prev) => ({ ...prev, [selected.id]: result.value.receipt }));
    setToast(`評分工作已重新排入（attempt ${result.value.receipt.attempt}）`);
  }

  async function handleConflictRefresh() {
    if (!client || !selected || busy) return;
    const contextGeneration = activeCommandContext.current.generation;
    setBusy(true);
    try {
      const getResult = await intakeApi.get(client, selected.id);
      if (client !== activeClient.current || contextGeneration !== activeCommandContext.current.generation) return;
      if (getResult.ok) {
        applyRecord(getResult.value, "read");
        setActionError(null);
        // The worker advances promotion/job receipts independently of the
        // intake record. Refresh those authorities even if intake ID is stable.
        await handleLookupPromotionDecision();
      } else {
        setActionError(getResult.error);
      }
    } finally {
      setBusy(false);
    }
  }

  const fixField = selected && fixFieldKey ? selected.parsedFields?.[fixFieldKey] : undefined;

  const selectedPromotion = selected ? promotionReceipts[selected.id] ?? null : null;
  // Only an authoritative JobReceipt may enable replay. A promotion receipt
  // supplies the job ID, but never attempt/version/checkpoint values.
  const selectedScoreJob: JobReceipt | null = selected
    ? scoreJobs[selected.id] ?? null
    : null;

  const promotionGateHash = gateKey ? gateSnapshots[gateKey] : undefined;
  const currentSubjectId = operatorSubjectId(activeRoleId, sessionSubjectId);
  const canCorrect = canPerform("correct", activeRoleId) && Boolean(currentSubjectId);
  const canDecide = canPerform("decide", activeRoleId) && Boolean(currentSubjectId);
  const canManageAssignment =
    canPerform("correct", activeRoleId) && Boolean(currentSubjectId);
  const assignmentResourceVersion = selected
    ? authoritativeAssignmentVersion(selected, assignmentReceipts[selected.id])
    : null;
  const slaResourceVersion = selected
    ? authoritativeSlaVersion(selected, slaReceipts[selected.id])
    : null;
  const transferAssignmentId = selected?.assignmentId ?? null;
  useEffect(() => {
    if (!client || dialog !== "assignmentSla" || asgKind !== "transfer" ||
        !canManageAssignment || !transferAssignmentId || assignmentResourceVersion === null) return;
    let cancelled = false;
    const current = { client, assignmentId: transferAssignmentId, version: assignmentResourceVersion };
    setTransferTargets({ ...current, options: [], loading: true, error: null });
    void intakeApi.listAssignmentTransferTargets(client, transferAssignmentId).then((result) => {
      if (cancelled || client !== activeClient.current) return;
      if (!result.ok) {
        setTransferTargets({ ...current, options: [], loading: false, error: result.error.summary });
      } else if (result.value.assignment_id !== transferAssignmentId || result.value.assignment_version !== assignmentResourceVersion) {
        setTransferTargets({ ...current, options: [], loading: false, error: "指派版本已變更，請重新整理後選擇轉交對象。" });
      } else {
        setTransferTargets({ ...current, loading: false, error: null, options: result.value.items.map((target) => ({
          id: target.subject_id, name: target.display_name, role: target.owner_role,
        })) });
      }
    });
    return () => { cancelled = true; };
  }, [client, dialog, asgKind, canManageAssignment, transferAssignmentId, assignmentResourceVersion, transferTargetsRefresh]);
  const transferTargetsCurrent = transferTargets.client === client && transferTargets.assignmentId === transferAssignmentId && transferTargets.version === assignmentResourceVersion;
  const canClaimAssignment =
    canManageAssignment &&
    assignmentResourceVersion !== null &&
    Boolean(selected?.assignmentId) &&
    isClaimableAssignmentStatus(selected?.assignmentStatus);
  const canPauseSla =
    canManageAssignment &&
    slaResourceVersion !== null &&
    Boolean(selected?.slaInstanceId) &&
    isActiveSlaState(selected?.slaState);
  const canResumeSla =
    canManageAssignment &&
    slaResourceVersion !== null &&
    Boolean(selected?.slaInstanceId) &&
    selected?.slaState === "PAUSED";
  const canPromote =
    canPerform("promote", activeRoleId) && Boolean(currentSubjectId);
  const promotionIsHydrating =
    selected &&
    promotionHydration.intakeId === selected.id &&
    promotionHydration.state === "loading";
  const promotionIsHydrated =
    selected &&
    promotionHydration.intakeId === selected.id &&
    promotionHydration.state === "ready";
  const detailContextOpen =
    dialog === "detail" || dialog === "fix" || dialog === "decide" || dialog === "assignmentSla";
  return (
    <>
      {!detailContextOpen ? <ListingInboxIntakeView
        activeRoleId={activeRoleId}
        busy={busy}
        loadError={loadError}
        loadState={loadState}
        onAddRequested={canonicalIntakeAvailable ? () => {
          if (!busy) updateUrlState({ dialog: "add", selectedId: null }, "push");
        } : undefined}
        onOpenDetail={openDetail}
        onRetryLoad={() => void refresh()}
        onRetryIntake={(intakeId) => void handleRetry(intakeId)}
        queryFilters={inboxFilters}
        onFilterChange={updateInboxFilters}
        pageData={pageData}
        records={records}
        selectedHeatZoneId={inboxQuery.selectedHeatZoneId}
      /> : null}

      {!detailContextOpen && actionError ? (
        <div className={styles.errorPanel} data-testid="intake-inbox-action-error" role="alert">
          <span className={styles.errorSummary}>{actionError.code} · {actionError.summary}</span>
          <span className={styles.errorNext}>{actionError.nextAction}</span>
        </div>
      ) : null}

      {dialog === "add" && !canPerform("submit", activeRoleId) ? <p role="alert">
        此角色無權新增正式收件，請確認登入與權限。
      </p> : null}

      {/*
        The status/toast row is rendered after the detail layer: in a detail
        context nothing may precede the canonical detail (ADD-006 §3.1). In the
        inbox context the inbox above it is still the first surface, so the
        toast keeps its Package 10 position directly under the queue.
      */}
      {detailContextOpen ? null : toast ? (
        <div className={styles.noteBox} data-testid="intake-toast" role="status">
          {toast}
        </div>
      ) : null}

      {detailContextOpen && !selected && detailLoadState === "loading" ? (
        <div className={styles.intakeDetailLayer}>
        <div
          aria-live="polite"
          className={styles.noteBox}
          data-testid="intake-direct-detail-loading"
          role="status"
        >
          正在從後端載入收件 {selectedId}…
        </div></div>
      ) : null}

      {detailContextOpen && ((!selected && detailLoadState === "error") || !selectedId) ? (
        <div className={styles.intakeDetailLayer}>
        <div
          className={styles.errorPanel}
          data-testid="intake-direct-detail-error"
          role="alert"
        >
          <span className={styles.errorSummary}>
            {actionError?.code ?? "ODP-INTAKE-UNAVAILABLE"} ·{" "}
            {!selectedId ? "連結未指定唯一的收件紀錄，請返回收件匣重新選取。" : actionError?.summary ?? "後端未提供此收件紀錄。"}
          </span>
          <span className={styles.errorNext}>
            {actionError?.nextAction ?? "請重新整理或返回 Listing 收件匣。"}
          </span>
        </div></div>
      ) : null}

      {detailContextOpen && selected ? (
        <div className={styles.intakeDetailLayer} data-testid="intake-detail-layer">
        <IntakeProcessingDetail
          activeSection={urlState.activeSection}
          onSectionChange={(activeSection) => updateUrlState({ activeSection })}
          busy={busy}
          canCorrect={canCorrect}
          canDecide={canDecide}
          canRetry={canPerform("retry", activeRoleId)}
          error={actionError}
          detailHref={buildDurableDetailHref(selected.id, {
            ...urlState,
            selectedId: selected.id,
            dialog: "detail",
          }, searchParams, typeof window === "undefined" ? "" : window.location.hash)}
          onAssistedEntrySave={handleAssistedEntry}
          onClose={closeDialog}
          onDecide={canDecide ? (kind) => {
            setActionError(null);
            updateUrlState({ dialog: "decide", decisionKind: kind });
          } : undefined}
          onOpenFix={canCorrect ? (fieldKey) => {
            correctionKeyRef.current = selected
              ? newIntakeActionIdempotencyKey(selected.id, "correct", fieldKey)
              : null;
            setActionError(null);
            updateUrlState({ dialog: "fix", fixFieldKey: fieldKey });
          } : undefined}
          onRetry={() => void handleRetry(selected.id)}
          onRefresh={handleConflictRefresh}
          record={selected}
          targetListing={resolveTargetListing(targetListings, selected.matchResult?.targetListingId)}
          assignmentReceipt={assignmentReceipts[selected.id]}
          assignmentResourceVersion={assignmentResourceVersion}
          decisionReceipt={selectedPromotion ?? undefined}
          jobs={selectedScoreJob ? [selectedScoreJob] : []}
          slaReceipt={slaReceipts[selected.id]}
          slaResourceVersion={slaResourceVersion}
          onClaimAssignment={canClaimAssignment ? handleClaim : undefined}
          onOpenTransfer={canManageAssignment && assignmentResourceVersion !== null && Boolean(selected.owner) && Boolean(selected.assignmentId) ? () => {
            setActionError(null);
            updateUrlState({ dialog: "assignmentSla", decisionKind: "transfer" });
          } : undefined}
          onOpenPause={canPauseSla ? () => {
            setActionError(null);
            updateUrlState({ dialog: "assignmentSla", decisionKind: "pause" });
          } : undefined}
          onResumeSla={canResumeSla ? handleResumeSla : undefined}
          promotion={selectedPromotion}
          scoreJob={selectedScoreJob}
          currentOperator={
            promotionIsHydrated &&
            (selectedPromotion || (selected.stage === "READY" && promotionGateHash))
              ? {
                  id: currentSubjectId,
                  name: role.label,
                  role: activeRoleId,
                }
              : undefined
          }
          gateSnapshotSha256={promotionGateHash}
          promotionBusy={promotionBusy || Boolean(promotionIsHydrating)}
          promotionError={promotionError}
          promotionIdempotencyReplayed={promotionReplayed}
          canRequestPromotion={canPromote}
          canReviewPromotion={canPromote}
          canReplayScore={canPromote}
          onLookupPromotionDecision={
            selectedPromotion ? handleLookupPromotionDecision : undefined
          }
          onReplayScore={handleReplayScore}
          onRequestPromotion={handleRequestPromotion}
          onReviewPromotion={handleReviewPromotion}
          testId="intake-detail-dialog"
        />
        </div>
      ) : null}

      {detailContextOpen && toast ? (
        <div className={styles.noteBox} data-testid="intake-toast" role="status">
          {toast}
        </div>
      ) : null}

      {dialog === "fix" && selected && fixField && canCorrect ? (
        <IntakeFieldFixDialog
          busy={busy}
          error={actionError}
          field={fixField}
          onClose={() => {
            updateUrlState({ dialog: "detail", fixFieldKey: null });
            setActionError(null);
            correctionKeyRef.current = null;
          }}
          onSubmit={handleFix}
        />
      ) : null}

      {dialog === "decide" && decisionRecord && decisionKind && canDecide ? (
        <IntakeDecisionDialog
          busy={busy}
          draft={currentDecisionDraft}
          error={decisionError?.scope === decisionScope ? decisionError.error : null}
          hasPendingCommand={decisionScope.command !== null}
          kind={decisionKind}
          onDraftChange={(draft) => {
            if (!decisionScope.command && currentDecisionScope.current === decisionScope && client === activeClient.current) {
              setDecisionDraft({ scope: decisionScope, ...draft });
            }
          }}
          onClose={() => {
            decisionScope.command = null;
            setDecisionDraft(null);
            setDecisionError(null);
            updateUrlState({ dialog: "detail", decisionKind: null });
            setActionError(null);
          }}
          onSubmit={handleDecide}
          record={decisionScope.command?.record ?? decisionRecord}
        />
      ) : null}

      {dialog === "assignmentSla" && selected && canManageAssignment && assignmentResourceVersion !== null && asgKind === "transfer" ? (
        <TransferIntakeDialog
          busy={busy}
          error={actionError}
          onClose={() => {
            updateUrlState({ dialog: "detail", decisionKind: null });
            setActionError(null);
          }}
          onSubmit={handleTransferSubmit}
          record={selected}
          resourceVersion={assignmentResourceVersion}
          targetOptions={transferTargetsCurrent ? transferTargets.options : []}
          targetsLoading={!transferTargetsCurrent || transferTargets.loading}
          targetsError={transferTargetsCurrent ? transferTargets.error : null}
          onTargetsRefresh={() => {
            void handleConflictRefresh().then(() => setTransferTargetsRefresh((value) => value + 1));
          }}
          onConflictRefresh={handleConflictRefresh}
        />
      ) : null}

      {dialog === "assignmentSla" && selected && canPauseSla && asgKind === "pause" ? (
        <PauseSlaDialog
          busy={busy}
          error={actionError}
          onClose={() => {
            updateUrlState({ dialog: "detail", decisionKind: null });
            setActionError(null);
          }}
          onSubmit={handlePauseSubmit}
          record={selected}
          resourceVersion={slaResourceVersion}
          onConflictRefresh={handleConflictRefresh}
        />
      ) : null}
    </>
  );
}

export function resolveTargetListing(
  targetListings: TargetListingData[],
  targetListingId: string | null | undefined,
): TargetListingData | undefined {
  if (!targetListingId) return undefined;
  return targetListings.find((listing) => listing.id === targetListingId);
}

export function isClaimableAssignmentStatus(status: string | null | undefined): boolean {
  return status === "ASSIGNED" || status === "TRANSFERRED" || status === "ESCALATED";
}

export function isActiveSlaState(state: string | null | undefined): boolean {
  return state === "ON_TRACK" || state === "DUE_SOON" || state === "OVERDUE";
}

export function authoritativeAssignmentVersion(
  record: AssistedIntake,
  receipt?: AssignmentReceipt,
): number | null {
  const raw = record as AssistedIntake & {
    assignmentVersion?: unknown;
    assignment_version?: unknown;
  };
  return latestResourceVersion(
    raw.assignmentVersion ?? raw.assignment_version,
    record.assignmentId && receipt?.assignment_id === record.assignmentId ? receipt?.version : undefined,
  );
}

export function authoritativeSlaVersion(
  record: AssistedIntake,
  receipt?: SlaReceipt,
): number | null {
  const raw = record as AssistedIntake & {
    slaVersion?: unknown;
    sla_version?: unknown;
  };
  return latestResourceVersion(
    raw.slaVersion ?? raw.sla_version,
    record.slaInstanceId && receipt?.sla_instance_id === record.slaInstanceId ? receipt?.version : undefined,
  );
}

function latestResourceVersion(recordVersion: unknown, receiptVersion: unknown): number | null {
  // Versions increase monotonically within one resource. Keep a command
  // receipt useful while GET catches up, but never let historical evidence
  // override a newer snapshot obtained by conflict refresh.
  const current = validResourceVersion(recordVersion);
  const acknowledged = validResourceVersion(receiptVersion);
  if (current === null) return acknowledged;
  if (acknowledged === null) return current;
  return Math.max(current, acknowledged);
}

type ResourceAuthority =
  | { ok: true; id: string; version: number }
  | { ok: false; error: IntakeApiError };

export function guardAssignmentResource(
  record: AssistedIntake,
  receipt?: AssignmentReceipt,
): ResourceAuthority {
  if (!record.assignmentId) {
    return { ok: false, error: unavailableResourceError("ASSIGNMENT_ID_UNAVAILABLE", "assignment ID") };
  }
  const version = authoritativeAssignmentVersion(record, receipt);
  if (version === null) {
    return { ok: false, error: unavailableResourceError("RESOURCE_VERSION_UNAVAILABLE", "assignment resource version") };
  }
  return { ok: true, id: record.assignmentId, version };
}

export function guardSlaResource(
  record: AssistedIntake,
  receipt?: SlaReceipt,
): ResourceAuthority {
  if (!record.slaInstanceId) {
    return { ok: false, error: unavailableResourceError("SLA_INSTANCE_ID_UNAVAILABLE", "SLA instance ID") };
  }
  const version = authoritativeSlaVersion(record, receipt);
  if (version === null) {
    return { ok: false, error: unavailableResourceError("RESOURCE_VERSION_UNAVAILABLE", "SLA resource version") };
  }
  return { ok: true, id: record.slaInstanceId, version };
}

function unavailableResourceError(code: string, authority: string): IntakeApiError {
  return {
    status: 428,
    code,
    summary: `${code} — authoritative ${authority} 未提供；操作已關閉。`,
    nextAction: "請重新整理並等待後端提供權威資源版本。",
    correlationId: null,
    occurredAt: "UNAVAILABLE",
    retryable: false,
  };
}

/*
 * The API If-Match contract (apps/api/app/routes/listings.py) accepts only
 * `W/"[1-9][0-9]*"`, so version zero is not a usable concurrency token. It must
 * fail closed here rather than producing an If-Match the backend rejects
 * (ADD-006 §3.3). Fractions, strings, null and undefined are equally unusable.
 */
export function validResourceVersion(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 1 ? value : null;
}
