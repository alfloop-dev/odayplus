import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DesignStoreOpsWorkspace } from "../DesignAlignedWorkspaces";
import { StoreOpsWorkflowDialogs } from "../StoreOpsWorkflowDialogs";
import {
  formatIssueDialogSubtitle,
  formatIssueHeroMeta,
  formatSla,
  formatSlaDeadline,
} from "../storeOpsViewModel";
import { nativeWorkflowRecordCases, reviewIssue } from "./storeOpsPersistedReviews.fixtures";
import type { EvidenceItem, Issue, Store } from "../types";

const RAW_MATERIALIZED_ID = "ISS-FC-forecast-alert-47e3f2c6-c405-5339-aebb-2aa254516f0f";

const liveStoreWithoutCity: Store = {
  id: "store-tainan-east",
  name: "台南市東區門市",
  district: "TNN-EAST",
  city: "",
  manager: "",
  lights: {
    demand: "red",
    operations: null,
    staffing: null,
    margin: null,
  },
  riskScore: null,
};

const liveForecastIssue: Issue = {
  id: RAW_MATERIALIZED_ID,
  title: "預測營收低於選址預期",
  storeId: liveStoreWithoutCity.id,
  storeName: liveStoreWithoutCity.name,
  status: "new",
  severity: "critical",
  source: "forecastOps",
  ownerRoleId: "opsLead",
  ownerName: "營運主管",
  slaDueAt: "2026-11-23T12:00:00.000Z",
  createdAt: "2026-11-23T08:00:00.000Z",
  updatedAt: "2026-11-23T08:00:00.000Z",
  evidenceIds: ["EV-FC-forecast-alert-47e3f2c6-c405-5339-aebb-2aa254516f0f"],
  summary: "需求燈號：紅燈；原因：預測營收低於選址預期",
};

const liveForecastEvidence: EvidenceItem = {
  id: "EV-FC-forecast-alert-47e3f2c6-c405-5339-aebb-2aa254516f0f",
  issueId: RAW_MATERIALIZED_ID,
  kind: "forecastOps",
  title: "需求四燈告警",
  sourceLabel: "ForecastOps",
  summary: "需求燈號：紅燈；原因：預測營收低於選址預期",
  polarity: "supporting",
  confidence: null,
  occurredAt: "2026-11-23T08:00:00.000Z",
};

describe("Store Ops issue display labels and SLA formatting", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
  });

  it("hides raw issue ids in queue rows and issue hero while preserving data/aria identity and omitting empty city", async () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "true");
    vi.spyOn(Date, "now").mockReturnValue(Date.parse("2026-12-01T08:00:00.000Z"));
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/api/v1/operator/store-ops/issues")) {
          return Promise.resolve({
            ok: true,
            status: 200,
            json: async () => ({
              stores: [liveStoreWithoutCity],
              issues: [liveForecastIssue],
              evidence: [liveForecastEvidence],
              auditEvents: [],
              fourLightSummary: [],
              count: 1,
            }),
          });
        }
        return Promise.resolve({ ok: false, status: 404, json: async () => ({}) });
      }),
    );

    const onOpenWorkflow = vi.fn();
    render(<DesignStoreOpsWorkspace onOpenWorkflow={onOpenWorkflow} />);

    const detail = await screen.findByLabelText(`${RAW_MATERIALIZED_ID} detail`);
    const queue = screen.getByLabelText("門市 Issue queue");

    expect(queue).not.toHaveTextContent(RAW_MATERIALIZED_ID);
    expect(detail).not.toHaveTextContent(RAW_MATERIALIZED_ID);

    const queueRow = queue.querySelector<HTMLButtonElement>(`[data-issue-id="${RAW_MATERIALIZED_ID}"]`);
    expect(queueRow).not.toBeNull();
    expect(queueRow).toHaveAttribute("title", RAW_MATERIALIZED_ID);
    expect(queueRow).toHaveTextContent("預測營收低於選址預期");
    expect(queueRow).toHaveTextContent("台南市東區門市・ForecastOps");
    expect(queueRow).toHaveTextContent("overdue");

    const hero = detail.querySelector(`[data-issue-id="${RAW_MATERIALIZED_ID}"]`);
    expect(hero).not.toBeNull();
    expect(hero).toHaveTextContent("台南市東區門市 · ForecastOps");
    expect(hero).not.toHaveTextContent("台南市東區門市 ·  · ForecastOps");
    expect(hero).not.toHaveTextContent("· ·");

    const actionRail = screen.getByLabelText("Action rail");
    expect(actionRail).toHaveTextContent("overdue");
    expect(actionRail).toHaveTextContent("11/23 12:00Z（已逾期）");
    expect(actionRail).not.toHaveTextContent("今日 11/23");

    fireEvent.click(within(actionRail).getByRole("button", { name: "完成 Triage" }));
    expect(onOpenWorkflow).toHaveBeenCalledWith(
      "triage",
      expect.objectContaining({ id: RAW_MATERIALIZED_ID }),
    );
  });

  it("uses human context instead of raw id in workflow dialog headers and keeps id in attributes", () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "true");

    render(
      <StoreOpsWorkflowDialogs
        activeDialog="triage"
        issue={liveForecastIssue}
        onClose={vi.fn()}
      />,
    );

    const dialog = screen.getByRole("dialog");
    expect(dialog).not.toHaveTextContent(RAW_MATERIALIZED_ID);
    const subtitle = within(dialog).getByText("台南市東區門市 · 預測營收低於選址預期");
    expect(subtitle).toHaveAttribute("data-issue-id", RAW_MATERIALIZED_ID);
    expect(subtitle).toHaveAttribute("title", RAW_MATERIALIZED_ID);
    expect(subtitle).toHaveStyle({
      overflow: "hidden",
      textOverflow: "ellipsis",
      whiteSpace: "nowrap",
    });
  });

  it("defaults triage notes empty instead of issue.summary and restores saved draft notes", () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "true");

    const { rerender } = render(
      <StoreOpsWorkflowDialogs
        activeDialog="triage"
        issue={liveForecastIssue}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByLabelText("研判備註（選填）")).toHaveValue("");
    expect(screen.getByLabelText("研判備註（選填）")).not.toHaveValue(liveForecastIssue.summary);

    const savedTriage = nativeWorkflowRecordCases.find((row) => row.action === "triage")!;
    rerender(
      <StoreOpsWorkflowDialogs
        activeDialog="triage"
        issue={{ ...reviewIssue, workflowRecords: [savedTriage.record] }}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByLabelText("研判備註（選填）")).toHaveValue("保存人工研判");
  });

  it("computes formatSla overdue vs left against explicit now and real current time by default", () => {
    expect(formatSla("2026-11-23T12:00:00.000Z", "2026-12-01T08:00:00.000Z")).toBe("188h 0m overdue");
    expect(formatSla("2026-12-01T11:30:00.000Z", "2026-12-01T08:00:00.000Z")).toBe("3h 30m left");
    expect(formatSla("2026-12-01T08:00:00.000Z", "2026-12-01T08:00:00.000Z")).toBe("0m left");
    expect(formatSla("2026-12-01T07:59:50.000Z", "2026-12-01T08:00:00.000Z")).toBe("1m overdue");

    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-01T08:00:00.000Z"));
    expect(formatSla("2026-11-23T12:00:00.000Z")).toBe("188h 0m overdue");
    expect(formatSla("2026-12-01T09:15:00.000Z")).toBe("1h 15m left");
  });

  it("formats SLA deadline with 今日 only when due date is today and marks past due dates as 已逾期", () => {
    const now = "2026-12-01T08:00:00.000Z";
    expect(formatSlaDeadline("2026-12-01T14:30:00.000Z", now)).toBe("今日 12/01 14:30Z 前完成");
    expect(formatSlaDeadline("2026-12-03T14:30:00.000Z", now)).toBe("12/03 14:30Z 前完成");
    expect(formatSlaDeadline("2026-12-01T06:00:00.000Z", now)).toBe("今日 12/01 06:00Z（已逾期）");
    expect(formatSlaDeadline("2026-11-23T12:00:00.000Z", now)).toBe("11/23 12:00Z（已逾期）");
    expect(formatSlaDeadline("2025-11-23T12:00:00.000Z", now)).toBe("2025/11/23 12:00Z（已逾期）");
  });

  it("omits empty segments in hero meta and dialog subtitle", () => {
    expect(
      formatIssueHeroMeta({ storeName: "台南市東區門市", source: "forecastOps" }, { city: "" }),
    ).toBe("台南市東區門市 · ForecastOps");
    expect(
      formatIssueHeroMeta({ storeName: "台南市東區門市", source: "forecastOps" }, { city: "   " }),
    ).toBe("台南市東區門市 · ForecastOps");
    expect(
      formatIssueHeroMeta({ storeName: "台南市東區門市", source: "forecastOps" }, undefined),
    ).toBe("台南市東區門市 · ForecastOps");
    expect(
      formatIssueHeroMeta({ storeName: "台北信義 A11", source: "multiSignal" }, { city: "Taipei" }),
    ).toBe("台北信義 A11 · Taipei · Multi-signal");
    expect(formatIssueDialogSubtitle({ storeName: "台南市東區門市", title: "預測營收低於選址預期" })).toBe(
      "台南市東區門市 · 預測營收低於選址預期",
    );
    expect(formatIssueDialogSubtitle({ storeName: "", title: "預測營收低於選址預期" })).toBe(
      "預測營收低於選址預期",
    );
  });
});
