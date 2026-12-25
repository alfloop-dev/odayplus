/**
 * DEV-FIX-44CEAD85F8985DEC — a data refresh must not reset the user's view.
 *
 * The URL-derived `viewState` is applied when it changes, never because the
 * snapshot was read again or a decision settled. Every response here is local
 * synthetic data; the second snapshot is held open so the order "user picks a
 * view, then the refresh lands" is fixed instead of left to timing.
 */
import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { GovernanceWorkspace } from "../GovernanceWorkspace";
import { readGovernanceViewState, type GovernanceViewState } from "../governance/governanceUrlState";

const first = {
  id: "APR-SYN-1", module: "Network", title: "First synthetic approval", requestor: "Expansion",
  submittedAt: "2026-07-24T00:00:00Z", status: "pending", priority: "high", owner: "展店經理",
  entityRef: "SITE-SYN-1", summary: "Synthetic review one.", systemRecommendation: "WAIT",
  evidence: [
    { id: "EV-SYN-1A", label: "Synthetic score", type: "model", state: "ready" },
    { id: "EV-SYN-1B", label: "Synthetic dataset", type: "dataset", state: "stale" },
  ],
};
const second = {
  ...first, id: "APR-SYN-2", title: "Second synthetic approval", entityRef: "SITE-SYN-2",
  evidence: [
    { id: "EV-SYN-2A", label: "Second synthetic score", type: "model", state: "ready" },
    { id: "EV-SYN-2B", label: "Second synthetic dataset", type: "dataset", state: "ready" },
  ],
};
const auditRow = (id: string, category: string, action: string) => ({
  id, category, action, timestamp: "2026-07-24T00:10:00Z", actor: "Synthetic actor", module: "Network",
  entityRef: "SITE-SYN-1", summary: `${action} summary`, correlationId: `corr-${id}`,
});
const snapshot = {
  approvals: [first, second],
  decisions: [],
  auditRows: [auditRow("AUD-CAM", "camera", "Camera evidence opened"), auditRow("AUD-EXP", "export", "Earlier export")],
  evidencePackages: [],
  statusBoard: {
    dataQuality: [{ source: "Listings", status: "ready", good: true, note: "synthetic" }],
    models: [], connectors: [], sla: [], users: [], runbooks: [],
  },
  source: "operator-governance-production",
  actionAuthority: { verified: true, systemRoles: ["operations_manager"], decide: true, exportEvidence: true },
};
// Marks that the held refresh, not the first read, is what is on screen.
const refreshed = { ...snapshot, auditRows: [auditRow("AUD-NEW", "camera", "Refreshed camera row"), ...snapshot.auditRows] };

const at = (query: string) => readGovernanceViewState(new URLSearchParams(`ws=govern&${query}`));

/** First snapshot answers at once; every later one, and every write, waits to be settled. */
function holdRefreshes() {
  let reads = 0;
  const heldSnapshots: Array<(response: Response) => void> = [];
  const heldWrites: Array<(response: Response) => void> = [];
  const transport = vi.fn((input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    if (init?.method === "POST") return new Promise((resolve) => { heldWrites.push(resolve); });
    if (String(input).endsWith("/snapshot")) {
      reads += 1;
      return reads === 1 ? Promise.resolve(Response.json(snapshot)) : new Promise((resolve) => { heldSnapshots.push(resolve); });
    }
    return Promise.resolve(Response.json({ items: [] }));
  });
  vi.stubGlobal("fetch", transport);
  const settle = async (held: Array<(response: Response) => void>, body: unknown, status = 200) => {
    await waitFor(() => expect(held).toHaveLength(1));
    await act(async () => { held.shift()!(Response.json(body, { status })); });
  };
  return {
    writes: () => transport.mock.calls.filter(([, init]) => init?.method === "POST"),
    pendingRefresh: () => waitFor(() => expect(heldSnapshots).toHaveLength(1)),
    settleWrite: (body: unknown, status?: number) => settle(heldWrites, body, status),
    settleRefresh: (body: unknown = refreshed) => settle(heldSnapshots, body),
  };
}

const tab = (id: string) => screen.getByTestId(`governance-tab-${id}`);
const expectTab = (id: string) => expect(tab(id)).toHaveAttribute("aria-current", "page");
const auditFilter = (name: string) =>
  within(screen.getByLabelText("Audit category filters")).getByRole("button", { name });
const pickApproval = (title: string) =>
  fireEvent.click(within(screen.getByLabelText("核准佇列")).getByRole("button", { name: new RegExp(title) }));
const evidenceChip = (name: RegExp) =>
  within(screen.getByRole("region", { name: "隨附證據" })).getByRole("button", { name });
const expectApproval = (title: string) =>
  expect(within(screen.getByRole("article", { name: "Approval detail" })).getByRole("heading", { level: 2 })).toHaveTextContent(title);
const expectEvidence = (id: string) => expect(screen.getByTestId("governance-selected-evidence")).toHaveTextContent(id);

describe("Governance refresh keeps the view the user chose (local synthetic data)", () => {
  beforeEach(() => { vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "false"); });
  afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllEnvs(); vi.unstubAllGlobals(); });

  async function exportThenHoldRefresh(viewState: GovernanceViewState) {
    const server = holdRefreshes();
    render(<GovernanceWorkspace roleId="ops-lead" viewState={viewState} />);
    await waitFor(() => expect(screen.getByTestId("governance-export-button")).toBeEnabled());
    fireEvent.click(screen.getByTestId("governance-export-button"));
    await waitFor(() => expect(server.writes()).toHaveLength(1));
    // The loader accepts only an acknowledgement of the exact requested scope.
    const scope = JSON.parse(server.writes()[0][1]!.body as string);
    await server.settleWrite({ package: {
      id: "EVD-SYN", file: "EVD-SYN.pdf", size: "1 MB", format: scope.format, scope,
      range: `${scope.dateFrom} – ${scope.dateTo}`, generatedAt: "2026-07-24 12:00",
      correlationId: "corr-syn-export", retentionPolicy: "7 days",
    } });
    expect(await screen.findByTestId("evidence-package-result")).toHaveTextContent("EVD-SYN.pdf");
    await server.pendingRefresh();
    return server;
  }

  it("stays on the audit tab and category picked while the export refresh was in flight", async () => {
    const server = await exportThenHoldRefresh(at("tab=evidencePackage"));
    fireEvent.click(tab("audit"));
    fireEvent.click(auditFilter("影像調閱"));
    await server.settleRefresh();
    expectTab("audit");
    expect(screen.getByRole("region", { name: "Audit Trail" })).toHaveTextContent("Refreshed camera row");
    expect(auditFilter("影像調閱")).toHaveAttribute("aria-current", "true");
    expect(screen.queryByText("Earlier export")).not.toBeInTheDocument();
  });

  it.each([
    ["no record", "tab=evidencePackage"],
    ["another record", "tab=evidencePackage&entity=APR-SYN-1&evidence=EV-SYN-1A"],
  ])("keeps the approval and evidence picked during the refresh when the URL names %s", async (_case, query) => {
    const server = await exportThenHoldRefresh(at(query));
    fireEvent.click(tab("approvals"));
    pickApproval(second.title);
    fireEvent.click(evidenceChip(/Second synthetic dataset/));
    expectEvidence("EV-SYN-2B");
    await server.settleRefresh();
    expectTab("approvals");
    expectApproval(second.title);
    expectEvidence("EV-SYN-2B");
  });

  it.each(["confirmed", "unconfirmed"] as const)("keeps the user's view after a %s decision settles", async (outcome) => {
    const server = holdRefreshes();
    render(<GovernanceWorkspace roleId="ops-lead" viewState={at("tab=audit&entity=APR-SYN-1&auditCategory=export")} />);
    await screen.findByText("Earlier export");
    fireEvent.click(auditFilter("影像調閱"));
    fireEvent.click(tab("approvals"));
    pickApproval(second.title);
    fireEvent.click(evidenceChip(/Second synthetic dataset/));
    fireEvent.click(screen.getByRole("button", { name: "核准" }));
    if (outcome === "confirmed") {
      await server.settleWrite({ approvalId: second.id, action: "approve", finalDecision: "Approved", status: "approved" });
      await server.settleRefresh({ ...refreshed, approvals: [first, { ...second, status: "approved" }] });
    } else {
      await server.settleWrite({ detail: "Synthetic unconfirmed result" }, 503);
    }
    await waitFor(() => expect(tab("audit")).toBeEnabled());
    expectTab("approvals");
    expectApproval(second.title);
    expectEvidence("EV-SYN-2B");
    fireEvent.click(tab("audit"));
    expect(auditFilter("影像調閱")).toHaveAttribute("aria-current", "true");
  });

  it("still follows every field of a URL that really changes, including back to an earlier URL", async () => {
    holdRefreshes();
    const start = at("tab=approvals&entity=APR-SYN-1&evidence=EV-SYN-1A");
    const view = render(<GovernanceWorkspace roleId="ops-lead" viewState={start} />);
    await waitFor(() => expectEvidence("EV-SYN-1A"));
    expectApproval(first.title);
    view.rerender(<GovernanceWorkspace roleId="ops-lead" viewState={at("tab=approvals&entity=APR-SYN-2&evidence=EV-SYN-2A")} />);
    expectApproval(second.title);
    expectEvidence("EV-SYN-2A");
    view.rerender(<GovernanceWorkspace roleId="ops-lead" viewState={at("tab=audit&entity=APR-SYN-2&auditCategory=export")} />);
    expectTab("audit");
    expect(auditFilter("匯出")).toHaveAttribute("aria-current", "true");
    view.rerender(<GovernanceWorkspace roleId="ops-lead" viewState={{ ...start }} />);
    expectTab("approvals");
    expectApproval(first.title);
    expectEvidence("EV-SYN-1A");
  });

  it("applies a URL change received during a decision once, after the decision settles", async () => {
    const server = holdRefreshes();
    const view = render(<GovernanceWorkspace roleId="ops-lead" viewState={at("tab=approvals&entity=APR-SYN-2&evidence=EV-SYN-2A")} />);
    await waitFor(() => expectEvidence("EV-SYN-2A"));
    fireEvent.click(await screen.findByRole("button", { name: "核准" }));
    const next = at("tab=audit&entity=APR-SYN-1&evidence=EV-SYN-1B&auditCategory=export");
    view.rerender(<GovernanceWorkspace roleId="ops-lead" viewState={next} />);
    await server.settleWrite({ approvalId: second.id, action: "approve", finalDecision: "Approved", status: "approved" });
    await server.pendingRefresh();
    expectTab("approvals");
    expectApproval(second.title);
    await server.settleRefresh();
    await waitFor(() => expectTab("audit"));
    expect(auditFilter("匯出")).toHaveAttribute("aria-current", "true");
    fireEvent.click(tab("approvals"));
    expectApproval(first.title);
    expectEvidence("EV-SYN-1B");

    // Applied once: a later refresh must not bring that URL back again.
    pickApproval(second.title);
    view.rerender(<GovernanceWorkspace roleId="ops-lead" canonicalMonitoringScopeKey="synthetic-reload" viewState={next} />);
    await server.settleRefresh({ ...refreshed, approvals: [{ ...first }, { ...second }] });
    expectTab("approvals");
    expectApproval(second.title);
  });

  it("never substitutes another approval for an out-of-scope URL target across refreshes", async () => {
    const server = holdRefreshes();
    const target = at("tab=approvals&entity=APR-NOT-IN-SCOPE");
    const view = render(<GovernanceWorkspace roleId="ops-lead" viewState={target} />);
    expect(await screen.findByTestId("governance-approval-unavailable")).toHaveTextContent("指定核准項目未取得");
    view.rerender(<GovernanceWorkspace roleId="ops-lead" canonicalMonitoringScopeKey="synthetic-reload" viewState={target} />);
    await server.settleRefresh();
    expect(screen.getByTestId("governance-approval-unavailable")).toHaveTextContent("指定核准項目未取得");
    expect(screen.queryByRole("button", { name: "核准" })).not.toBeInTheDocument();
  });
});
