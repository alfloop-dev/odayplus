import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DesignTodayWorkspace } from "../DesignAlignedWorkspaces";
import { GrowthWorkspace } from "../GrowthWorkspace";
import { FIXTURE_FRESHNESS, GROWTH_ITEMS, PRICEOPS_RECOMMENDATIONS, SEGMENTS } from "../growthViewModel";
import { normalizeShellEnvelope, TodayWorkspace } from "../TodayWorkspace";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));

// Shape of a live dev bootstrap today.queue id (materialized forecast alert).
const RAW_TODAY_ID = "ISS-FC-forecast-alert-edba8cd9-18f2-5699-9428-5c52a4afa10d";
const RAW_GROWTH_ID = "GRW-synthetic-campaign-7d1e0c52-9a6b-4f3e-8c21-2b5f0d4e9a17";

function visibleText(element: Element): string {
  return element.textContent ?? "";
}

describe("Today and Growth keep raw machine ids out of visible text", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllEnvs();
  });

  it("Today queue row carries the raw id only as title/data attribute and still routes by it", () => {
    const onTargetSelect = vi.fn();
    const envelope = normalizeShellEnvelope({
      today: {
        queue: [{
          id: RAW_TODAY_ID,
          title: "預測營收低於選址預期",
          description: "台南市東區門市",
          meta: "ForecastOps",
          owner: "營運主管",
          status: "new",
          tone: "danger",
          target: { workspace: "store", entityId: RAW_TODAY_ID, tab: "triage" },
        }],
      },
    }, { allowFixtureFallback: false });

    render(<TodayWorkspace envelope={envelope} onApprovalDecision={vi.fn()} onTargetSelect={onTargetSelect} />);

    const queue = screen.getByTestId("operator-today-queue");
    const row = queue.querySelector<HTMLButtonElement>(`[data-today-item-id="${RAW_TODAY_ID}"]`);
    expect(row).not.toBeNull();
    expect(row).toHaveAttribute("title", RAW_TODAY_ID);
    expect(visibleText(row!)).not.toContain(RAW_TODAY_ID);
    expect(visibleText(queue)).not.toContain(RAW_TODAY_ID);
    expect(within(row!).getByText("台南市東區門市")).toBeInTheDocument();

    fireEvent.click(row!);
    expect(onTargetSelect).toHaveBeenCalledWith(
      { workspace: "store", entityId: RAW_TODAY_ID, tab: "triage" },
      RAW_TODAY_ID,
    );
  });

  it("design Today row carries the raw id only as title/data attribute", () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "false");
    render(
      <DesignTodayWorkspace
        onQueueSelect={vi.fn()}
        todayRows={[{
          id: RAW_TODAY_ID,
          title: "預測營收低於選址預期",
          store: "台南市東區門市",
          tone: "danger",
          signals: ["需求紅燈"],
          state: "待處理",
          owner: "營運主管",
        }]}
      />,
    );

    const panel = screen.getByLabelText("今天最需要處理");
    const row = panel.querySelector<HTMLButtonElement>(`[data-today-item-id="${RAW_TODAY_ID}"]`);
    expect(row).not.toBeNull();
    expect(row).toHaveAttribute("title", RAW_TODAY_ID);
    expect(visibleText(panel)).not.toContain(RAW_TODAY_ID);
    expect(within(row!).getByText("預測營收低於選址預期")).toBeInTheDocument();
    expect(within(row!).getByText("台南市東區門市")).toBeInTheDocument();
  });

  it("Growth list item and detail heading keep routing/test ids while hiding the raw id text", () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "false");
    const item = { ...GROWTH_ITEMS[0], id: RAW_GROWTH_ID };
    const apiData = {
      availability: "fixture" as const, freshness: FIXTURE_FRESHNESS, fromApi: false,
      segments: SEGMENTS, recommendations: PRICEOPS_RECOMMENDATIONS, items: [item],
    };

    render(<GrowthWorkspace searchParams={{ item: RAW_GROWTH_ID }} apiData={apiData} />);

    const card = screen.getByTestId(`growth-item-${RAW_GROWTH_ID}`);
    expect(card).toHaveAttribute("data-growth-item-id", RAW_GROWTH_ID);
    expect(card).toHaveAttribute("title", RAW_GROWTH_ID);
    expect(new URL(card.getAttribute("href")!, "http://localhost").searchParams.get("item")).toBe(RAW_GROWTH_ID);
    expect(visibleText(card)).not.toContain(RAW_GROWTH_ID);
    expect(within(card).getByText(item.name)).toBeInTheDocument();

    const detail = screen.getByTestId("growth-item-detail");
    const heading = detail.querySelector(`[data-growth-item-id="${RAW_GROWTH_ID}"]`);
    expect(heading).not.toBeNull();
    expect(heading).toHaveAttribute("title", RAW_GROWTH_ID);
    expect(visibleText(detail)).not.toContain(RAW_GROWTH_ID);
    expect(within(detail).getByText(item.name)).toBeInTheDocument();

    expect(visibleText(screen.getByTestId("growth-item-table"))).not.toContain(RAW_GROWTH_ID);
  });
});
