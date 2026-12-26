import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { GovernanceWorkspace, inspectGovernanceSnapshot } from "../GovernanceWorkspace";
import { OperatorConsole } from "../OperatorConsole";
import { normalizeGovernanceApprovals, normalizeGovernanceStatusBoard } from "../governance/governanceEnvelope";
import { readGovernanceViewState, type GovernanceViewState } from "../governance/governanceUrlState";
import { catalog, previewValue, reply, selection, source } from "./fixtures/canonicalEvidenceResponses";
// The Console loads these on first use. Resolve them during collection, so no
// findBy* deadline has to cover compiling a module for the first time.
import "../issueFixtures";
import "../network/intake/useCanonicalIntakeCommand";
import "../operatorBootstrapPayload";

// Preserve the existing protected-read premise while the shell now rechecks
// the canonical session. This is unit transport data, not a grant/principal.
type OperatorContextStub = { actorSubjectId: string; tenantId: string; expiresAt: number };
function stubAuthenticatedFetch(read: typeof fetch, session?: () => { subject: string; expiresAt: number },
  operatorContext?: () => OperatorContextStub) {
  const currentSession = () => session?.() ?? { subject: "unit-shell-account", expiresAt: Math.floor(Date.now() / 1000) + 3600 };
  vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input) === "/auth/session") {
      return Promise.resolve(new Response(JSON.stringify(currentSession()), {
        status: 200, headers: { "Content-Type": "application/json" },
      }));
    }
    if (String(input) === "/auth/operator-context") {
      const { subject, expiresAt } = currentSession();
      return Promise.resolve(new Response(JSON.stringify(operatorContext?.() ?? { actorSubjectId: subject, tenantId: "unit-tenant", expiresAt }), {
        status: 200, headers: { "Content-Type": "application/json" },
      }));
    }
    return read(input, init);
  }));
}

const snapshot = {
  approvals: [{
    id: "APR-LIVE-1",
    module: "Network",
    title: "Review candidate",
    requestor: "Expansion",
    submittedAt: "2026-07-24T00:00:00Z",
    status: "pending",
    priority: "high",
    owner: "展店經理",
    sla: "18m",
    entityRef: "SITE-LIVE-1",
    summary: "Review the submitted site override.",
    systemRecommendation: "WAIT",
    evidence: [
      { id: "EV-LIVE-1", label: "SiteScore v4.8", type: "model", state: "ready" },
      { id: "EV-LIVE-2", label: "Dataset 2026-W30", type: "dataset", state: "stale" },
    ],
  }],
  decisions: [{
    id: "DEC-LIVE-1",
    module: "Network",
    item: "SITE-LIVE-0 GO override",
    systemRecommendation: "WAIT",
    finalDecision: "Approved",
    reason: "Lease evidence was independently reviewed.",
    actor: "展店經理",
    decidedAt: "2026-07-23T09:00:00Z",
    model: "sitescore-v4.8",
    datasetSnapshot: "network-2026-W30",
    approvalId: "APR-LIVE-0",
  }],
  auditRows: [{
    id: "AUD-LIVE-1",
    category: "camera",
    timestamp: "2026-07-24T00:10:00Z",
    actor: "Evidence service",
    action: "Evidence opened",
    module: "Network",
    entityRef: "SITE-LIVE-1",
    summary: "Restricted evidence opened for review.",
    correlationId: "corr-live-1",
  }],
  evidencePackages: [],
  statusBoard: {
    dataQuality: [{ source: "Listings", status: "ready", good: true, note: "live" }],
    models: [],
    connectors: [],
    sla: [],
    users: [],
    runbooks: [],
  },
  source: "operator-governance-production",
};

// actionAuthority as the API derives it for an operations_manager principal,
// the only canonical role holding intervention APPROVE/CREATE.
const decidingSnapshot = {
  ...snapshot,
  actionAuthority: { verified: true, systemRoles: ["operations_manager"], decide: true, exportEvidence: true },
};

// The deployed dev account on 2026-10-10: auditor + platform_admin, no
// business decision grant, viewing the console through the 營運主管 persona.
const readAdminSnapshot = {
  ...snapshot,
  actionAuthority: { verified: true, systemRoles: ["auditor", "platform_admin"], decide: false, exportEvidence: false },
};

describe("Governance URL target and decision ownership", () => {
  const second = { ...snapshot.approvals[0], id:"APR-LIVE-2", title:"Second scoped approval", evidence:[{ id:"EV-SECOND", label:"Second scoped evidence" }] };
  const twoRecords = { ...decidingSnapshot, approvals:[snapshot.approvals[0], second] };
  const target: GovernanceViewState = { tab:"approvals", approvalId:second.id, evidenceId:"EV-SECOND", auditCategory:"all" };
  afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllEnvs(); });

  function reads() {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE","true");
    const fetchMock=vi.fn(async (input:RequestInfo|URL,_init?:RequestInit) => new Response(JSON.stringify(String(input).endsWith("/snapshot") ? twoRecords : {items:[]}),{status:200}));
    stubAuthenticatedFetch(fetchMock);return fetchMock;
  }

  it("keeps the requested second approval and evidence after asynchronous snapshot loading", async () => {
    reads();
    render(<GovernanceWorkspace roleId="ops-lead" viewState={target} />);
    await screen.findByRole("heading",{name:second.title});
    expect(screen.getByTestId("governance-selected-evidence")).toHaveTextContent("EV-SECOND");
    expect(screen.getByTestId("governance-selected-evidence")).toHaveTextContent("未提供");
    expect(within(screen.getByRole("article",{name:"Approval detail"})).queryByRole("heading",{name:snapshot.approvals[0].title})).not.toBeInTheDocument();
  });

  it("never substitutes a first approval or evidence for a missing URL target", async () => {
    const fetchMock=reads();
    const view=render(<GovernanceWorkspace roleId="ops-lead" viewState={{...target,approvalId:"APR-NOT-IN-SCOPE"}} />);
    expect(await screen.findByTestId("governance-approval-unavailable")).toHaveTextContent("指定核准項目未取得");
    expect(within(screen.getByRole("article",{name:"Approval detail"})).queryByRole("button",{name:"核准"})).not.toBeInTheDocument();
    view.rerender(<GovernanceWorkspace roleId="ops-lead" viewState={{...target,evidenceId:"EV-NOT-IN-SCOPE"}} />);
    expect(await screen.findByTestId("governance-evidence-unavailable")).toHaveTextContent("指定證據未取得");
    expect(screen.queryByTestId("governance-selected-evidence")).not.toBeInTheDocument();
    expect(fetchMock.mock.calls.every(([,init])=>!init || (init as RequestInit).method!=="POST")).toBe(true);
  });

  it("retains the record-bound reason when changing evidence or tabs", async () => {
    reads();const navigate=vi.fn();
    const view=render(<GovernanceWorkspace roleId="ops-lead" viewState={target} onViewStateChange={navigate} />);
    await screen.findByRole("heading",{name:second.title});
    fireEvent.change(screen.getByLabelText(/決策理由/),{target:{value:"Reason belongs only to the second approval"}});
    view.rerender(<GovernanceWorkspace roleId="ops-lead" viewState={{...target,evidenceId:null}} onViewStateChange={navigate} />);
    expect(screen.getByLabelText(/決策理由/)).toHaveValue("Reason belongs only to the second approval");
    fireEvent.click(screen.getByTestId("governance-tab-audit"));
    expect(navigate).toHaveBeenCalledWith(expect.objectContaining({tab:"audit",approvalId:second.id}));
    view.rerender(<GovernanceWorkspace roleId="ops-lead" viewState={{...target,approvalId:snapshot.approvals[0].id,evidenceId:null}} />);
    expect(screen.getByLabelText(/決策理由/)).toHaveValue("");
  });

  it("freezes navigation while a decision is pending and never copies its reason into the next target", async () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE","true");
    let settle:(response:Response)=>void=()=>{};
    const fetchMock=vi.fn((input:RequestInfo|URL,init?:RequestInit)=>init?.method==="POST"
      ? new Promise<Response>(resolve=>{settle=resolve;})
      : Promise.resolve(new Response(JSON.stringify(String(input).endsWith("/snapshot")?twoRecords:{items:[]}),{status:200})));
    stubAuthenticatedFetch(fetchMock);
    const view=render(<GovernanceWorkspace roleId="ops-lead" viewState={target} />);
    await screen.findByRole("heading",{name:second.title});
    fireEvent.change(screen.getByLabelText(/決策理由/),{target:{value:"Reason belongs only to the second approval"}});
    fireEvent.click(screen.getByRole("button",{name:"退回修改"}));
    expect(screen.getByLabelText(/決策理由/)).toHaveAttribute("readonly");
    expect(screen.getByTestId("governance-tab-audit")).toBeDisabled();
    view.rerender(<GovernanceWorkspace roleId="ops-lead" viewState={{...target,approvalId:snapshot.approvals[0].id,evidenceId:null}} />);
    expect(screen.getByRole("heading",{name:second.title})).toBeInTheDocument();
    const post=fetchMock.mock.calls.find(([,init])=>init?.method==="POST")!;
    expect(JSON.parse(post[1]!.body as string)).toEqual(expect.objectContaining({approvalId:second.id,reason:"Reason belongs only to the second approval"}));
    settle(new Response("Synthetic unconfirmed result",{status:503}));
    await screen.findByRole("heading",{name:snapshot.approvals[0].title});
    expect(screen.getByLabelText(/決策理由/)).toHaveValue("");
  });
});

describe("GovernanceWorkspace high-risk failures", () => {
  it("labels an unsubmitted canonical PriceOps row without claiming a completed decision", async () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "true");
    const unsubmitted = {
      ...decidingSnapshot,
      source: "canonical",
      approvals: [{
        ...snapshot.approvals[0], id: "PRICEOPS-UNSUBMITTED", module: "PriceOps",
        title: "Canonical pricing revision", status: "not_submitted",
      }],
      decisions: [],
    };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => new Response(
      JSON.stringify(String(input).endsWith("/snapshot") ? unsubmitted : { items: [] }),
      { status: 200 },
    ));
    stubAuthenticatedFetch(fetchMock);
    render(<GovernanceWorkspace roleId="ops-lead" />);
    await screen.findByRole("heading", { name: "Canonical pricing revision" });
    expect(within(screen.getByLabelText("核准佇列")).getByText("尚未送審")).toBeInTheDocument();
    expect(screen.getByLabelText("Governance state")).toHaveTextContent("0 件待核准");
    const detail = within(screen.getByRole("article", { name: "Approval detail" }));
    expect(detail.getByText("尚無本輪決策。")).toBeInTheDocument();
    expect(detail.queryByText(/已完成決策/)).not.toBeInTheDocument();
    expect(detail.queryByRole("button", { name: "核准" })).not.toBeInTheDocument();
    expect(detail.queryByRole("button", { name: "退回修改" })).not.toBeInTheDocument();
    expect(detail.queryByRole("button", { name: "駁回" })).not.toBeInTheDocument();
    expect(fetchMock.mock.calls.every(([, init]) => !(init as RequestInit | undefined)?.method || (init as RequestInit).method !== "POST")).toBe(true);
  });
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllEnvs();
  });

  it("renders the real canonical producer's repository counts without claiming model readiness", async () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "true");
    const canonical = {
      approvals: [], decisions: [], auditRows: [], evidencePackages: [], source: "canonical",
      // GovernanceService._refresh_from_canonical, including a true zero state.
      statusBoard: [
        { name: "SiteScore decisions", status: "live", count: 0 },
        { name: "AVM cases", status: "live", count: 0 },
        { name: "NetPlan scenarios", status: "live", count: 0 },
        { name: "PriceOps plans", status: "live", count: 0 },
      ],
    };
    expect(inspectGovernanceSnapshot(canonical)).toBe("ready");
    stubAuthenticatedFetch( vi.fn(async () => new Response(JSON.stringify(canonical), { status: 200 })));
    render(<GovernanceWorkspace roleId="pm-audit" canDecide={false} viewState={readGovernanceViewState(new URLSearchParams("ws=govern&tab=statusBoard"))} />);
    await screen.findByTestId("governance-workspace");
    fireEvent.click(screen.getByTestId("governance-tab-statusBoard"));
    expect(screen.getByTestId("governance-record-counts")).toHaveTextContent("非模型／來源就緒證明");
    expect(screen.getByText("SiteScore decisions")).toBeInTheDocument();
    expect(screen.getAllByText("0 筆")).toHaveLength(4);
    expect(screen.queryByText("sitescore-v4.8")).toBeNull();
  });

  it.each([null, {}, { models: [] }, [{ name: "SiteScore decisions", status: "live", count: -1 }],
    [{ name: "SiteScore decisions", status: "live", count: "1" }],
    { ...snapshot.statusBoard, models: [{ name: "model", status: "ready" }] },
  ].map((statusBoard) => [statusBoard]))("fails closed on malformed or incomplete status DTO %j without throwing", (statusBoard) => {
    expect(inspectGovernanceSnapshot({ ...snapshot, statusBoard } as any)).toBe("empty");
  });

  it("does not inspect missing row arrays before validating the envelope", () => {
    expect(inspectGovernanceSnapshot({ source: "canonical", statusBoard: snapshot.statusBoard } as any)).toBe("empty");
    expect(inspectGovernanceSnapshot({ source: "canonical", approvals: [], decisions: [], auditRows: [], evidencePackages: [], statusBoard: [] })).toBe("empty");
    expect(normalizeGovernanceStatusBoard([{ name: "x", status: "live", count: Number.NaN }])).toBeNull();
    expect(inspectGovernanceSnapshot({ ...snapshot, source: "fixture", statusBoard: [] })).toBe("seed");
  });

  it("does not create a local decision or evidence package after API failure", async () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "true");
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/snapshot") && (!init?.method || init.method === "GET")) {
        return new Response(JSON.stringify(decidingSnapshot), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(JSON.stringify({ detail: "failed" }), {
        status: 503,
        headers: { "Content-Type": "application/json" },
      });
    });
    stubAuthenticatedFetch( fetchMock);

    const view = render(<GovernanceWorkspace roleId="ops-lead" />);
    expect(await screen.findByTestId("governance-workspace")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "核准" }));
    expect(await screen.findByText("尚未確認決策結果，請重試相同內容以核對。")).toBeInTheDocument();
    expect(screen.queryByText(/已核准決策/)).not.toBeInTheDocument();

    view.rerender(<GovernanceWorkspace roleId="ops-lead" viewState={readGovernanceViewState(new URLSearchParams("ws=govern&tab=evidencePackage"))} />);
    fireEvent.click(screen.getByTestId("governance-tab-evidencePackage"));
    fireEvent.click(screen.getByTestId("governance-export-button"));
    await waitFor(() =>
      expect(screen.queryByTestId("evidence-package-result")).not.toBeInTheDocument(),
    );
  });

  it("never falls back to local approval after an uncertain API result, even in fixture mode", async () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "false");
    let attempts = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === "POST") {
        attempts += 1;
        if (attempts === 1) throw new Error("Synthetic lost acknowledgement");
        const body = JSON.parse(init.body as string);
        return new Response(JSON.stringify({ approvalId: body.approvalId, action: body.action, status: "approved", finalDecision: "Approved" }));
      }
      return new Response(JSON.stringify(decidingSnapshot));
    });
    stubAuthenticatedFetch( fetchMock);
    const onApprove = vi.fn();
    const onDecisionConfirmed = vi.fn();
    render(<GovernanceWorkspace roleId="ops-lead" callbacks={{ onApprove }} onDecisionConfirmed={onDecisionConfirmed} />);
    await screen.findByRole("heading", { name: snapshot.approvals[0].title });
    fireEvent.click(screen.getByRole("button", { name: "核准" }));
    await screen.findByText("尚未確認決策結果，請重試相同內容以核對。");
    expect(onApprove).not.toHaveBeenCalled();
    expect(onDecisionConfirmed).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "核准" }));
    await waitFor(() => expect(onApprove).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(onDecisionConfirmed).toHaveBeenCalledTimes(1));
    const writes = fetchMock.mock.calls.filter(([, init]) => init?.method === "POST");
    expect(new Headers(writes[0][1]!.headers).get("Idempotency-Key")).toBe(new Headers(writes[1][1]!.headers).get("Idempotency-Key"));
  });

  it("does not accept another approval's acknowledgement", async () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "false");
    stubAuthenticatedFetch( vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => new Response(JSON.stringify(init?.method === "POST"
      ? { approvalId: "wrong-approval", action: "approve", status: "approved", finalDecision: "Approved" }
      : decidingSnapshot))));
    const onApprove = vi.fn();
    const onDecisionConfirmed = vi.fn();
    render(<GovernanceWorkspace roleId="ops-lead" callbacks={{ onApprove }} onDecisionConfirmed={onDecisionConfirmed} />);
    await screen.findByRole("heading", { name: snapshot.approvals[0].title });
    fireEvent.click(screen.getByRole("button", { name: "核准" }));
    await screen.findByText("尚未確認決策結果，請重試相同內容以核對。");
    expect(onApprove).not.toHaveBeenCalled();
    expect(onDecisionConfirmed).not.toHaveBeenCalled();
  });

  it("does not report an offline fixture decision as a confirmed API write", async () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "false");
    let failSnapshot!: (error: Error) => void;
    const firstSnapshot = new Promise<Response>((_resolve, reject) => { failSnapshot = reject; });
    stubAuthenticatedFetch(vi.fn(() => firstSnapshot));
    const onApprove = vi.fn();
    const onDecisionConfirmed = vi.fn();
    render(<GovernanceWorkspace roleId="ops-lead" callbacks={{ onApprove }} onDecisionConfirmed={onDecisionConfirmed} />);
    // Fixture rows render before the first snapshot settles; decision controls do not.
    await screen.findByRole("heading", { name: "Close escalated service issue" });
    expect(screen.queryByRole("button", { name: "核准" })).not.toBeInTheDocument();
    failSnapshot(new Error("Explicit offline test transport"));
    fireEvent.click(await screen.findByRole("button", { name: "核准" }));
    await waitFor(() => expect(onApprove).toHaveBeenCalledTimes(1));
    expect(onDecisionConfirmed).not.toHaveBeenCalled();
  });

  it.each(["online", "offline", "read-only"] as const)("waits for the first snapshot before choosing an export owner (%s)", async (connection) => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "false");
    let resolveSnapshot!: (response: Response) => void;
    const firstSnapshot = new Promise<Response>((resolve) => { resolveSnapshot = resolve; });
    let exported = false;
    const serverAudit = { ...snapshot.auditRows[0], id: "AUD-EXPORT", action: "Export Evidence Package", correlationId: "server-export-correlation" };
    const transport = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/snapshot")) {
        if (exported) return Response.json({ ...decidingSnapshot, auditRows: [serverAudit] });
        const response = await firstSnapshot;
        if (connection === "offline") throw new TypeError("Offline test transport");
        return response;
      }
      if (String(input).endsWith("/evidence-package") && init?.method === "POST") {
        exported = true;
        const scope = JSON.parse(init.body as string);
        return Response.json({ package: { id: "EVD-API", file: "EVD-API.pdf", size: "1 MB", format: scope.format,
          scope, range: scope.dateFrom + " – " + scope.dateTo, generatedAt: "2026-07-24 12:00",
          correlationId: serverAudit.correlationId, retentionPolicy: "7 days" } });
      }
      throw new Error("Unexpected governance request");
    });
    stubAuthenticatedFetch(transport);
    render(<GovernanceWorkspace roleId="ops-lead"
      viewState={readGovernanceViewState(new URLSearchParams("ws=govern&tab=evidencePackage"))} />);
    const button = screen.getByTestId("governance-export-button");
    expect(button).toBeDisabled();
    fireEvent.click(button);
    expect(screen.queryByTestId("evidence-package-result")).not.toBeInTheDocument();
    await act(async () => resolveSnapshot(Response.json(connection === "read-only" ? readAdminSnapshot : decidingSnapshot)));
    if (connection === "read-only") {
      expect(button).toBeDisabled();
      expect(screen.getByTestId("governance-export-readonly")).toHaveTextContent("此帳號的伺服器授權不含");
      expect(transport.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(0);
      return;
    }
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    const result = await screen.findByTestId("evidence-package-result");
    expect(result).toHaveTextContent(connection === "online" ? "EVD-API.pdf" : "EVD-2026-0705-");
    fireEvent.click(screen.getByTestId("governance-tab-audit"));
    const audit = screen.getByRole("region", { name: "Audit Trail" });
    await waitFor(() => expect(audit).toHaveTextContent("Export Evidence Package"));
    expect(audit).toHaveTextContent(connection === "online" ? serverAudit.correlationId : "離線");
    expect(transport.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(connection === "online" ? 1 : 0);
  });

  it("retains export scope/key after failure and creates no local package", async () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "false");
    let settle!: (value: Response) => void;
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit): Promise<Response> => init?.method === "POST"
      ? new Promise(resolve => { settle = resolve; })
      : Promise.resolve(new Response(JSON.stringify(decidingSnapshot))));
    stubAuthenticatedFetch( fetchMock);
    const view = render(<GovernanceWorkspace roleId="ops-lead" />);
    await screen.findByRole("heading", { name: snapshot.approvals[0].title });
    view.rerender(<GovernanceWorkspace roleId="ops-lead" viewState={readGovernanceViewState(new URLSearchParams("ws=govern&tab=evidencePackage"))} />);
    fireEvent.click(screen.getByTestId("governance-tab-evidencePackage"));
    fireEvent.click(screen.getByTestId("governance-export-button"));
    expect(screen.getByLabelText("起始日")).toBeDisabled();
    expect(screen.getByLabelText("格式")).toBeDisabled();
    settle(new Response("Synthetic unavailable", { status: 503 }));
    await screen.findByText("尚未確認匯出結果，請重試相同內容；尚無可下載證據包。");
    expect(screen.queryByTestId("evidence-package-result")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("governance-export-button"));
    const writes = fetchMock.mock.calls.filter(([, init]) => init?.method === "POST");
    expect(writes).toHaveLength(2);
    expect(new Headers(writes[0][1]!.headers).get("Idempotency-Key")).toBe(new Headers(writes[1][1]!.headers).get("Idempotency-Key"));
    settle(new Response("Synthetic still unavailable", { status: 503 }));
  });

  it("blocks seed governance payloads instead of rendering local approvals", async () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "true");
    stubAuthenticatedFetch( vi.fn().mockResolvedValue(
      new Response(JSON.stringify({
        ...snapshot,
        source: "fixture-governance-replay",
      }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    ));

    render(<GovernanceWorkspace roleId="ops-lead" />);

    const gate = await screen.findByTestId("operator-data-unavailable");
    await waitFor(() => expect(gate).toHaveAttribute("data-status", "seed"));
    expect(screen.queryByTestId("governance-workspace")).not.toBeInTheDocument();
    expect(screen.queryByText("Close escalated service issue")).not.toBeInTheDocument();
  });

  it("retains governance fixtures in local mode when the API is unavailable", async () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "false");
    stubAuthenticatedFetch( vi.fn().mockRejectedValue(new Error("offline")));

    render(<GovernanceWorkspace roleId="ops-lead" />);

    expect(await screen.findByTestId("governance-workspace")).toBeInTheDocument();
    expect(screen.getAllByText("Close escalated service issue").length).toBeGreaterThan(0);
  });

  it("keeps the R7 default approvals structure and expands evidence only after explicit selection", async () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "true");
    stubAuthenticatedFetch( vi.fn().mockResolvedValue(
      new Response(JSON.stringify(snapshot), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    ));

    render(<GovernanceWorkspace roleId="ops-lead" />);

    expect(await screen.findByText("治理稽核")).toBeInTheDocument();
    expect(screen.getByText("核准、決策、稽核與證據 — 所有處置的可追溯層")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "核准佇列" })).not.toBeInTheDocument();
    for (const heading of ["申請摘要", "系統建議", "風險說明", "決策邊界"]) {
      expect(within(screen.getByRole("article", { name: "Approval detail" })).queryByRole("heading", { name: heading })).not.toBeInTheDocument();
    }
    expect(screen.getAllByRole("heading").map((heading) => heading.tagName)).toEqual(["H1", "H2", "H3"]);
    expect(screen.getByText("關聯：SITE-LIVE-1")).toBeInTheDocument();
    expect(screen.getByLabelText(/決策理由/)).toHaveAttribute("rows", "2");
    expect(within(screen.getByRole("navigation", { name: "Governance tabs" })).getAllByRole("button")).toHaveLength(3);
    expect(screen.queryByTestId("governance-tab-evidencePackage")).not.toBeInTheDocument();
    expect(screen.getAllByText("風險 高")).toHaveLength(2);
    expect(screen.getAllByText("待核准")).toHaveLength(2);
    expect(screen.queryByTestId("governance-selected-evidence")).not.toBeInTheDocument();
    expect(screen.queryByTestId("decision-comments-panel")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /SiteScore v4.8/ }));
    expect(screen.getByTestId("governance-selected-evidence")).toHaveTextContent("SiteScore v4.8");

    fireEvent.click(screen.getByRole("button", { name: /Dataset 2026-W30/ }));

    expect(screen.getByTestId("governance-selected-evidence")).toHaveTextContent("EV-LIVE-2");
    expect(screen.getByTestId("governance-selected-evidence")).toHaveTextContent("stale");
  });

  it("requires a durable reason before return or reject", async () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "true");
    let deliverSnapshot!: (response: Response) => void;
    const fetchMock = vi.fn(() => new Promise<Response>((resolve) => { deliverSnapshot = resolve; }));
    stubAuthenticatedFetch( fetchMock);

    render(<GovernanceWorkspace roleId="ops-lead" />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("button", { name: "退回修改" })).not.toBeInTheDocument();
    // The commit that first shows the pending approval also schedules the effect
    // that resets the reason error for a newly selected approval. Deliver the
    // rows inside act so that effect has run before the reviewer clicks.
    await act(async () => deliverSnapshot(Response.json(decidingSnapshot)));
    expect(screen.getByRole("heading", { name: snapshot.approvals[0].title })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "退回修改" })).toBeEnabled();

    fireEvent.click(screen.getByRole("button", { name: "退回修改" }));

    expect(screen.getByRole("alert")).toHaveTextContent("退回或駁回理由需至少 10 個字");
    // The R7 default does not mount the optional comments extension. The
    // invalid decision stays client-side and does not issue a write.
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("renders dense decision, audit, evidence package and status surfaces", async () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "true");
    stubAuthenticatedFetch( vi.fn().mockResolvedValue(
      new Response(JSON.stringify(snapshot), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    ));

    const view = render(<GovernanceWorkspace roleId="ops-lead" />);
    await screen.findByTestId("governance-workspace");

    fireEvent.click(screen.getByTestId("governance-tab-decisions"));
    expect(screen.getByText("系統建議、最終決策與採用證據的不可分割紀錄")).toBeInTheDocument();
    expect(screen.getByText("APR-LIVE-0")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("governance-tab-audit"));
    expect(screen.getByText("隱私敏感")).toBeInTheDocument();
    expect(screen.getByText("corr-live-1")).toBeInTheDocument();

    view.rerender(<GovernanceWorkspace roleId="ops-lead" viewState={readGovernanceViewState(new URLSearchParams("ws=govern&tab=evidencePackage"))} />);
    fireEvent.click(screen.getByTestId("governance-tab-evidencePackage"));
    expect(screen.getByRole("button", { name: "產生 Evidence Package" })).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("governance-tab-statusBoard"));
    expect(screen.getByText("Data Quality 監控")).toBeInTheDocument();
    expect(screen.getByTestId("governance-sla-card")).toBeInTheDocument();
    expect(screen.getByTestId("governance-users-card")).toBeInTheDocument();
  });
});

const govRole = {
  id: "ops-lead",
  label: "營運主管",
  subtitle: "Workspace persona",
  allowedWorkspaces: ["today", "govern"],
  heroName: "Read Admin",
};

const governEnvelope = {
  meta: {
    source: "operator-shell-production",
    dataMode: "live",
    role: govRole,
    counts: { approvals: 0, critical: 0, notifications: 0, search: 0, taskCenter: 0 },
  },
  navigation: {
    roles: [govRole],
    workspaces: [
      { id: "today", label: "Today", shortLabel: "Today", description: "Live queue", allowed: true },
      { id: "govern", label: "Govern", shortLabel: "Govern", description: "Govern", allowed: true },
    ],
    allowedWorkspaces: ["today", "govern"],
  },
  header: { counts: { approvals: 0, critical: 0, notifications: 0, search: 0, taskCenter: 0 } },
  today: {
    hero: { name: "Read Admin", roleLabel: "營運主管", scope: "Tenant scope", dateLabel: "2026-10-10" },
    kpis: [{ label: "Live unresolved", value: "0", tone: "info" }],
    queue: [],
    decisions: [],
    riskRows: [],
    auditFeed: [],
  },
  notifications: [],
  search: { count: 0, items: [] },
};

const nav = vi.hoisted(() => ({ search: "ws=govern" }));

vi.mock("next/navigation", () => ({
  usePathname: () => "/operator",
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(nav.search),
}));

function stubConsoleGovernance(governanceSnapshot: unknown, canonicalEvidence = false,
  intercept?: (url: URL, init?: RequestInit) => Response | Promise<Response> | undefined,
  session?: () => { subject: string; expiresAt: number }, operatorContext?: () => OperatorContextStub) {
  const writes: string[] = [];
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input instanceof Request ? input.url : input), "http://localhost");
    if ((init?.method ?? "GET") !== "GET") writes.push(url.pathname);
    const override = intercept?.(url, init);
    if (override) return override;
    // Explicit HTTP read fixtures for the new production preview prerequisite;
    // no authority is granted by a selected persona or a generated UI record.
    if (canonicalEvidence && url.pathname === "/api/v1/audit/evidence/sources") return reply(catalog());
    if (canonicalEvidence && url.pathname === "/api/v1/audit/evidence/exports") return reply({ exports: [] });
    if (canonicalEvidence && url.pathname === "/api/v1/audit/evidence/preview") return reply(previewValue());
    if (url.pathname === "/api/v1/operator/bootstrap") {
      return new Response(JSON.stringify(governEnvelope), { status: 200, headers: { "Content-Type": "application/json" } });
    }
    if (url.pathname === "/api/v1/operator/governance/snapshot") {
      return new Response(JSON.stringify(governanceSnapshot), { status: 200, headers: { "Content-Type": "application/json" } });
    }
    return new Response(JSON.stringify({ detail: "not routed" }), { status: 503, headers: { "Content-Type": "application/json" } });
  });
  stubAuthenticatedFetch(fetchMock, session, operatorContext);
  return { fetchMock, writes };
}

// The Console reads in sequence (bootstrap, then the snapshot, then the panel's
// own sources). Follow the actual responses in that order, so one findBy*
// deadline never has to cover the whole chain. Each path must be one the stub
// answers; a response the test holds back itself is not awaited here. `from`
// skips calls already made, for a second round of reads after a reload or account switch.
async function consoleReadsSettled(fetchMock: { mock: Pick<ReturnType<typeof stubConsoleGovernance>["fetchMock"]["mock"], "calls" | "results"> }, paths: string[], from = 0) {
  for (const path of paths) {
    const requested = () => fetchMock.mock.calls.findIndex(([input], index) => index >= from &&
      new URL(String(input instanceof Request ? input.url : input), "http://localhost").pathname.endsWith(path));
    await waitFor(() => expect(requested(), `${path} was requested`).toBeGreaterThanOrEqual(0));
    await fetchMock.mock.results[requested()].value;
  }
}

describe("Governance decision authority in the production Operator Console mount", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    // The client-selected persona claims 營運主管; only the server decides authority.
    window.sessionStorage.setItem("oday.operator.role", "ops-lead");
    nav.search = "ws=govern";
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "true");
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
  });

  it("retains the actual Evidence owner and unknown key through the Console gate and a fresh Governance snapshot", async () => {
    nav.search = "ws=govern&tab=evidencePackage";
    let finishExport!: (response: Response) => void;
    let finishSnapshot!: (response: Response) => void;
    let recovering = false;
    const { fetchMock } = stubConsoleGovernance(decidingSnapshot, true, (url) => {
      if (url.pathname.endsWith("/export")) return new Promise<Response>((resolve) => { finishExport = resolve; });
      if (recovering && url.pathname.endsWith("/snapshot")) return new Promise<Response>((resolve) => { finishSnapshot = resolve; });
    });
    render(<OperatorConsole searchParams={{ ws: "govern", tab: "evidencePackage" }} />);
    await consoleReadsSettled(fetchMock, ["/bootstrap", "/snapshot", "/sources"]);
    await screen.findByRole("option", { name: /candidate-engineering/ });
    const reason = screen.getByLabelText("匯出理由");
    fireEvent.change(screen.getByLabelText("決策來源（SiteScore）"), { target: { value: source.decision_id } });
    fireEvent.change(reason, { target: { value: selection.reason } });
    fireEvent.click(screen.getByRole("button", { name: "預覽實際欄位與遮罩" }));
    await screen.findByTestId("canonical-evidence-preview");
    fireEvent.click(screen.getByTestId("governance-export-button"));
    await waitFor(() => expect(finishExport).toBeTypeOf("function"));
    const exportWrites = () => fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/export"));
    const first = exportWrites()[0][1]!;
    const denied = vi.spyOn(window.sessionStorage, "getItem").mockImplementation(() => {
      throw new DOMException("Denied", "SecurityError");
    });
    try {
      fireEvent.click(screen.getByTestId("operator-command-trigger"));
      await screen.findByRole("heading", { name: "瀏覽器無法保存或核對操作狀態" });
      expect(reason).toBeInTheDocument(); expect(reason).not.toBeVisible();
      await act(async () => { finishExport(reply({ export_id: "engineering-export", artifact_sha256: previewValue().artifact_sha256,
        delivery_status: "pending", download_ready: false, external_acknowledged: false }, 201)); });
      fireEvent.click(screen.getByRole("button", { name: "重新載入" }));
      expect(exportWrites()).toHaveLength(1);
      denied.mockRestore(); recovering = true;
      const readsBeforeRecovery = fetchMock.mock.calls.length;
      fireEvent.click(screen.getByRole("button", { name: "重新載入" }));
      await consoleReadsSettled(fetchMock, ["/bootstrap"], readsBeforeRecovery);
      await waitFor(() => expect(finishSnapshot).toBeTypeOf("function"));
      expect(reason).toBeInTheDocument(); expect(reason).not.toBeVisible();
      expect(screen.getByTestId("governance-export-button")).toBeDisabled();
      expect(exportWrites()).toHaveLength(1);
      await act(async () => { finishSnapshot(reply(decidingSnapshot)); });
      await consoleReadsSettled(fetchMock, ["/sources"], readsBeforeRecovery);
      await waitFor(() => expect(screen.getByTestId("governance-export-button")).toBeEnabled());
      expect(screen.getByLabelText("匯出理由")).toBe(reason);
      expect(reason).toHaveValue(selection.reason); expect(reason).toBeVisible();
      fireEvent.click(screen.getByTestId("governance-export-button"));
      await waitFor(() => expect(exportWrites()).toHaveLength(2));
      const second = exportWrites()[1][1]!;
      expect(second.body).toBe(first.body);
      expect(new Headers(second.headers).get("Idempotency-Key")).toBe(new Headers(first.headers).get("Idempotency-Key"));
      await act(async () => { finishExport(reply({ export_id: "engineering-export", artifact_sha256: previewValue().artifact_sha256,
        delivery_status: "pending", download_ready: false, external_acknowledged: false }, 201)); });
      await screen.findByTestId("canonical-evidence-created");
    } finally { denied.mockRestore(); }
  });

  it("disposes of the old Evidence owner as soon as session B is verified, before B bootstrap can settle", async () => {
    nav.search = "ws=govern&tab=evidencePackage";
    let actor = "unit-shell-account";
    let finishExport!: (response: Response) => void, finishBootstrap!: (response: Response) => void;
    const { fetchMock } = stubConsoleGovernance(decidingSnapshot, true, (url) => {
      if (url.pathname.endsWith("/export")) return new Promise<Response>((resolve) => { finishExport = resolve; });
      if (actor === "unit-account-B" && url.pathname.endsWith("/bootstrap"))
        return new Promise<Response>((resolve) => { finishBootstrap = resolve; });
    }, () => ({ subject: actor, expiresAt: Math.floor(Date.now() / 1000) + 3600 }));
    render(<OperatorConsole searchParams={{ ws: "govern", tab: "evidencePackage" }} />);
    await consoleReadsSettled(fetchMock, ["/bootstrap", "/snapshot", "/sources"]);
    await screen.findByRole("option", { name: /candidate-engineering/ });
    fireEvent.change(screen.getByLabelText("決策來源（SiteScore）"), { target: { value: source.decision_id } });
    const oldReason = screen.getByLabelText("匯出理由");
    fireEvent.change(oldReason, { target: { value: selection.reason } });
    fireEvent.click(screen.getByRole("button", { name: "預覽實際欄位與遮罩" }));
    await screen.findByTestId("canonical-evidence-preview");
    fireEvent.click(screen.getByTestId("governance-export-button"));
    await waitFor(() => expect(finishExport).toBeTypeOf("function"));
    actor = "unit-account-B";
    await act(async () => { finishExport(reply({ export_id: "engineering-export", artifact_sha256: previewValue().artifact_sha256,
      delivery_status: "pending", download_ready: false, external_acknowledged: false }, 201)); });
    await waitFor(() => expect(finishBootstrap).toBeTypeOf("function"));
    expect(oldReason).not.toBeInTheDocument();
    expect(screen.queryByTestId("canonical-evidence-preview")).not.toBeInTheDocument();
    expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/export"))).toHaveLength(1);
    await act(async () => { finishBootstrap(reply({ detail: "B denied" }, 403)); });
    await screen.findByText("此帳號沒有營運資料讀取權限");
    expect(oldReason).not.toBeInTheDocument();
  });

  it("defers the dormant workspace until navigation, then preserves read-admin authority and config access", async () => {
    nav.search = "ws=today";
    const { fetchMock, writes } = stubConsoleGovernance(readAdminSnapshot);
    const view = render(<OperatorConsole searchParams={{ ws: "today" }} />);

    const navigation = await screen.findByRole("navigation", { name: "Operator workspaces" });
    await waitFor(() => expect(within(navigation).getByRole("button", { name: /Today/ })).toHaveAttribute("aria-current", "page"));
    expect(screen.queryByTestId("governance-workspace")).toBeNull();
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/governance/snapshot"))).toBe(false);

    fireEvent.click(within(navigation).getByRole("button", { name: /Govern/ }));
    const authority = await screen.findByTestId("governance-decision-authority", {}, { timeout: 5000 });
    expect(authority).toHaveAttribute("data-authority", "denied");
    expect(screen.getAllByText("Review candidate").length).toBeGreaterThan(0);
    expect(screen.queryByRole("button", { name: "核准" })).toBeNull();
    nav.search = "ws=govern&tab=userManagement";
    view.rerender(<OperatorConsole searchParams={{ ws: "govern", tab: "userManagement" }} />);
    await screen.findByTestId("governance-tab-featureFlags");
    expect(screen.getByTestId("governance-tab-userManagement")).toBeEnabled();
    expect(screen.getByTestId("governance-tab-featureFlags")).toBeEnabled();
    expect(writes).toEqual([]);
  });

  it("keeps the 營運主管 persona from claiming decisions for a server-verified auditor+platform_admin", async () => {
    const { writes } = stubConsoleGovernance(readAdminSnapshot);

    const view = render(<OperatorConsole searchParams={{ ws: "govern" }} />);

    const authority = await screen.findByTestId("governance-decision-authority", {}, { timeout: 5000 });
    expect(authority).toHaveAttribute("data-authority", "denied");
    expect(authority).toHaveTextContent("僅可查看");
    expect(authority).not.toHaveTextContent("可決策");
    expect(screen.getByTestId("governance-workspace-persona")).toHaveTextContent("視角：營運主管");
    expect(screen.getByLabelText("Governance state")).not.toHaveTextContent(/(^|[^僅])可決策/);
    // The legitimate scoped rows stay visible; only the decision controls go.
    expect(screen.getAllByText("Review candidate").length).toBeGreaterThan(0);
    expect(screen.queryByRole("button", { name: "核准" })).toBeNull();
    expect(screen.queryByRole("button", { name: "退回修改" })).toBeNull();
    expect(screen.queryByRole("button", { name: "駁回" })).toBeNull();
    const readOnly = screen.getByTestId("governance-decision-readonly");
    expect(readOnly).toHaveTextContent("auditor、platform_admin");
    expect(readOnly).toHaveTextContent("不代表決策權限");

    nav.search = "ws=govern&tab=evidencePackage";
    view.rerender(<OperatorConsole searchParams={{ ws: "govern", tab: "evidencePackage" }} />);
    await screen.findByTestId("governance-export-button");
    fireEvent.click(screen.getByTestId("governance-tab-evidencePackage"));
    expect(screen.getByTestId("governance-export-button")).toBeDisabled();
    expect(screen.getByTestId("governance-export-readonly")).toBeInTheDocument();

    // Platform-admin account/config surfaces remain reachable.
    expect(screen.getByTestId("governance-tab-userManagement")).toBeEnabled();
    expect(screen.getByTestId("governance-tab-featureFlags")).toBeEnabled();
    expect(writes).toEqual([]);
  });

  it("presents decision controls for a server-verified decision actor", async () => {
    const { fetchMock } = stubConsoleGovernance(decidingSnapshot, true);

    const view = render(<OperatorConsole searchParams={{ ws: "govern" }} />);

    const authority = await screen.findByTestId("governance-decision-authority", {}, { timeout: 5000 });
    expect(authority).toHaveAttribute("data-authority", "granted");
    expect(authority).toHaveTextContent("可決策");
    expect(screen.getByRole("button", { name: "核准" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "退回修改" })).toBeEnabled();
    expect(screen.queryByTestId("governance-decision-readonly")).toBeNull();
    nav.search = "ws=govern&tab=evidencePackage";
    view.rerender(<OperatorConsole searchParams={{ ws: "govern", tab: "evidencePackage" }} />);
    await screen.findByTestId("governance-export-button");
    fireEvent.click(screen.getByTestId("governance-tab-evidencePackage"));
    await consoleReadsSettled(fetchMock, ["/sources"]);
    await screen.findByRole("option", { name: /candidate-engineering/ });
    fireEvent.change(screen.getByLabelText("決策來源（SiteScore）"), { target: { value: source.decision_id } });
    fireEvent.change(screen.getByLabelText("匯出理由"), { target: { value: selection.reason } });
    fireEvent.click(screen.getByRole("button", { name: "預覽實際欄位與遮罩" }));
    await screen.findByTestId("canonical-evidence-preview");
    expect(screen.getByTestId("governance-export-button")).toBeEnabled();
  });

  it("confirms no decision authority when the server did not verify one", async () => {
    stubConsoleGovernance(snapshot);

    render(<OperatorConsole searchParams={{ ws: "govern" }} />);

    const authority = await screen.findByTestId("governance-decision-authority", {}, { timeout: 5000 });
    expect(authority).toHaveAttribute("data-authority", "unverified");
    expect(authority).toHaveTextContent("決策權限未確認");
    expect(screen.queryByRole("button", { name: "核准" })).toBeNull();
    expect(screen.getByTestId("governance-decision-readonly")).toHaveTextContent("尚未取得伺服器驗證的決策權限");
  });
});


describe("Governance native owner review handoff", () => {
  const intervention = {
    id: "INT-NATIVE-1", module: "Store Ops", title: "Native intervention review", status: "pending",
    entityRef: "INT-NATIVE-1",
    nativeTarget: { workspace: "today", tab: "interventions", entityId: "INT-NATIVE-1" },
    actionAuthority: { decide: false, reason: "NATIVE_OWNER_REVIEW_REQUIRED" },
  };
  const signedSiteScore = {
    id: "SIGNATURE-NATIVE-1", module: "SiteScore", title: "Signed site review", status: "pending",
    entityRef: "CANDIDATE-NATIVE-1", decisionId: "DECISION-NATIVE-1",
    nativeTarget: { workspace: "network", tab: "review", entityId: "CANDIDATE-NATIVE-1",
      candidateId: "CANDIDATE-NATIVE-1", reviewId: "DECISION-NATIVE-1" },
    actionAuthority: { decide: false, reason: "NATIVE_OWNER_REVIEW_REQUIRED" },
  };
  afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllEnvs(); vi.unstubAllGlobals(); });

  function reads(approvals: unknown[]) {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "true");
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => new Response(
      JSON.stringify(String(input).endsWith("/snapshot") ? { ...decidingSnapshot, source: "canonical", approvals } : { items: [] }),
      { status: 200 },
    ));
    stubAuthenticatedFetch(fetchMock);
    return fetchMock;
  }
  function noGenericControls() {
    const detail = within(screen.getByRole("article", { name: "Approval detail" }));
    for (const name of ["核准", "退回修改", "駁回"]) expect(detail.queryByRole("button", { name: new RegExp(`^${name}$`) })).toBeNull();
    expect(detail.queryByLabelText(/決策理由/)).toBeNull();
  }

  it("counts the native Intervention row and opens its full owner review without a generic decision", async () => {
    const fetchMock = reads([intervention]);
    const onOpenNativeTarget = vi.fn(), onApprove = vi.fn(), onReturn = vi.fn(), onReject = vi.fn();
    render(<GovernanceWorkspace roleId="ops-lead" callbacks={{ onOpenNativeTarget, onApprove, onReturn, onReject }} />);
    await screen.findByRole("heading", { name: intervention.title });
    expect(screen.getByLabelText("Governance state")).toHaveTextContent("1 件待核准");
    expect(within(screen.getByLabelText("核准佇列")).getByText(intervention.title)).toBeInTheDocument();
    noGenericControls();
    fireEvent.click(screen.getByRole("button", { name: "開啟完整干預審查" }));
    expect(onOpenNativeTarget).toHaveBeenCalledWith(intervention.nativeTarget, expect.objectContaining({ id: intervention.id }));
    expect(onApprove).not.toHaveBeenCalled(); expect(onReturn).not.toHaveBeenCalled(); expect(onReject).not.toHaveBeenCalled();
    expect(fetchMock.mock.calls.every(([, init]) => init?.method !== "POST")).toBe(true);
  });

  it("opens the exact signed SiteScore candidate and decision tuple without a generic decision", async () => {
    const fetchMock = reads([signedSiteScore]), onOpenNativeTarget = vi.fn(), onApprove = vi.fn();
    render(<GovernanceWorkspace roleId="ops-lead" callbacks={{ onOpenNativeTarget, onApprove }} />);
    await screen.findByRole("heading", { name: signedSiteScore.title });
    noGenericControls();
    fireEvent.click(screen.getByRole("button", { name: /^開啟完整審查$/ }));
    expect(onOpenNativeTarget).toHaveBeenCalledWith(signedSiteScore.nativeTarget, expect.objectContaining({ id: signedSiteScore.id, decisionId: signedSiteScore.decisionId }));
    expect(onApprove).not.toHaveBeenCalled();
    expect(fetchMock.mock.calls.every(([, init]) => init?.method !== "POST")).toBe(true);
  });

  it("retains native refusal for malformed, foreign or mismatched targets without a fallback", async () => {
    const malformedTargets = [
      { ...intervention.nativeTarget, href: "https://untrusted.invalid/review" },
      { ...intervention.nativeTarget, entityId: "INT-OTHER" },
      { workspace: "govern", tab: "approvals", entityId: intervention.id },
      { ...signedSiteScore.nativeTarget, reviewId: "DECISION-OTHER" },
      { ...signedSiteScore.nativeTarget, candidateId: "CANDIDATE-OTHER" },
    ];
    for (const [index, nativeTarget] of malformedTargets.entries()) {
      const raw = { ...(index < 3 ? intervention : signedSiteScore), nativeTarget };
      const normalized = normalizeGovernanceApprovals([raw])[0];
      expect(normalized.nativeTarget).toBeNull();
      expect(normalized.actionAuthority).toEqual({ decide: false, reason: "NATIVE_OWNER_REVIEW_REQUIRED" });
    }
    const fetchMock = reads([{ ...intervention, nativeTarget: malformedTargets[0] }]), onOpenNativeTarget = vi.fn();
    render(<GovernanceWorkspace roleId="ops-lead" callbacks={{ onOpenNativeTarget }} />);
    await screen.findByRole("heading", { name: intervention.title });
    noGenericControls();
    expect(screen.getByTestId("governance-native-target-unavailable")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /開啟完整/ })).toBeNull();
    expect(onOpenNativeTarget).not.toHaveBeenCalled();
    expect(fetchMock.mock.calls.every(([, init]) => init?.method !== "POST")).toBe(true);
  });

  it("preserves a native row refusal even when no target was supplied", async () => {
    const { nativeTarget: _nativeTarget, ...withoutTarget } = intervention;
    const fetchMock = reads([withoutTarget]), onOpenNativeTarget = vi.fn();
    render(<GovernanceWorkspace roleId="ops-lead" callbacks={{ onOpenNativeTarget }} />);
    await screen.findByRole("heading", { name: intervention.title });
    expect(screen.getByTestId("governance-native-target-unavailable")).toBeInTheDocument();
    noGenericControls();
    expect(onOpenNativeTarget).not.toHaveBeenCalled();
    expect(fetchMock.mock.calls.every(([, init]) => init?.method !== "POST")).toBe(true);
  });

  it("keeps ordinary canonical rows and their original three decision controls alongside native rows", async () => {
    const fetchMock = reads([intervention, snapshot.approvals[0]]);
    render(<GovernanceWorkspace roleId="ops-lead" callbacks={{ onOpenNativeTarget: vi.fn() }} />);
    await screen.findByRole("heading", { name: intervention.title });
    expect(screen.getByLabelText("Governance state")).toHaveTextContent("2 件待核准");
    noGenericControls();
    fireEvent.click(within(screen.getByLabelText("核准佇列")).getByRole("button", { name: new RegExp(snapshot.approvals[0].id) }));
    await screen.findByRole("heading", { name: snapshot.approvals[0].title });
    for (const name of ["核准", "退回修改", "駁回"]) expect(screen.getByRole("button", { name: new RegExp(`^${name}$`) })).toBeEnabled();
    expect(screen.getByLabelText(/決策理由/)).toBeInTheDocument();
    expect(screen.queryByTestId("governance-native-owner-review")).toBeNull();
    expect(fetchMock.mock.calls.every(([, init]) => init?.method !== "POST")).toBe(true);
  });

  it("retains the Console workspace denial for a signed review instead of granting a Network persona", async () => {
    window.sessionStorage.clear(); window.sessionStorage.setItem("oday.operator.role", "ops-lead");
    nav.search = "ws=govern"; vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "true");
    const { fetchMock, writes } = stubConsoleGovernance({ ...decidingSnapshot, source: "canonical", approvals: [signedSiteScore] });
    render(<OperatorConsole searchParams={{ ws: "govern" }} />);
    await consoleReadsSettled(fetchMock, ["/bootstrap", "/snapshot"]);
    await screen.findByRole("heading", { name: signedSiteScore.title });
    const before = window.location.href;
    fireEvent.click(screen.getByRole("button", { name: /^開啟完整審查$/ }));
    expect(await screen.findByText(/營運主管 暫無.*權限/)).toBeInTheDocument();
    expect(window.location.href).toBe(before);
    expect(screen.getByTestId("governance-workspace")).toBeInTheDocument();
    noGenericControls();
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/network-reviews"))).toBe(false);
    expect(writes).toEqual([]);
  });
});

describe("Governance Data Quality external source readback", () => {
  const statusBoardView = readGovernanceViewState(new URLSearchParams("ws=govern&tab=statusBoard"));
  const canonicalStatusSnapshot = {
    approvals: [],
    decisions: [],
    auditRows: [],
    evidencePackages: [],
    source: "canonical",
    statusBoard: [
      { name: "SiteScore decisions", status: "live", count: 0 },
      { name: "AVM cases", status: "live", count: 0 },
    ],
    actionAuthority: { verified: true, systemRoles: ["auditor", "data_owner"], decide: false, exportEvidence: false },
  };

  beforeEach(() => {
    window.sessionStorage.clear();
    window.sessionStorage.setItem("oday.operator.role", "pm-audit");
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "true");
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
  });

  it("distinguishes source refusal without quarantine rows from real row quarantine and strips sensitive fields", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/v1/operator/governance/snapshot") {
        return reply(canonicalStatusSnapshot);
      }
      if (url.pathname === "/api/v1/external-data/ingestion-runs") {
        return reply({
          items: [
            {
              provider_id: "listing.partner_feed",
              status: "FAILED",
              data_status: "BLOCKED",
              completed_at: "2026-06-28T09:00:00+00:00",
              accepted_count: 0,
              quarantined_count: 0,
              total_count: 0,
              reason_codes: ["provider_mode_disabled"],
              quarantine_reason_codes: [],
              // Extra raw fields must never cross the UI admission gate.
              message: "SECRET_RAW_ERROR_TEXT",
              raw_snapshot_id: "gs://secret-bucket/raw-1",
              lineage: [{ source_record_id: "ROW-SECRET-99" }],
              alerts: [{ reason_code: "provider_mode_disabled", message: "SECRET_ALERT_MESSAGE" }],
            },
            {
              provider_id: "poi.commercial_api",
              status: "SUCCEEDED",
              data_status: "FRESH",
              completed_at: "2026-06-28T09:15:00+00:00",
              accepted_count: 4,
              quarantined_count: 1,
              total_count: 5,
              reason_codes: [],
              quarantine_reason_codes: ["missing_required_field"],
            },
          ],
          count: 2,
        });
      }
      if (url.pathname === "/api/v1/external-data/quarantine") {
        return reply({
          items: [
            {
              provider_id: "poi.commercial_api",
              recorded_at: "2026-06-28T09:15:00+00:00",
              quarantine_reasons: ["missing_required_field"],
              source_record_id: "POI-ROW-SECRET-77",
              canonical_target: "internal.poi_table",
              issues: [{ field: "phone_number", message: "RAW_PII_ISSUE" }],
            },
          ],
          count: 1,
        });
      }
      return reply({ detail: "unexpected" }, 503);
    });
    stubAuthenticatedFetch(fetchMock);

    render(<GovernanceWorkspace roleId="pm-audit" canDecide={false} viewState={statusBoardView} />);

    const panel = await screen.findByTestId("governance-external-dq");
    await waitFor(() => expect(panel).toHaveAttribute("data-dq-state", "ready"));

    const refusedRow = screen.getByTestId("governance-external-dq-row-listing.partner_feed");
    expect(refusedRow).toHaveAttribute("data-dq-outcome", "source_refused_no_quarantine");
    expect(refusedRow).toHaveTextContent("來源拒收（無隔離列）");
    expect(refusedRow).toHaveTextContent("FAILED / BLOCKED");
    expect(refusedRow).toHaveTextContent("2026-06-28T09:00:00+00:00");
    expect(refusedRow).toHaveTextContent("隔離列 0 筆");
    expect(refusedRow).toHaveTextContent("provider_mode_disabled");

    const quarantinedRow = screen.getByTestId("governance-external-dq-row-poi.commercial_api");
    expect(quarantinedRow).toHaveAttribute("data-dq-outcome", "row_quarantined");
    expect(quarantinedRow).toHaveTextContent("列隔離");
    expect(quarantinedRow).toHaveTextContent("2026-06-28T09:15:00+00:00");
    expect(quarantinedRow).toHaveTextContent("隔離列 1 筆");
    expect(quarantinedRow).toHaveTextContent("missing_required_field");

    for (const forbidden of [
      "SECRET_RAW_ERROR_TEXT",
      "SECRET_ALERT_MESSAGE",
      "gs://secret-bucket/raw-1",
      "ROW-SECRET-99",
      "POI-ROW-SECRET-77",
      "internal.poi_table",
      "phone_number",
      "RAW_PII_ISSUE",
    ]) {
      expect(document.body.textContent).not.toContain(forbidden);
    }

    const runsCall = fetchMock.mock.calls.find(([input]) =>
      String(input).includes("/api/v1/external-data/ingestion-runs"),
    );
    const quarantineCall = fetchMock.mock.calls.find(([input]) =>
      String(input).includes("/api/v1/external-data/quarantine"),
    );
    expect(String(runsCall?.[0])).toBe("/api/v1/external-data/ingestion-runs?limit=25&summary=true");
    expect(String(quarantineCall?.[0])).toBe("/api/v1/external-data/quarantine?limit=50&summary=true");
    expect(runsCall?.[1]?.cache).toBe("no-store");
    expect(runsCall?.[1]?.credentials).toBe("same-origin");
    const headers = new Headers(runsCall?.[1]?.headers);
    expect(headers.get("X-Roles")).toBeNull();
    expect(headers.get("X-Tenant-Id")).toBeNull();
  });

  it("distinguishes 403 unauthorized, 401 expired session, true zero, timeout, and read errors", async () => {
    let mode: "403" | "401" | "empty" | "window" | "timeout" | "error" | "malformed" = "403";
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/v1/operator/governance/snapshot") {
        return reply(canonicalStatusSnapshot);
      }
      if (mode === "403") return reply({ detail: "forbidden" }, 403);
      if (mode === "401") return reply({ detail: "unauthorized" }, 401);
      if (mode === "empty" || mode === "window") {
        return reply({ items: [], count: 0, history_complete: mode === "empty" }, 200);
      }
      if (mode === "timeout") return reply({ error: { code: "WEB_API_UPSTREAM_TIMEOUT" } }, 504);
      if (mode === "error") return reply({ detail: "upstream failure" }, 503);
      return reply({ items: [{ provider_id: "listing.partner_feed" }], count: 99 }, 200);
    });
    stubAuthenticatedFetch(fetchMock);

    render(<GovernanceWorkspace roleId="ops-lead" canDecide={false} viewState={statusBoardView} />);

    const panel = await screen.findByTestId("governance-external-dq");
    await waitFor(() => expect(panel).toHaveAttribute("data-dq-state", "unauthorized"));
    expect(screen.getByTestId("governance-external-dq-unauthorized")).toHaveTextContent("integration:VIEW");
    expect(screen.queryByTestId("governance-external-dq-empty")).toBeNull();

    mode = "401";
    fireEvent.click(screen.getByTestId("governance-external-dq-refresh"));
    await waitFor(() =>
      expect(screen.getByTestId("governance-external-dq-unauthorized")).toHaveTextContent("重新登入"),
    );

    mode = "empty";
    fireEvent.click(screen.getByTestId("governance-external-dq-refresh"));
    await waitFor(() => expect(panel).toHaveAttribute("data-dq-state", "empty"));
    expect(screen.getByTestId("governance-external-dq-empty")).toHaveTextContent("真實零筆");

    mode = "window";
    fireEvent.click(screen.getByTestId("governance-external-dq-refresh"));
    await waitFor(() => expect(panel).toHaveAttribute("data-dq-state", "history_limited"));
    expect(screen.getByTestId("governance-external-dq-history-limited")).toHaveTextContent("早期歷史尚未核對");
    expect(screen.queryByTestId("governance-external-dq-empty")).toBeNull();

    mode = "timeout";
    fireEvent.click(screen.getByTestId("governance-external-dq-refresh"));
    await waitFor(() => expect(panel).toHaveAttribute("data-dq-state", "timeout"));
    expect(screen.getByTestId("governance-external-dq-timeout")).toHaveTextContent("讀取逾時");
    expect(screen.queryByTestId("governance-external-dq-empty")).toBeNull();

    mode = "error";
    fireEvent.click(screen.getByTestId("governance-external-dq-refresh"));
    await waitFor(() => expect(panel).toHaveAttribute("data-dq-state", "error"));
    expect(screen.getByTestId("governance-external-dq-error")).toHaveTextContent("讀取失敗");

    mode = "malformed";
    fireEvent.click(screen.getByTestId("governance-external-dq-refresh"));
    await waitFor(() => expect(panel).toHaveAttribute("data-dq-state", "error"));
    expect(screen.getByTestId("governance-external-dq-error")).toHaveTextContent("格式無法驗證");
  });

  it("lets the user retry if the same-scope authenticated DQ read guard refuses the completed read", async () => {
    let declineAfterNextRead = false;
    let refuseGuard = false;
    const guardDeclined = vi.fn();
    const guardFactory = (current: () => boolean) => async () => {
      if (!current()) return false;
      if (!refuseGuard) return true;
      refuseGuard = false;
      guardDeclined();
      return false;
    };
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path === "/api/v1/operator/governance/snapshot") return reply(canonicalStatusSnapshot);
      if (path === "/api/v1/external-data/ingestion-runs") {
        if (declineAfterNextRead) {
          declineAfterNextRead = false;
          refuseGuard = true;
        }
        return reply({ items: [], count: 0, history_complete: true });
      }
      if (path === "/api/v1/external-data/quarantine") return reply({ items: [], count: 0, history_complete: true });
      return reply({ detail: "unexpected" }, 503);
    });
    stubAuthenticatedFetch(fetchMock);
    render(<GovernanceWorkspace
      roleId="ops-lead" canDecide={false} viewState={statusBoardView}
      canonicalMonitoringScopeKey="same-signed-read-scope"
      createCanonicalMonitoringReadGuard={guardFactory}
    />);
    const panel = await screen.findByTestId("governance-external-dq");
    await waitFor(() => expect(panel).toHaveAttribute("data-dq-state", "empty"));
    const retry = screen.getByTestId("governance-external-dq-refresh");
    declineAfterNextRead = true;
    fireEvent.click(retry);
    await waitFor(() => expect(guardDeclined).toHaveBeenCalledOnce());
    expect(panel).not.toHaveAttribute("data-dq-state", "empty");
    expect(screen.queryByTestId("governance-external-dq-empty")).not.toBeInTheDocument();
    await waitFor(() => expect(retry).toBeEnabled());
    fireEvent.click(retry);
    await waitFor(() => expect(panel).toHaveAttribute("data-dq-state", "empty"));
  });

  it("drops stale external DQ results immediately when switching tenant/account scope or re-logging in", async () => {
    let settleTenantARuns!: (response: Response) => void;
    let activeScope = "tenant-a";
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/v1/operator/governance/snapshot") {
        return Promise.resolve(reply(canonicalStatusSnapshot));
      }
      if (url.pathname === "/api/v1/external-data/ingestion-runs") {
        if (activeScope === "tenant-a") {
          return new Promise<Response>((resolve) => {
            settleTenantARuns = resolve;
          });
        }
        return Promise.resolve(reply({ items: [], count: 0, history_complete: true }));
      }
      if (url.pathname === "/api/v1/external-data/quarantine") {
        return Promise.resolve(reply({ items: [], count: 0, history_complete: true }));
      }
      return Promise.resolve(reply({ detail: "unexpected" }, 503));
    });
    stubAuthenticatedFetch(fetchMock);

    const view = render(
      <GovernanceWorkspace
        roleId="pm-audit"
        canDecide={false}
        canonicalMonitoringScopeKey="scope:tenant-a:user-a"
        viewState={statusBoardView}
      />,
    );

    await waitFor(() => expect(settleTenantARuns).toBeTypeOf("function"));

    // Switch account/tenant before tenant-a's in-flight response returns.
    activeScope = "tenant-b";
    view.rerender(
      <GovernanceWorkspace
        roleId="pm-audit"
        canDecide={false}
        canonicalMonitoringScopeKey="scope:tenant-b:user-b"
        viewState={statusBoardView}
      />,
    );

    const panel = await screen.findByTestId("governance-external-dq");
    await waitFor(() => expect(panel).toHaveAttribute("data-dq-state", "empty"));

    // Late response from tenant-a must be discarded and never overwrite tenant-b.
    await act(async () => {
      settleTenantARuns(
        reply({
          items: [
            {
              provider_id: "listing.partner_feed",
              status: "FAILED",
              data_status: "BLOCKED",
              completed_at: "2026-06-28T09:00:00+00:00",
              accepted_count: 0,
              quarantined_count: 0,
              total_count: 0,
              reason_codes: ["provider_mode_disabled"],
              quarantine_reason_codes: [],
            },
          ],
          count: 1,
        }),
      );
    });

    expect(panel).toHaveAttribute("data-dq-state", "empty");
    expect(screen.queryByText(/provider_mode_disabled/)).toBeNull();
  });

  it("clears prior account external DQ evidence on OperatorConsole re-login", async () => {
    nav.search = "ws=govern&tab=statusBoard";
    window.sessionStorage.setItem("oday.operator.role", "ops-lead");
    let actor = "unit-account-A";
    let finishAccountARefresh!: (response: Response) => void;
    let accountAReads = 0;

    const { fetchMock } = stubConsoleGovernance(
      canonicalStatusSnapshot,
      false,
      (url) => {
        if (url.pathname === "/api/v1/external-data/ingestion-runs") {
          if (actor === "unit-account-A") {
            accountAReads += 1;
            if (accountAReads === 1) {
              return reply({
                items: [
                  {
                    provider_id: "listing.partner_feed",
                    status: "FAILED",
                    data_status: "BLOCKED",
                    completed_at: "2026-06-28T09:00:00+00:00",
                    accepted_count: 0,
                    quarantined_count: 0,
                    total_count: 0,
                    reason_codes: ["missing_credential"],
                    quarantine_reason_codes: [],
                  },
                ],
                count: 1,
              });
            }
            return new Promise<Response>((resolve) => {
              finishAccountARefresh = resolve;
            });
          }
          return reply({ detail: "forbidden for account B" }, 403);
        }
        if (url.pathname === "/api/v1/external-data/quarantine") {
          return actor === "unit-account-A"
            ? reply({ items: [], count: 0, history_complete: true })
            : reply({ detail: "forbidden for account B" }, 403);
        }
        return undefined;
      },
      () => ({ subject: actor, expiresAt: Math.floor(Date.now() / 1000) + 3600 }),
    );

    render(<OperatorConsole searchParams={{ ws: "govern", tab: "statusBoard" }} />);
    await consoleReadsSettled(fetchMock, ["/bootstrap", "/snapshot", "/ingestion-runs", "/quarantine"]);

    const rowA = await screen.findByTestId("governance-external-dq-row-listing.partner_feed");
    expect(rowA).toHaveTextContent("missing_credential");

    // Start a refresh under account A, then switch session to account B before it settles.
    fireEvent.click(screen.getByTestId("governance-external-dq-refresh"));
    await waitFor(() => expect(finishAccountARefresh).toBeTypeOf("function"));

    actor = "unit-account-B";
    const readsUnderAccountA = fetchMock.mock.calls.length;
    await act(async () => {
      finishAccountARefresh(
        reply({
          items: [
            {
              provider_id: "listing.partner_feed",
              status: "FAILED",
              data_status: "BLOCKED",
              completed_at: "2026-06-28T10:00:00+00:00",
              accepted_count: 0,
              quarantined_count: 0,
              total_count: 0,
              reason_codes: ["provider_mode_disabled"],
              quarantine_reason_codes: [],
            },
          ],
          count: 1,
        }),
      );
    });

    await consoleReadsSettled(fetchMock, ["/bootstrap", "/snapshot", "/ingestion-runs", "/quarantine"], readsUnderAccountA);
    await waitFor(() =>
      expect(screen.getByTestId("governance-external-dq")).toHaveAttribute(
        "data-dq-state",
        "unauthorized",
      ),
    );
    expect(screen.queryByText(/missing_credential/)).toBeNull();
    expect(screen.queryByText(/provider_mode_disabled/)).toBeNull();
  });

  it("discards a delayed OperatorConsole DQ read when the trusted tenant changes under the same subject", async () => {
    nav.search = "ws=govern&tab=statusBoard";
    window.sessionStorage.setItem("oday.operator.role", "ops-lead");
    const subject = "unit-account-shared";
    let tenantId = "tenant-A";
    let expiresAt = Math.floor(Date.now() / 1000) + 3600;
    const pendingRuns: Array<(response: Response) => void> = [];
    const refusedRun = (reasonCode: string) => reply({
      items: [{
        provider_id: "listing.partner_feed",
        status: "FAILED",
        data_status: "BLOCKED",
        completed_at: "2026-06-28T09:00:00+00:00",
        accepted_count: 0,
        quarantined_count: 0,
        total_count: 0,
        reason_codes: [reasonCode],
        quarantine_reason_codes: [],
      }],
      count: 1,
    });

    const { fetchMock } = stubConsoleGovernance(
      canonicalStatusSnapshot,
      false,
      (url) => {
        if (url.pathname === "/api/v1/external-data/ingestion-runs") {
          return new Promise<Response>((resolve) => { pendingRuns.push(resolve); });
        }
        if (url.pathname === "/api/v1/external-data/quarantine") {
          return reply({ items: [], count: 0, history_complete: true });
        }
        return undefined;
      },
      // /auth/session only carries the subject; it never changes here.
      () => ({ subject, expiresAt }),
      () => ({ actorSubjectId: subject, tenantId, expiresAt }),
    );

    render(<OperatorConsole searchParams={{ ws: "govern", tab: "statusBoard" }} />);
    await consoleReadsSettled(fetchMock, ["/bootstrap", "/snapshot"]);
    const panel = await screen.findByTestId("governance-external-dq");
    await waitFor(() => expect(pendingRuns.length).toBeGreaterThan(0));

    // Same actor/tenant session renewal keeps a delayed read publishable.
    expiresAt += 1800;
    await act(async () => { pendingRuns[pendingRuns.length - 1](refusedRun("missing_credential")); });
    await waitFor(() => expect(panel).toHaveAttribute("data-dq-state", "ready"));
    expect(screen.getByTestId("governance-external-dq-row-listing.partner_feed")).toHaveTextContent("missing_credential");

    // No storage hint carries a tenant, so only the trusted context can see the switch.
    expect(window.sessionStorage.getItem("oday.operator.tenant")).toBeNull();
    const readsBeforeRefresh = pendingRuns.length;
    fireEvent.click(screen.getByTestId("governance-external-dq-refresh"));
    await waitFor(() => expect(pendingRuns.length).toBe(readsBeforeRefresh + 1));

    tenantId = "tenant-B";
    await act(async () => { pendingRuns[pendingRuns.length - 1](refusedRun("provider_mode_disabled")); });

    await waitFor(() => expect(panel).toHaveAttribute("data-dq-state", "error"));
    expect(screen.getByTestId("governance-external-dq-error")).toHaveTextContent("無法確認目前登入作用域");
    expect(screen.queryByText(/provider_mode_disabled/)).toBeNull();
    expect(screen.queryByText(/missing_credential/)).toBeNull();
  });

  // Anonymous design fixture premise used by the original product E2E: no
  // account exists and /auth/session is explicitly absent. Only the Console's
  // own fixture admission may exempt the DQ read from the durable actor+tenant
  // pin; a signed-in account in a fixture-allowed build never is.
  function stubFixtureConsole(options: {
    session: () => { status: 200; subject: string } | { status: 404 };
    operatorContext: () => { status: 200; tenantId: string } | { status: 401 };
    runs: () => Response | Promise<Response>;
  }) {
    const operatorContextCalls: string[] = [];
    const externalReads: string[] = [];
    const expiresAt = Math.floor(Date.now() / 1000) + 3600;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input instanceof Request ? input.url : input), "http://localhost");
      if (url.pathname === "/auth/session") {
        const session = options.session();
        return session.status === 200
          ? reply({ subject: session.subject, expiresAt })
          : reply({ detail: "Anonymous design fixture; no authenticated session" }, 404);
      }
      if (url.pathname === "/auth/operator-context") {
        operatorContextCalls.push(url.pathname);
        const context = options.operatorContext();
        const session = options.session();
        return context.status === 200 && session.status === 200
          ? reply({ actorSubjectId: session.subject, tenantId: context.tenantId, expiresAt })
          : reply({ detail: "unauthorized" }, 401);
      }
      if (url.pathname === "/api/v1/operator/bootstrap") return reply(governEnvelope);
      if (url.pathname === "/api/v1/operator/governance/snapshot") return reply(canonicalStatusSnapshot);
      if (url.pathname === "/api/v1/external-data/ingestion-runs") {
        externalReads.push(url.pathname);
        return options.runs();
      }
      if (url.pathname === "/api/v1/external-data/quarantine") {
        externalReads.push(url.pathname);
        return reply({ items: [], count: 0, history_complete: true });
      }
      return reply({ detail: "not routed" }, 503);
    });
    vi.stubGlobal("fetch", fetchMock);
    return { fetchMock, operatorContextCalls, externalReads };
  }

  const fixtureRefusedRun = (reasonCode: string) => reply({
    items: [{
      provider_id: "listing.partner_feed",
      status: "FAILED",
      data_status: "BLOCKED",
      completed_at: "2026-06-28T09:00:00+00:00",
      accepted_count: 0,
      quarantined_count: 0,
      total_count: 0,
      reason_codes: [reasonCode],
      quarantine_reason_codes: [],
    }],
    count: 1,
  });

  it("reads DQ for the Console-admitted anonymous fixture without calling /auth/operator-context", async () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "false");
    nav.search = "ws=govern&tab=statusBoard";
    window.sessionStorage.setItem("oday.operator.role", "ops-lead");
    const { fetchMock, operatorContextCalls, externalReads } = stubFixtureConsole({
      session: () => ({ status: 404 }),
      operatorContext: () => ({ status: 401 }),
      runs: () => fixtureRefusedRun("provider_mode_disabled"),
    });

    render(<OperatorConsole searchParams={{ ws: "govern", tab: "statusBoard" }} />);
    await consoleReadsSettled(fetchMock, ["/bootstrap", "/snapshot", "/ingestion-runs", "/quarantine"]);
    const panel = await screen.findByTestId("governance-external-dq");
    await waitFor(() => expect(panel).toHaveAttribute("data-dq-state", "ready"));
    expect(screen.getByTestId("governance-external-dq-row-listing.partner_feed")).toHaveTextContent("provider_mode_disabled");

    fireEvent.click(screen.getByTestId("governance-external-dq-refresh"));
    await waitFor(() => expect(externalReads.filter((path) => path.endsWith("/ingestion-runs")).length).toBe(2));
    await waitFor(() => expect(panel).toHaveAttribute("data-dq-state", "ready"));
    expect(operatorContextCalls).toEqual([]);
  });

  it("drops a delayed anonymous fixture DQ read once an account signs in and then pins that account", async () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "false");
    nav.search = "ws=govern&tab=statusBoard";
    window.sessionStorage.setItem("oday.operator.role", "ops-lead");
    let signedIn = false;
    const pendingAnonymousRuns: Array<(response: Response) => void> = [];
    const { fetchMock, operatorContextCalls } = stubFixtureConsole({
      session: () => (signedIn ? { status: 200, subject: "unit-signed-in" } : { status: 404 }),
      operatorContext: () => ({ status: 200, tenantId: "tenant-signed-in" }),
      runs: () => signedIn
        ? fixtureRefusedRun("missing_credential")
        : new Promise<Response>((resolve) => { pendingAnonymousRuns.push(resolve); }),
    });

    render(<OperatorConsole searchParams={{ ws: "govern", tab: "statusBoard" }} />);
    await consoleReadsSettled(fetchMock, ["/bootstrap", "/snapshot"]);
    await screen.findByTestId("governance-external-dq");
    await waitFor(() => expect(pendingAnonymousRuns.length).toBeGreaterThan(0));
    expect(operatorContextCalls).toEqual([]);

    signedIn = true;
    const readsBeforeSignIn = fetchMock.mock.calls.length;
    await act(async () => { pendingAnonymousRuns[pendingAnonymousRuns.length - 1](fixtureRefusedRun("provider_mode_disabled")); });

    await consoleReadsSettled(fetchMock, ["/bootstrap", "/snapshot", "/ingestion-runs", "/quarantine"], readsBeforeSignIn);
    await waitFor(() => expect(operatorContextCalls.length).toBeGreaterThan(0));
    await waitFor(() => expect(screen.getByTestId("governance-external-dq")).toHaveAttribute("data-dq-state", "ready"));
    expect(screen.getByTestId("governance-external-dq-row-listing.partner_feed")).toHaveTextContent("missing_credential");
    expect(screen.queryByText(/provider_mode_disabled/)).toBeNull();
  });

  it("never lets fixture mode admit a signed-in Console account without its durable actor+tenant", async () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "false");
    nav.search = "ws=govern&tab=statusBoard";
    window.sessionStorage.setItem("oday.operator.role", "ops-lead");
    const { fetchMock, operatorContextCalls, externalReads } = stubFixtureConsole({
      session: () => ({ status: 200, subject: "unit-signed-in" }),
      operatorContext: () => ({ status: 401 }),
      runs: () => fixtureRefusedRun("provider_mode_disabled"),
    });

    render(<OperatorConsole searchParams={{ ws: "govern", tab: "statusBoard" }} />);
    await consoleReadsSettled(fetchMock, ["/bootstrap", "/snapshot"]);
    const panel = await screen.findByTestId("governance-external-dq");
    await waitFor(() => expect(panel).toHaveAttribute("data-dq-state", "error"));
    expect(screen.getByTestId("governance-external-dq-error")).toHaveTextContent("無法確認目前登入作用域");
    expect(operatorContextCalls.length).toBeGreaterThan(0);
    expect(externalReads).toEqual([]);
    expect(screen.queryByText(/provider_mode_disabled/)).toBeNull();
  });

  it("does not treat a standalone fixture-mode mount as an anonymous Console admission", async () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "false");
    const { operatorContextCalls, externalReads } = stubFixtureConsole({
      session: () => ({ status: 404 }),
      operatorContext: () => ({ status: 401 }),
      runs: () => fixtureRefusedRun("provider_mode_disabled"),
    });

    render(<GovernanceWorkspace roleId="ops-lead" canDecide={false} viewState={statusBoardView} anonymousFixtureSession />);
    const panel = await screen.findByTestId("governance-external-dq");
    await waitFor(() => expect(panel).toHaveAttribute("data-dq-state", "error"));
    expect(operatorContextCalls.length).toBeGreaterThan(0);
    expect(externalReads).toEqual([]);
  });
});
