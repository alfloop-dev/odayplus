import { NextRequest } from "next/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { downloadCanonicalEvidence } from "../../../../features/operator/governance/canonicalEvidenceApi";
import { resolveGoogleMetadataIdentityToken } from "../cloudRunIdentity";
import { localJwtExpiresAt, mintLocalJwt } from "../localAuth";
import { buildUpstreamHeaders, proxyApiRequest } from "../proxy";
import {
  readWebSession,
  sealWebSessionReference,
  webSessionCookieName,
} from "../session";
import { MockSessionStore, setSessionStoreForTests } from "../sessionStore";

const SECRET = "test-session-secret-with-at-least-32-bytes";
let testSessionStore: MockSessionStore;

beforeEach(() => {
  testSessionStore = new MockSessionStore();
  setSessionStoreForTests(testSessionStore);
});

afterEach(() => {
  setSessionStoreForTests(undefined);
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("production BFF", () => {
  it("strips browser identity and injects the session bearer", () => {
    const browserHeaders = new Headers({
      authorization: "Bearer attacker-token",
      "x-subject-id": "attacker",
      "x-tenant-id": "attacker-tenant",
      "x-roles": "admin",
      "x-operator-role": "ops-lead",
      "x-serverless-authorization": "Bearer attacker-service-token",
      "idempotency-key": "idem-1",
      "content-type": "application/json",
    });
    const result = buildUpstreamHeaders({
      requestHeaders: browserHeaders,
      accessToken: "real-access-token",
      allowLegacyIdentity: false,
      serviceIdentityToken: "real-service-token",
    });

    expect(result.get("authorization")).toBe("Bearer real-access-token");
    expect(result.get("x-serverless-authorization")).toBe(
      "Bearer real-service-token",
    );
    expect(result.get("x-subject-id")).toBeNull();
    expect(result.get("x-tenant-id")).toBeNull();
    expect(result.get("x-roles")).toBeNull();
    expect(result.get("x-operator-role")).toBe("ops-lead");
    expect(result.get("idempotency-key")).toBe("idem-1");
  });

  it("forwards through the configured upstream with only session identity", async () => {
    vi.stubEnv("ODP_WEB_SESSION_SECRET", SECRET);
    const now = Math.floor(Date.now() / 1000);
    const session = {
      kind: "web-session",
      sid: "session-123",
      provider: "oidc",
      issuedAt: now,
      expiresAt: now + 600,
    } as const;
    await testSessionStore.createSession({
      sessionId: "session-123",
      accountId: "account-123",
      provider: "oidc",
      accessToken: "real-access-token",
      subject: "user-123",
      idleTimeoutMs: 30 * 60 * 1000,
      absoluteLifetimeMs: 8 * 60 * 60 * 1000,
    });
    const cookie = await sealWebSessionReference(session, SECRET);
    const fetchMock = vi.fn(async (_url: URL, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      expect(headers.get("authorization")).toBe("Bearer real-access-token");
      expect(headers.get("x-serverless-authorization")).toBe(
        "Bearer service-identity-token",
      );
      expect(headers.get("x-subject-id")).toBeNull();
      expect(headers.get("x-tenant-id")).toBeNull();
      expect(headers.get("x-roles")).toBeNull();
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: {
          "content-type": "application/json",
          "x-serverless-authorization": "Bearer must-not-leak",
        },
      });
    });
    vi.stubGlobal("fetch", fetchMock);
    const request = new NextRequest(
      "https://web.example/api/v1/operator/bootstrap?view=today",
      {
        headers: {
          "x-subject-id": "attacker",
          "x-tenant-id": "attacker-tenant",
          "x-roles": "admin",
        },
      },
    );
    request.cookies.set(webSessionCookieName, cookie);
    expect(request.cookies.get(webSessionCookieName)?.value).toBe(cookie);
    await expect(readWebSession(cookie)).resolves.toMatchObject({
      sid: session.sid,
      subject: "user-123",
      accessToken: "real-access-token",
    });

    const response = await proxyApiRequest(
      request,
      "/api/v1/operator/bootstrap",
      {
        NODE_ENV: "production",
        ODP_API_BASE_URL: "https://api.internal.example",
        ODP_API_SERVICE_AUDIENCE: "https://api.internal.example",
      },
      {
        resolveServiceIdentityToken: async (audience) => {
          expect(audience).toBe("https://api.internal.example");
          return "service-identity-token";
        },
      },
    );

    expect(response.status).toBe(200);
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(response.headers.get("x-serverless-authorization")).toBeNull();
    expect(String(fetchMock.mock.calls[0]?.[0])).toBe(
      "https://api.internal.example/api/v1/operator/bootstrap?view=today",
    );
  });

  it("renews an expired local token before forwarding to the API", async () => {
    vi.stubEnv("ODP_WEB_SESSION_SECRET", SECRET);
    const now = Math.floor(Date.now() / 1000);
    const signingSecret = "test-local-signing-material-at-least-32-bytes";
    const expiredToken = await mintLocalJwt({
      subject: "account-local",
      sid: "session-local",
      tenantId: "tenant-local",
      nowSeconds: now - 600,
      expiresInSeconds: 300,
      signingSecret,
    });
    await testSessionStore.createSession({
      sessionId: "session-local",
      accountId: "account-local",
      provider: "local_password",
      accessToken: expiredToken,
      subject: "operator",
      tenantId: "tenant-local",
      idleTimeoutMs: 30 * 60 * 1000,
      absoluteLifetimeMs: 8 * 60 * 60 * 1000,
    });
    const cookie = await sealWebSessionReference(
      {
        kind: "web-session",
        sid: "session-local",
        provider: "local_password",
        issuedAt: now - 60,
        expiresAt: now + 600,
      },
      SECRET,
    );
    let forwardedToken = "";
    const fetchMock = vi.fn(async (_url: URL, init?: RequestInit) => {
      forwardedToken =
        new Headers(init?.headers)
          .get("authorization")
          ?.replace(/^Bearer /, "") || "";
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });
    vi.stubGlobal("fetch", fetchMock);
    const request = new NextRequest(
      "https://web.example/api/v1/operator/bootstrap",
    );
    request.cookies.set(webSessionCookieName, cookie);

    const response = await proxyApiRequest(
      request,
      "/api/v1/operator/bootstrap",
      {
        NODE_ENV: "production",
        ODP_API_BASE_URL: "https://api.internal.example",
        ODP_API_SERVICE_AUDIENCE: "https://api.internal.example",
        ODP_IDENTITY_TOKEN_SIGNING_KEY: signingSecret,
        ODP_AUTH_LOCAL_ISSUER: "urn:odp:identity:local",
        ODP_AUTH_AUDIENCES: "https://api.internal.example",
      },
      {
        resolveServiceIdentityToken: async () => "service-identity-token",
      },
    );

    expect(response.status).toBe(200);
    expect(forwardedToken).not.toBe(expiredToken);
    expect(localJwtExpiresAt(forwardedToken)).toBeGreaterThan(now);
    await expect(
      testSessionStore.validateSession("session-local"),
    ).resolves.toMatchObject({ accessToken: forwardedToken });
  });

  it("fails closed before contacting the upstream without a session", async () => {
    vi.stubEnv("ODP_WEB_SESSION_SECRET", SECRET);
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const response = await proxyApiRequest(
      new NextRequest("https://web.example/api/v1/operator/bootstrap"),
      "/api/v1/operator/bootstrap",
      {
        NODE_ENV: "production",
        ODP_API_BASE_URL: "https://api.internal.example",
      },
    );

    expect(response.status).toBe(401);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("fails closed when the production API base URL is missing", async () => {
    vi.stubEnv("ODP_WEB_SESSION_SECRET", SECRET);
    const cookie = await productionSessionCookie();
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const request = new NextRequest(
      "https://web.example/api/v1/operator/bootstrap",
    );
    request.cookies.set(webSessionCookieName, cookie);

    const response = await proxyApiRequest(
      request,
      "/api/v1/operator/bootstrap",
      {
        NODE_ENV: "production",
        ODP_API_SERVICE_AUDIENCE: "https://api.internal.example",
      },
      { resolveServiceIdentityToken: async () => "a.b.c" },
    );

    expect(response.status).toBe(503);
    await expect(response.json()).resolves.toMatchObject({
      error: { code: "WEB_API_NOT_CONFIGURED" },
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("fails closed when the Cloud Run service audience is missing", async () => {
    vi.stubEnv("ODP_WEB_SESSION_SECRET", SECRET);
    const cookie = await productionSessionCookie();
    const resolveToken = vi.fn();
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const request = new NextRequest(
      "https://web.example/api/v1/operator/bootstrap",
    );
    request.cookies.set(webSessionCookieName, cookie);

    const response = await proxyApiRequest(
      request,
      "/api/v1/operator/bootstrap",
      {
        NODE_ENV: "production",
        ODP_API_BASE_URL: "https://api.internal.example",
      },
      { resolveServiceIdentityToken: resolveToken },
    );

    expect(response.status).toBe(503);
    await expect(response.json()).resolves.toMatchObject({
      error: { code: "WEB_SERVICE_IDENTITY_NOT_CONFIGURED" },
    });
    expect(resolveToken).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("fails closed when metadata cannot issue a service identity", async () => {
    vi.stubEnv("ODP_WEB_SESSION_SECRET", SECRET);
    const cookie = await productionSessionCookie();
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const request = new NextRequest(
      "https://web.example/api/v1/operator/bootstrap",
    );
    request.cookies.set(webSessionCookieName, cookie);

    const response = await proxyApiRequest(
      request,
      "/api/v1/operator/bootstrap",
      {
        NODE_ENV: "production",
        ODP_API_BASE_URL: "https://api.internal.example",
        ODP_API_SERVICE_AUDIENCE: "https://api.internal.example",
      },
      {
        resolveServiceIdentityToken: async () => {
          throw new Error("metadata unavailable");
        },
      },
    );

    expect(response.status).toBe(503);
    await expect(response.json()).resolves.toMatchObject({
      error: {
        code: "WEB_SERVICE_IDENTITY_UNAVAILABLE",
        retryable: true,
      },
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("passes an upstream 404 through without substituting data", async () => {
    vi.stubEnv("ODP_WEB_SESSION_SECRET", SECRET);
    const cookie = await productionSessionCookie();
    const fetchMock = vi.fn(
      async () =>
        new Response(JSON.stringify({ error: { code: "NOT_FOUND" } }), {
          status: 404,
          headers: { "content-type": "application/json" },
        }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const request = new NextRequest(
      "https://web.example/api/v1/operator/missing",
    );
    request.cookies.set(webSessionCookieName, cookie);

    const response = await proxyApiRequest(
      request,
      "/api/v1/operator/missing",
      {
        NODE_ENV: "production",
        ODP_API_BASE_URL: "https://api.internal.example",
        ODP_API_SERVICE_AUDIENCE: "https://api.internal.example",
      },
      { resolveServiceIdentityToken: async () => "a.b.c" },
    );

    expect(response.status).toBe(404);
    await expect(response.json()).resolves.toEqual({
      error: { code: "NOT_FOUND" },
    });
  });

  it("bounds an unresponsive upstream and returns a retryable timeout", async () => {
    vi.stubEnv("ODP_WEB_SESSION_SECRET", SECRET);
    const cookie = await productionSessionCookie();
    const fetchMock = vi.fn(
      async (_url: URL, init?: RequestInit): Promise<Response> =>
        new Promise((_resolve, reject) => {
          const signal = init?.signal;
          expect(signal).toBeInstanceOf(AbortSignal);
          signal?.addEventListener("abort", () => reject(signal.reason), {
            once: true,
          });
        }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const request = new NextRequest(
      "https://web.example/api/v1/operator/bootstrap",
    );
    request.cookies.set(webSessionCookieName, cookie);

    const response = await proxyApiRequest(
      request,
      "/api/v1/operator/bootstrap",
      {
        NODE_ENV: "production",
        ODP_API_BASE_URL: "https://api.internal.example",
        ODP_API_SERVICE_AUDIENCE: "https://api.internal.example",
      },
      {
        resolveServiceIdentityToken: async () => "a.b.c",
        upstreamTimeoutMs: 5,
      },
    );

    expect(response.status).toBe(504);
    await expect(response.json()).resolves.toMatchObject({
      error: {
        code: "WEB_API_UPSTREAM_TIMEOUT",
        retryable: true,
      },
    });
    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it.each([undefined, "", " \t "])("keeps the Google metadata endpoint when override is %j", async (host) => {
    const fetchMock = vi.fn(async (url: URL, init?: RequestInit) => {
      expect(url.hostname).toBe("metadata.google.internal");
      expect(url.searchParams.get("audience")).toBe(
        "https://api.internal.example",
      );
      expect(url.searchParams.get("format")).toBe("full");
      expect(new Headers(init?.headers).get("metadata-flavor")).toBe("Google");
      return new Response("header.payload.signature", { status: 200 });
    });

    await expect(
      resolveGoogleMetadataIdentityToken(
        "https://api.internal.example",
        fetchMock as typeof fetch,
        { GCE_METADATA_HOST: host },
      ),
    ).resolves.toBe("header.payload.signature");
  });

  it.each(["127.0.0.1", "127.0.0.1:8777", "[::1]", "[::1]:8778"])(
    "uses the configured loopback metadata transport %s", async (host) => {
      const fetchMock = vi.fn(async (url: URL, init?: RequestInit) => {
        expect(url.host).toBe(host);
        expect(url.protocol).toBe("http:");
        expect(url.pathname).toBe("/computeMetadata/v1/instance/service-accounts/default/identity");
        expect(url.searchParams.get("audience")).toBe("https://api.internal.example");
        expect(url.searchParams.get("format")).toBe("full");
        expect(new Headers(init?.headers).get("metadata-flavor")).toBe("Google");
        return new Response("header.payload.signature", { status: 200 });
      });
      await expect(resolveGoogleMetadataIdentityToken("https://api.internal.example", fetchMock as typeof fetch,
        { GCE_METADATA_HOST: host })).resolves.toBe("header.payload.signature");
      expect(fetchMock).toHaveBeenCalledOnce();
    },
  );

  it.each(["evil.example.com", "169.254.169.254", "metadata.google.internal.evil.com", "localhost:1234",
    "127.1:1234", "2130706433:1234", "0x7f000001:1234", "127.0.0.1:0", "127.0.0.1:65536",
    "user@127.0.0.1:1234", "127.0.0.1:1234/path", "127.0.0.1:1234?aud=x",
    "http://127.0.0.1:1234", "[::1]:1234#x"])("rejects unsafe metadata host %s before fetch", async (host) => {
    const fetchMock = vi.fn();
    await expect(resolveGoogleMetadataIdentityToken("https://api.internal.example", fetchMock,
      { GCE_METADATA_HOST: host })).rejects.toThrow();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("keeps production fail-closed when the configured metadata transport refuses issuance", async () => {
    vi.stubEnv("ODP_WEB_SESSION_SECRET", SECRET);
    vi.stubEnv("GCE_METADATA_HOST", "127.0.0.1:8777");
    const cookie = await productionSessionCookie();
    const fetchMock = vi.fn(async (url: URL) => {
      expect(url.host).toBe("127.0.0.1:8777");
      return new Response("denied", { status: 403 });
    });
    vi.stubGlobal("fetch", fetchMock);
    const request = new NextRequest("https://web.example/api/v1/operator/bootstrap");
    request.cookies.set(webSessionCookieName, cookie);
    const response = await proxyApiRequest(request, "/api/v1/operator/bootstrap", {
      NODE_ENV: "production", ODP_API_BASE_URL: "https://api.internal.example",
      ODP_API_SERVICE_AUDIENCE: "https://api.internal.example",
    });
    expect(response.status).toBe(503);
    await expect(response.json()).resolves.toMatchObject({ error: { code: "WEB_SERVICE_IDENTITY_UNAVAILABLE" } });
    expect(fetchMock).toHaveBeenCalledOnce();
  });
});

async function productionSessionCookie(): Promise<string> {
  const now = Math.floor(Date.now() / 1000);
  await testSessionStore.createSession({
    sessionId: "session-123",
    accountId: "account-123",
    provider: "oidc",
    accessToken: "real-access-token",
    subject: "user-123",
    idleTimeoutMs: 30 * 60 * 1000,
    absoluteLifetimeMs: 8 * 60 * 60 * 1000,
  });
  return sealWebSessionReference(
    {
      kind: "web-session",
      sid: "session-123",
      provider: "oidc",
      issuedAt: now,
      expiresAt: now + 600,
    },
    SECRET,
  );
}

describe("actual actor caller constraint forwarding", () => {
  it("forwards a tenant precondition without granting browser tenant or bearer authority", () => {
    const result = buildUpstreamHeaders({ requestHeaders: new Headers({
      "If-Tenant-Match": "00000000-0000-0000-0000-000000000010",
      "X-Tenant-Id": "forged-other-tenant", "Authorization": "Bearer forged", "X-Roles": "admin",
    }), accessToken: "server-owned-token", allowLegacyIdentity: false });
    expect(result.get("if-tenant-match")).toBe("00000000-0000-0000-0000-000000000010");
    expect(result.get("x-tenant-id")).toBeNull(); expect(result.get("x-roles")).toBeNull();
    expect(result.get("authorization")).toBe("Bearer server-owned-token");
  });
  it("forwards If-Actor-Match while stripping browser bearer and identity grants", () => {
    const result = buildUpstreamHeaders({
      requestHeaders: new Headers({
        "If-Actor-Match": "account-current", authorization: "Bearer browser-forged-token",
        "x-subject-id": "browser-forged-subject", "x-tenant-id": "browser-forged-tenant", "x-roles": "admin",
      }),
      accessToken: "server-owned-token", allowLegacyIdentity: false,
    });
    expect(result.get("if-actor-match")).toBe("account-current");
    expect(result.get("authorization")).toBe("Bearer server-owned-token");
    expect(result.get("x-subject-id")).toBeNull();
    expect(result.get("x-tenant-id")).toBeNull();
    expect(result.get("x-roles")).toBeNull();
  });

  it("carries actual request constraint through production proxy without granting browser identity", async () => {
    vi.stubEnv("ODP_WEB_SESSION_SECRET", SECRET);
    const cookie = await productionSessionCookie();
    const fetchMock = vi.fn(async (_url: URL, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      expect(headers.get("if-actor-match")).toBe("account-123");
      expect(headers.get("authorization")).toBe("Bearer real-access-token");
      expect(headers.get("x-serverless-authorization")).toBe("Bearer server-service-token");
      expect(headers.get("x-subject-id")).toBeNull();
      expect(headers.get("x-tenant-id")).toBeNull();
      expect(headers.get("x-roles")).toBeNull();
      return new Response("{}", { status: 200 });
    });
    vi.stubGlobal("fetch", fetchMock);
    const request = new NextRequest("https://web.example/api/v1/operator/bootstrap", {
      headers: {
        "If-Actor-Match": "account-123", authorization: "Bearer browser-forged-token",
        "x-subject-id": "browser-forged-subject", "x-tenant-id": "browser-forged-tenant", "x-roles": "admin",
      },
    });
    request.cookies.set(webSessionCookieName, cookie);
    const response = await proxyApiRequest(request, "/api/v1/operator/bootstrap", {
      NODE_ENV: "production", ODP_API_BASE_URL: "https://api.internal.example", ODP_API_SERVICE_AUDIENCE: "https://api.internal.example",
    }, { resolveServiceIdentityToken: async () => "server-service-token" });
    expect(response.status).toBe(200);
    expect(fetchMock).toHaveBeenCalledOnce();
  });
});


describe("retained AVM integrity through the actual production response proxy", () => {
  it("forwards exact export identity and digest with original download metadata while denying secret response headers", async () => {
    vi.stubEnv("ODP_WEB_SESSION_SECRET", SECRET);
    const cookie = await productionSessionCookie();
    const exportId = "avm-export-11111111-1111-4111-8111-111111111111";
    const bytes = new TextEncoder().encode(JSON.stringify({ exportId, sourceDocumentBytesIncluded: false }));
    const { createHash } = await import("node:crypto");
    const digest = createHash("sha256").update(bytes).digest("hex");
    const disposition = `attachment; filename="${exportId}.json"`;
    const fetchMock = vi.fn(async (_url: URL, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      expect(headers.get("if-actor-match")).toBe("user-123");
      expect(headers.get("authorization")).toBe("Bearer real-access-token");
      expect(headers.get("x-serverless-authorization")).toBe("Bearer trusted-service-token");
      return new Response(bytes, { status: 200, headers: {
        "content-type": "application/json", "content-disposition": disposition,
        etag: `"${digest}"`, "x-avm-export-id": exportId, "x-content-sha256": digest,
        "cache-control": "public, max-age=3600", authorization: "Bearer upstream-secret",
        "x-serverless-authorization": "Bearer upstream-service-secret", "set-cookie": "upstream-private-cookie=secret",
        "x-internal-debug": "private-provider-detail",
      } });
    });
    vi.stubGlobal("fetch", fetchMock);
    const path = `/api/v1/operator/avm/cases/actual-case/dataroom/exports/${exportId}`;
    const request = new NextRequest(`https://web.example${path}`, { headers: { "If-Actor-Match": "user-123" } });
    request.cookies.set(webSessionCookieName, cookie);
    const response = await proxyApiRequest(request, path, {
      NODE_ENV: "production", ODP_API_BASE_URL: "https://api.internal.example", ODP_API_SERVICE_AUDIENCE: "https://api.internal.example",
    }, { resolveServiceIdentityToken: async () => "trusted-service-token" });
    expect(response.status).toBe(200);
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(response.headers.get("x-avm-export-id")).toBe(exportId);
    expect(response.headers.get("x-content-sha256")).toBe(digest);
    expect(response.headers.get("content-disposition")).toBe(disposition);
    expect(response.headers.get("content-type")).toBe("application/json");
    expect(response.headers.get("etag")).toBe(`"${digest}"`);
    expect(response.headers.get("cache-control")).toBe("no-store");
    for (const name of ["authorization", "x-serverless-authorization", "set-cookie", "x-internal-debug"]) {
      expect(response.headers.get(name)).toBeNull();
    }
    const actualBytes = new Uint8Array(await response.arrayBuffer());
    expect(actualBytes).toEqual(bytes);
    expect(createHash("sha256").update(actualBytes).digest("hex")).toBe(response.headers.get("x-content-sha256"));
  });
});

it.each([
  ["pdf", true], ["pdf", false], ["csv", true], ["csv", false],
] as const)("validates the Governance %s download through the BFF (matching digest: %s)", async (format, matches) => {
  vi.stubEnv("ODP_WEB_SESSION_SECRET", SECRET);
  const path = "/api/v1/audit/evidence/exports/test-retained-export/download";
  const request = new NextRequest(`https://web.example${path}?format=${format}`);
  request.cookies.set(webSessionCookieName, await productionSessionCookie());
  const bytes = new TextEncoder().encode(format === "pdf" ? "%PDF-test" : "PK\u0003\u0004test");
  const { createHash } = await import("node:crypto");
  const digest = createHash("sha256").update(bytes).digest("hex");
  const media = format === "pdf" ? "application/pdf" : "application/zip";
  const upstream = vi.fn(async (url: URL, init?: RequestInit) => {
    expect(url.pathname + url.search).toBe(`${path}?format=${format}`);
    expect(new Headers(init?.headers).get("authorization")).toBe("Bearer real-access-token");
    return new Response(bytes, { headers: {
      "content-type": media, "x-artifact-sha256": matches ? digest : "0".repeat(64),
      "x-internal-debug": "private-upstream-information",
    } });
  });
  vi.stubGlobal("fetch", upstream);
  const response = await proxyApiRequest(request, path, {
    NODE_ENV: "production", ODP_API_BASE_URL: "https://api.internal.example",
    ODP_API_SERVICE_AUDIENCE: "https://api.internal.example",
  }, { resolveServiceIdentityToken: async () => "trusted-service-token" });
  expect(upstream).toHaveBeenCalledOnce();
  expect(response.headers.get("x-internal-debug")).toBeNull();
  expect(response.headers.get("x-artifact-sha256")).toBe(matches ? digest : "0".repeat(64));

  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response));
  const download = downloadCanonicalEvidence("test-retained-export", format);
  if (matches) {
    const { blob, filename } = await download;
    expect(filename).toBe(`audit-evidence.${format === "pdf" ? "pdf" : "zip"}`);
    expect(new Uint8Array(await blob.arrayBuffer())).toEqual(bytes);
  } else {
    await expect(download).rejects.toThrow("正式證據來源尚未完整驗證");
  }
});


it("preserves actual Survey attachment no-sniff and bytes through the authenticated production BFF without forwarding private upstream headers", async () => {
  vi.stubEnv("ODP_WEB_SESSION_SECRET", SECRET);
  const cookie = await productionSessionCookie();
  const bytes = new Uint8Array([255, 216, 255, 0, 1, 2, 255, 217]);
  const { createHash } = await import("node:crypto");
  const digest = createHash("sha256").update(bytes).digest("hex");
  vi.stubGlobal("fetch", vi.fn(async (_url: URL, init?: RequestInit) => {
    expect(new Headers(init?.headers).get("authorization")).toBe("Bearer real-access-token");
    return new Response(bytes, { status: 200, headers: { "content-type": "application/octet-stream",
      "content-disposition": 'attachment; filename="survey-media-owned.bin"', "x-content-type-options": "nosniff",
      "x-content-sha256": digest, "cache-control": "public, max-age=3600", "set-cookie": "private=upstream",
      authorization: "Bearer private-upstream-token", "x-internal-debug": "private-detail" } });
  }));
  const path = "/api/v1/market-survey/assignments/asgn-owned/attachments/media-owned/content";
  const request = new NextRequest(`https://web.example${path}`); request.cookies.set(webSessionCookieName, cookie);
  const result = await proxyApiRequest(request, path, { NODE_ENV: "production", ODP_API_BASE_URL: "https://api.internal.example",
    ODP_API_SERVICE_AUDIENCE: "https://api.internal.example" }, { resolveServiceIdentityToken: async () => "trusted-service-token" });
  expect(result.status).toBe(200);
  expect(result.headers.get("x-content-type-options")).toBe("nosniff");
  expect(result.headers.get("content-type")).toBe("application/octet-stream");
  expect(result.headers.get("content-disposition")).toBe('attachment; filename="survey-media-owned.bin"');
  expect(result.headers.get("cache-control")).toBe("no-store");
  expect(result.headers.get("x-content-sha256")).toBe(digest);
  for (const name of ["set-cookie", "authorization", "x-internal-debug"]) expect(result.headers.get(name)).toBeNull();
  const actual = new Uint8Array(await result.arrayBuffer());
  expect(actual).toEqual(bytes); expect(createHash("sha256").update(actual).digest("hex")).toBe(digest);
});
