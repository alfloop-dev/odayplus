import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DesignStoreOpsWorkspace } from "../DesignAlignedWorkspaces";

describe("Package 10 Store Ops parity", () => {
  beforeEach(() => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "false");
    vi.stubGlobal("fetch", vi.fn().mockImplementation(() => new Promise(() => {})));
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    window.sessionStorage.clear();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
  });

  it("renders the full-store four-light summary and dense three-part workspace", () => {
    render(<DesignStoreOpsWorkspace onOpenWorkflow={vi.fn()} />);

    expect(document.querySelector('[data-screen-label="Store Ops 門市營運"]')).toBeInTheDocument();
    expect(document.querySelector('[data-screen-label="Store Ops 全店四燈摘要"]')).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /紅燈 2 需立即處置/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /黃燈 1 持續觀察/ })).toBeInTheDocument();
    expect(screen.getByLabelText("門市 Issue queue")).toBeInTheDocument();
    expect(screen.getByLabelText("ISS-1024 detail")).toBeInTheDocument();
    expect(screen.getByLabelText("Action rail")).toBeInTheDocument();
    expect(screen.getByText("TREND · API SNAPSHOT")).toBeInTheDocument();
    const segments = within(screen.getByRole("group", { name: "Issue 來源分布" })).getAllByRole("img");
    expect(segments.length).toBeGreaterThan(0);
    for (const segment of segments) expect(segment).toHaveAccessibleName(/^\S.* \d+%$/);
    const stages = screen.getByRole("list", { name: "處置階段" });
    expect(within(stages).getAllByRole("listitem")).toHaveLength(8);
    expect(stages).toHaveAttribute("tabindex", "0");
  });

  it("keeps source tabs in an independent bottom card and exposes metric, timeline and AI CTA", () => {
    const onOpenWorkflow = vi.fn();
    render(<DesignStoreOpsWorkspace onOpenWorkflow={onOpenWorkflow} />);
    const source = screen.getByRole("region", { name: "證據來源明細卡片" });
    expect(source).toContainElement(screen.getByRole("tablist"));
    const fusion = screen.getByRole("heading", { name: "證據融合" }).closest("section")!;
    expect(fusion).not.toContainElement(screen.getByRole("tablist"));
    expect(screen.getByLabelText("付款失敗率趨勢")).toHaveTextContent("12.4%");
    expect(screen.getByRole("region", { name: "事件與處置時間軸" })).not.toContainElement(screen.getByRole("tablist"));
    fireEvent.click(screen.getByRole("button", { name: "採用建議並建立處置" }));
    expect(onOpenWorkflow).toHaveBeenCalledWith("action", expect.objectContaining({ id: "ISS-1024" }));
    fireEvent.keyDown(screen.getByRole("tab", { name: "Google 評價" }), { key: "ArrowRight" });
    expect(screen.getByRole("tab", { name: "客服案件" })).toHaveAttribute("aria-selected", "true");
  });

  it("applies and clears Package 10 quick filters against the Issue queue", async () => {
    render(<DesignStoreOpsWorkspace onOpenWorkflow={vi.fn()} />);

    fireEvent.click(screen.getByRole("button", { name: "設備風險" }));

    await waitFor(() => {
      expect(screen.getAllByText("冷氣遠端重啟等待核准").length).toBeGreaterThan(0);
      expect(screen.queryByText("補班日人力不足觀察中")).not.toBeInTheDocument();
    });
    expect(screen.getByText(/已套用「設備風險」/)).toBeInTheDocument();
    expect(screen.getByText("目前篩選：設備風險")).toBeInTheDocument();

    fireEvent.click(screen.getAllByRole("button", { name: "清除" })[0]);

    await waitFor(() => {
      expect(screen.getAllByText("補班日人力不足觀察中").length).toBeGreaterThan(0);
      expect(screen.queryByText("目前篩選：設備風險")).not.toBeInTheDocument();
    });
  });

  it("filters lifecycle groups and exposes evidence detail tabs", async () => {
    render(<DesignStoreOpsWorkspace onOpenWorkflow={vi.fn()} />);

    fireEvent.click(screen.getByRole("button", { name: /觀察／成效 1/ }));
    await waitFor(() => {
      expect(screen.getAllByText("補班日人力不足觀察中").length).toBeGreaterThan(0);
      expect(screen.queryByText("冷氣遠端重啟等待核准")).not.toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: /全部 3/ }));
    fireEvent.click(screen.getByRole("button", { name: /晚間負評與清潔分數同步惡化/ }));
    fireEvent.click(screen.getByRole("tab", { name: "ForecastOps" }));

    expect(screen.getByRole("tab", { name: "ForecastOps" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByText(/28 天門市營運營收預測與異常帶/)).toBeInTheDocument();
  });

  it("aborts in-flight fetch and suppresses console.error and state update on unmount", async () => {
    let capturedSignal: AbortSignal | undefined;
    const fetchMock = vi.fn().mockImplementation((_url: string, init?: RequestInit) => {
      capturedSignal = init?.signal as AbortSignal;
      return new Promise((_, reject) => {
        init?.signal?.addEventListener("abort", () => {
          const abortError = new DOMException("The user aborted a request.", "AbortError");
          reject(abortError);
        });
      });
    });
    vi.stubGlobal("fetch", fetchMock);
    const consoleErrorSpy = vi.spyOn(console, "error").mockImplementation(() => undefined);

    const { unmount } = render(<DesignStoreOpsWorkspace onOpenWorkflow={vi.fn()} />);

    expect(fetchMock).toHaveBeenCalled();
    expect(capturedSignal).toBeDefined();
    expect(capturedSignal?.aborted).toBe(false);

    unmount();

    expect(capturedSignal?.aborted).toBe(true);
    await new Promise((resolve) => setTimeout(resolve, 50));

    expect(consoleErrorSpy).not.toHaveBeenCalled();
  });

  it("aborts in-flight fetch before pagehide TypeError and suppresses console.error", async () => {
    let capturedSignal: AbortSignal | undefined;
    const fetchMock = vi.fn().mockImplementation((_url: string, init?: RequestInit) => {
      capturedSignal = init?.signal as AbortSignal;
      return new Promise((_, reject) => {
        init?.signal?.addEventListener("abort", () => {
          reject(new TypeError("Failed to fetch"));
        });
      });
    });
    vi.stubGlobal("fetch", fetchMock);
    const consoleErrorSpy = vi.spyOn(console, "error").mockImplementation(() => undefined);

    render(<DesignStoreOpsWorkspace onOpenWorkflow={vi.fn()} />);

    expect(capturedSignal).toBeDefined();
    window.dispatchEvent(new Event("pagehide"));

    await waitFor(() => expect(capturedSignal?.aborted).toBe(true));
    expect(consoleErrorSpy).not.toHaveBeenCalled();
  });

  it("logs console.error and exposes error gate on real API failure when mounted", async () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "true");
    vi.stubEnv("ODP_DATA_BINDING_MODE", "live");
    const fetchMock = vi.fn().mockRejectedValue(new Error("Network connection lost"));
    vi.stubGlobal("fetch", fetchMock);
    const consoleErrorSpy = vi.spyOn(console, "error").mockImplementation(() => undefined);

    render(<DesignStoreOpsWorkspace onOpenWorkflow={vi.fn()} />);

    await waitFor(() => {
      expect(screen.getByText(/Network connection lost/)).toBeInTheDocument();
    });
    expect(consoleErrorSpy).toHaveBeenCalledWith("Error loading Store Ops issues:", expect.any(Error));
  });

  it("handles HTTP 500 responses with error state and console.error when mounted", async () => {
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "true");
    vi.stubEnv("ODP_DATA_BINDING_MODE", "live");
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 500,
      json: async () => ({ detail: "Internal Server Error" }),
    });
    vi.stubGlobal("fetch", fetchMock);
    const consoleErrorSpy = vi.spyOn(console, "error").mockImplementation(() => undefined);

    render(<DesignStoreOpsWorkspace onOpenWorkflow={vi.fn()} />);

    await waitFor(() => {
      expect(screen.getByText(/Store Ops API returned 500/)).toBeInTheDocument();
    });
    expect(consoleErrorSpy).toHaveBeenCalledWith("Error loading Store Ops issues:", expect.any(Error));
  });
});
