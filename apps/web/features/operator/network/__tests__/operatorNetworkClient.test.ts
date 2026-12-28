import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AssistedIntake } from "@oday-plus/openapi-client";
import { buildOperatorNetworkClient } from "../operatorNetworkClient";
import { intakeApi } from "../intake/intakeClient";

afterEach(() => {
  vi.clearAllTimers();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("buildOperatorNetworkClient", () => {
  it("uses the same-origin BFF whenever live data is required", () => {
    vi.stubEnv("NODE_ENV", "development");
    vi.stubEnv("ODP_REQUIRE_LIVE_DATA", "true");
    vi.stubEnv("ODP_PRODUCT_MODE", "poc");
    vi.stubEnv(
      "NEXT_PUBLIC_ODP_API_BASE_URL",
      "https://browser-visible-api.example",
    );

    const client = buildOperatorNetworkClient("ops-lead");

    expect(client?.baseUrl).toBe(window.location.origin);
  });

  it("allows an explicit direct API only in isolated test mode", () => {
    vi.stubEnv("NODE_ENV", "test");
    vi.stubEnv(
      "NEXT_PUBLIC_ODP_API_BASE_URL",
      "http://127.0.0.1:8099",
    );

    const client = buildOperatorNetworkClient("ops-lead");

    expect(client?.baseUrl).toBe("http://127.0.0.1:8099");
  });
});

const intake: AssistedIntake = {
  id: "synthetic-intake", version: 7, stage: "READY",
  originalUrl: null, canonicalUrl: null, submitter: null, owner: null,
  heatZoneId: null, sourceId: null, policy: "ASSISTED_ENTRY_ONLY",
  policyLabel: null, policyReason: null, rawSnapshot: null, snapshotId: null,
  capturedAt: null, parserVersion: null, correlationId: null,
  parsedFields: {}, matchResult: null, auditEvents: [],
};

// Fetch boundary only: headers and EOF are independently released. Abort is
// driven exclusively by the production client's actual signal, not a test timer
// or an injected AbortError. Response.json still consumes the real body stream.
function controlledFetch(status = 200) {
  let body!: ReadableStreamDefaultController<Uint8Array>;
  const response = new Response(new ReadableStream<Uint8Array>({
    start(controller) { body = controller; },
  }), { status, headers: { "content-type": "application/json", "x-correlation-id": "synthetic-read" } });
  let receiveHeaders!: () => void;
  let signal!: AbortSignal;
  const onAbort = vi.fn();
  const fetchMock = vi.fn<typeof fetch>((_url, init) => {
    if (!init?.signal) throw new Error("The production client must provide its AbortSignal");
    signal = init.signal;
    return new Promise<Response>((resolve, reject) => {
      onAbort.mockImplementation(() => {
        reject(signal.reason);
        body.error(signal.reason);
      });
      signal.addEventListener("abort", onAbort, { once: true });
      receiveHeaders = () => resolve(response);
    });
  });
  return {
    fetchMock, onAbort, response,
    get signal() { return signal; },
    receiveHeaders: () => receiveHeaders(),
    writeBody(value: unknown) {
      body.enqueue(new TextEncoder().encode(JSON.stringify(value)));
    },
    finishBody() {
      body.close();
      signal.removeEventListener("abort", onAbort);
    },
  };
}

function startIntakeGet(fetchMock: typeof fetch) {
  vi.stubGlobal("fetch", fetchMock);
  const client = buildOperatorNetworkClient("ops-lead");
  if (!client) throw new Error("Same-origin operator client must be available");
  return intakeApi.get(client, intake.id);
}

function expectSingleGet(fetchMock: ReturnType<typeof vi.fn<typeof fetch>>) {
  expect(fetchMock).toHaveBeenCalledExactlyOnceWith(
    `${window.location.origin}/api/v1/operator/network-listings/intake/${intake.id}`,
    expect.objectContaining({ method: "GET", cache: "no-store", signal: expect.any(AbortSignal) }),
  );
}

describe("operator intake GET default deadline through the real client", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-28T00:00:00.000Z"));
    vi.stubEnv("ODP_REQUIRE_LIVE_DATA", "true");
    vi.stubEnv("NEXT_PUBLIC_ODP_API_BASE_URL", "https://unused-direct-api.example");
  });

  it.each(["before headers", "after 200 headers"] as const)(
    "aborts at 5000ms, not 4999ms, while waiting %s",
    async (phase) => {
      const transport = controlledFetch();
      const settled = vi.fn();
      const result = startIntakeGet(transport.fetchMock).then((value) => { settled(value); return value; });
      expect(vi.getTimerCount()).toBe(1);
      expectSingleGet(transport.fetchMock);

      // Spending 1000ms on headers must not restart the overall deadline.
      await vi.advanceTimersByTimeAsync(1000);
      if (phase === "after 200 headers") {
        transport.receiveHeaders();
        await vi.advanceTimersByTimeAsync(0);
        expect(transport.response.status).toBe(200);
        expect(transport.response.bodyUsed).toBe(true);
      } else {
        expect(transport.response.bodyUsed).toBe(false);
      }
      await vi.advanceTimersByTimeAsync(3999);
      expect(transport.signal.aborted).toBe(false);
      expect(transport.onAbort).not.toHaveBeenCalled();
      expect(settled).not.toHaveBeenCalled();
      expect(vi.getTimerCount()).toBe(1);

      await vi.advanceTimersByTimeAsync(1);
      expect(transport.signal.aborted).toBe(true);
      expect(transport.signal.reason.name).toBe("AbortError");
      expect(transport.onAbort).toHaveBeenCalledOnce();
      expect(await result).toMatchObject({ ok: false, error: {
        status: 0, code: "ODP-INTAKE-TIMEOUT", correlationId: null,
        occurredAt: "2026-12-28T00:00:05.000Z", retryable: true,
      } });
      expect(settled).toHaveBeenCalledOnce();
      expect(vi.getTimerCount()).toBe(0);
      await vi.advanceTimersByTimeAsync(10000);
      expect(transport.onAbort).toHaveBeenCalledOnce();
      expectSingleGet(transport.fetchMock);
    },
  );

  it("waits for complete 200 body before 5000ms and clears the deadline without a late abort", async () => {
    const transport = controlledFetch();
    const settled = vi.fn();
    const result = startIntakeGet(transport.fetchMock).then((value) => { settled(value); return value; });
    await vi.advanceTimersByTimeAsync(1000);
    transport.receiveHeaders();
    transport.writeBody(intake);
    await vi.advanceTimersByTimeAsync(3999);
    // All JSON bytes are present, but EOF has not arrived: the read is pending.
    expect(transport.response.bodyUsed).toBe(true);
    expect(settled).not.toHaveBeenCalled();
    expect(transport.signal.aborted).toBe(false);
    expect(vi.getTimerCount()).toBe(1);
    transport.finishBody();
    expect(await result).toEqual({ ok: true, value: intake });
    expect(vi.getTimerCount()).toBe(0);
    await vi.advanceTimersByTimeAsync(10001);
    expect(transport.signal.aborted).toBe(false);
    expect(transport.onAbort).not.toHaveBeenCalled();
    expect(settled).toHaveBeenCalledOnce();
    expectSingleGet(transport.fetchMock);
  });

  it("keeps a fully read 503 as an HTTP failure, preserves server detail, and clears the timer", async () => {
    const transport = controlledFetch(503);
    const result = startIntakeGet(transport.fetchMock);
    transport.receiveHeaders();
    transport.writeBody({ detail: "Synthetic service unavailable" });
    transport.finishBody();
    expect(await result).toMatchObject({ ok: false, error: {
      status: 503, code: "ODP-INTAKE-HTTP-503", summary: "Synthetic service unavailable",
      correlationId: "synthetic-read", retryable: true,
    } });
    expect(transport.response.bodyUsed).toBe(true);
    expect(vi.getTimerCount()).toBe(0);
    await vi.advanceTimersByTimeAsync(15000);
    expect(transport.signal.aborted).toBe(false);
    expect(transport.onAbort).not.toHaveBeenCalled();
    expectSingleGet(transport.fetchMock);
  });

  it("keeps a normal fetch rejection as NETWORK, not TIMEOUT, and clears the timer", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockRejectedValue(new TypeError("Synthetic network failure"));
    const result = startIntakeGet(fetchMock);
    const signal = fetchMock.mock.calls[0][1]?.signal;
    expect(await result).toMatchObject({ ok: false, error: {
      status: 0, code: "ODP-INTAKE-NETWORK", correlationId: null, retryable: true,
    } });
    expect(vi.getTimerCount()).toBe(0);
    await vi.advanceTimersByTimeAsync(15000);
    expect(signal?.aborted).toBe(false);
    expectSingleGet(fetchMock);
  });
});
