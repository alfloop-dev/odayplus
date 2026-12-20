import { afterEach, describe, expect, it, vi } from "vitest";

const cookiesMock = vi.hoisted(() => vi.fn());
const headersMock = vi.hoisted(() => vi.fn());
const readWebSessionMock = vi.hoisted(() => vi.fn());

vi.mock("next/headers", () => ({
  cookies: cookiesMock,
  headers: headersMock,
}));

vi.mock("../../auth/session", () => ({
  readWebSession: readWebSessionMock,
  webSessionCookieName: "__Host-oday_web_session",
}));

import { getServerApiClient } from "../client";

describe("getServerApiClient", () => {
  const baseEnv: NodeJS.ProcessEnv = {
    NODE_ENV: "production",
    ODP_API_BASE_URL: "https://private-api.example.run.app",
    ODP_API_SERVICE_AUDIENCE: "https://api-audience.example.run.app",
  };

  afterEach(() => {
    vi.unstubAllGlobals();
    cookiesMock.mockReset();
    headersMock.mockReset();
    readWebSessionMock.mockReset();
  });

  it("attaches both user bearer token and Cloud Run service identity token in production", async () => {
    cookiesMock.mockResolvedValue({
      get: () => ({ value: "sealed-session-cookie" }),
    });
    headersMock.mockResolvedValue(new Headers({ "x-correlation-id": "corr-1" }));
    readWebSessionMock.mockResolvedValue({ accessToken: "user-jwt" });
    const resolveServiceIdentityToken = vi.fn().mockResolvedValue("cloud-run-id-token");

    const fetchMock = vi.fn(async (_url: string | URL | Request, _init?: RequestInit) =>
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    const client = await getServerApiClient({
      environment: baseEnv,
      resolveServiceIdentityToken,
    });
    expect(client).not.toBeNull();
    expect(resolveServiceIdentityToken).toHaveBeenCalledWith(baseEnv.ODP_API_SERVICE_AUDIENCE);

    await client!.getShellFranchisee();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [, init] = fetchMock.mock.calls[0]!;
    const reqHeaders = new Headers(init?.headers);
    expect(reqHeaders.get("authorization")).toBe("Bearer user-jwt");
    expect(reqHeaders.get("x-serverless-authorization")).toBe("Bearer cloud-run-id-token");
    expect(reqHeaders.get("x-correlation-id")).toBe("corr-1");
  });

  it("fails closed when ODP_API_SERVICE_AUDIENCE is missing in production", async () => {
    cookiesMock.mockResolvedValue({ get: () => ({ value: "sealed-session-cookie" }) });
    headersMock.mockResolvedValue(new Headers());
    readWebSessionMock.mockResolvedValue({ accessToken: "user-jwt" });
    const resolveServiceIdentityToken = vi.fn();

    const client = await getServerApiClient({
      environment: { ...baseEnv, ODP_API_SERVICE_AUDIENCE: "" },
      resolveServiceIdentityToken,
    });

    expect(client).toBeNull();
    expect(resolveServiceIdentityToken).not.toHaveBeenCalled();
  });

  it("fails closed when service identity resolution throws in production", async () => {
    cookiesMock.mockResolvedValue({ get: () => ({ value: "sealed-session-cookie" }) });
    headersMock.mockResolvedValue(new Headers());
    readWebSessionMock.mockResolvedValue({ accessToken: "user-jwt" });
    const resolveServiceIdentityToken = vi.fn().mockRejectedValue(new Error("metadata unavailable"));

    const client = await getServerApiClient({
      environment: baseEnv,
      resolveServiceIdentityToken,
    });

    expect(client).toBeNull();
  });

  it("fails closed when production web session has no access token", async () => {
    cookiesMock.mockResolvedValue({ get: () => undefined });
    headersMock.mockResolvedValue(new Headers());
    readWebSessionMock.mockResolvedValue(null);
    const resolveServiceIdentityToken = vi.fn();

    const client = await getServerApiClient({
      environment: baseEnv,
      resolveServiceIdentityToken,
    });

    expect(client).toBeNull();
    expect(resolveServiceIdentityToken).not.toHaveBeenCalled();
  });
});
