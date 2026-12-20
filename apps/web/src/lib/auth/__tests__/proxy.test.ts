import { NextRequest } from "next/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { downloadCanonicalEvidence } from "../../../../features/operator/governance/canonicalEvidenceApi";
import { GET as getVersionedApiRoute } from "../../../app/api/v1/[...path]/route";
import { resolveGoogleMetadataIdentityToken } from "../cloudRunIdentity";
import { localJwtExpiresAt, mintLocalJwt } from "../localAuth";
import { buildUpstreamHeaders, proxyApiRequest } from "../proxy";
import {
  readWebSession,
  sealLegacyWebSession,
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

describe("formal GET /api/v1/platform/release-identity route through authenticated proxy", () => {
  const API_BASE_URL = "https://api.internal.example";
  const API_AUDIENCE = "https://api.internal.example";
  const SERVICE_TOKEN = "header.payload.signature";
  const RELEASE_IDENTITY_PATH = "/api/v1/platform/release-identity";
  const API_SHA = "1111111111111111111111111111111111111111";
  const WEB_SHA = "2222222222222222222222222222222222222222";
  const API_DIGEST = `sha256:${"a".repeat(64)}`;
  const WEB_DIGEST = `sha256:${"b".repeat(64)}`;
  const IDENTITY_FIELDS = [
    "release_sha",
    "manifest_digest",
    "release_profile",
    "web_release_sha",
    "web_manifest_digest",
    "web_release_profile",
  ] as const;

  function stubReleaseIdentityEnv(overrides: {
    ODAY_RELEASE_SHA?: string;
    ODP_RELEASE_COMMIT_SHA?: string;
    ODP_RELEASE_PROFILE?: string;
    ODP_RELEASE_MANIFEST_DIGEST?: string;
  } = {}): void {
    vi.stubEnv("NODE_ENV", "production");
    vi.stubEnv("ODP_WEB_SESSION_SECRET", SECRET);
    vi.stubEnv("ODP_API_BASE_URL", API_BASE_URL);
    vi.stubEnv("ODP_API_SERVICE_AUDIENCE", API_AUDIENCE);
    vi.stubEnv("GCE_METADATA_HOST", undefined);
    vi.stubEnv("ODP_E2E_MODE", undefined);
    vi.stubEnv("NEXT_PUBLIC_ODP_E2E_MODE", undefined);
    vi.stubEnv("ODAY_RELEASE_SHA", overrides.ODAY_RELEASE_SHA);
    vi.stubEnv("ODP_RELEASE_COMMIT_SHA", overrides.ODP_RELEASE_COMMIT_SHA);
    vi.stubEnv("ODP_RELEASE_PROFILE", overrides.ODP_RELEASE_PROFILE);
    vi.stubEnv("ODP_RELEASE_MANIFEST_DIGEST", overrides.ODP_RELEASE_MANIFEST_DIGEST);
  }

  function releaseIdentityContext(): { params: Promise<{ path: string[] }> } {
    return {
      params: Promise.resolve({ path: ["platform", "release-identity"] }),
    };
  }

  function releaseIdentityRequest(
    cookie?: string,
    headers?: HeadersInit,
  ): NextRequest {
    const request = new NextRequest(
      `https://web.example${RELEASE_IDENTITY_PATH}`,
      { method: "GET", headers },
    );
    if (cookie) {
      request.cookies.set(webSessionCookieName, cookie);
    }
    return request;
  }

  function apiReleaseIdentityPayload(
    overrides: Record<string, unknown> = {},
  ): Record<string, unknown> {
    return {
      status: "ok",
      service: "oday-api",
      api_version: "0.1.0",
      release_sha: API_SHA,
      time: "2026-12-20T20:00:00+00:00",
      correlation_id: "corr-release-id-1",
      release_profile: "dev-admin",
      release_profile_valid: true,
      manifest_digest: API_DIGEST,
      ...overrides,
    };
  }

  function stubExternalTransport(
    upstreamHandler: (url: URL, init?: RequestInit) => Promise<Response>,
  ) {
    const fetchMock = vi.fn(
      async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
        const url = input instanceof URL ? input : new URL(String(input));
        if (fetchMock.mock.calls.length === 1) {
          expect(url.hostname).toBe("metadata.google.internal");
          expect(url.pathname).toBe(
            "/computeMetadata/v1/instance/service-accounts/default/identity",
          );
          expect(url.searchParams.get("audience")).toBe(API_AUDIENCE);
          expect(url.searchParams.get("format")).toBe("full");
          expect(new Headers(init?.headers).get("metadata-flavor")).toBe(
            "Google",
          );
          return new Response(SERVICE_TOKEN, { status: 200 });
        }
        expect(String(url)).toBe(`${API_BASE_URL}${RELEASE_IDENTITY_PATH}`);
        expect(init?.method).toBe("GET");
        expect(init?.cache).toBe("no-store");
        const headers = new Headers(init?.headers);
        expect(headers.get("authorization")).toBe("Bearer real-access-token");
        expect(headers.get("x-serverless-authorization")).toBe(
          `Bearer ${SERVICE_TOKEN}`,
        );
        expect(headers.get("x-subject-id")).toBeNull();
        expect(headers.get("x-tenant-id")).toBeNull();
        expect(headers.get("x-roles")).toBeNull();
        return upstreamHandler(url, init);
      },
    );
    vi.stubGlobal("fetch", fetchMock);
    return fetchMock;
  }

  it("preserves no-store, API original identity, and Web own identity on authenticated success", async () => {
    stubReleaseIdentityEnv({
      ODAY_RELEASE_SHA: API_SHA,
      ODP_RELEASE_PROFILE: "dev-admin",
      ODP_RELEASE_MANIFEST_DIGEST: API_DIGEST,
    });
    const cookie = await productionSessionCookie();
    const expectedPayload = apiReleaseIdentityPayload();
    const fetchMock = stubExternalTransport(
      async () =>
        new Response(JSON.stringify(expectedPayload), {
          status: 200,
          headers: {
            "content-type": "application/json",
            "cache-control": "public, max-age=3600",
            "x-correlation-id": "corr-release-id-1",
            "content-length": "999",
            "content-encoding": "gzip",
            "x-internal-debug": "private-detail",
            "set-cookie": "upstream=secret",
          },
        }),
    );

    const response = await getVersionedApiRoute(
      releaseIdentityRequest(cookie, {
        authorization: "Bearer forged-browser-token",
        "x-subject-id": "forged-subject",
        "x-tenant-id": "forged-tenant",
        "x-roles": "admin",
        "x-serverless-authorization": "Bearer forged-service-token",
      }),
      releaseIdentityContext(),
    );

    expect(response.status).toBe(200);
    expect(response.headers.get("cache-control")).toBe("no-store");
    expect(response.headers.get("x-correlation-id")).toBe("corr-release-id-1");
    expect(response.headers.get("content-length")).toBeNull();
    expect(response.headers.get("content-encoding")).toBeNull();
    expect(response.headers.get("x-internal-debug")).toBeNull();
    expect(response.headers.get("set-cookie")).toBeNull();
    await expect(response.json()).resolves.toEqual({
      ...expectedPayload,
      web_release_sha: API_SHA,
      web_release_profile: "dev-admin",
      web_manifest_digest: API_DIGEST,
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("keeps mismatched API and Web identity distinct and overrides forged upstream web_* fields", async () => {
    stubReleaseIdentityEnv({
      ODAY_RELEASE_SHA: WEB_SHA,
      ODP_RELEASE_PROFILE: "full",
      ODP_RELEASE_MANIFEST_DIGEST: WEB_DIGEST,
    });
    const cookie = await productionSessionCookie();
    const fetchMock = stubExternalTransport(
      async () =>
        new Response(
          JSON.stringify(
            apiReleaseIdentityPayload({
              release_sha: API_SHA,
              release_profile: "dev-admin",
              manifest_digest: API_DIGEST,
              web_release_sha: API_SHA,
              web_release_profile: "dev-admin",
              web_manifest_digest: API_DIGEST,
            }),
          ),
          {
            status: 200,
            headers: { "content-type": "application/json" },
          },
        ),
    );

    const response = await getVersionedApiRoute(
      releaseIdentityRequest(cookie),
      releaseIdentityContext(),
    );

    expect(response.status).toBe(200);
    expect(response.headers.get("cache-control")).toBe("no-store");
    const body = (await response.json()) as Record<string, unknown>;
    expect(body).toMatchObject({
      release_sha: API_SHA,
      release_profile: "dev-admin",
      release_profile_valid: true,
      manifest_digest: API_DIGEST,
      web_release_sha: WEB_SHA,
      web_release_profile: "full",
      web_manifest_digest: WEB_DIGEST,
    });
    expect(body.release_sha).not.toBe(body.web_release_sha);
    expect(body.manifest_digest).not.toBe(body.web_manifest_digest);
    expect(body.release_profile).not.toBe(body.web_release_profile);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("never backfills missing Web release identity env vars from API identity", async () => {
    stubReleaseIdentityEnv({
      ODAY_RELEASE_SHA: undefined,
      ODP_RELEASE_COMMIT_SHA: undefined,
      ODP_RELEASE_PROFILE: undefined,
      ODP_RELEASE_MANIFEST_DIGEST: undefined,
    });
    const cookie = await productionSessionCookie();
    const fetchMock = stubExternalTransport(
      async () =>
        new Response(
          JSON.stringify(
            apiReleaseIdentityPayload({
              release_sha: API_SHA,
              release_profile: "dev-admin",
              manifest_digest: API_DIGEST,
              web_release_sha: API_SHA,
              web_release_profile: "dev-admin",
              web_manifest_digest: API_DIGEST,
            }),
          ),
          {
            status: 200,
            headers: { "content-type": "application/json" },
          },
        ),
    );

    const response = await getVersionedApiRoute(
      releaseIdentityRequest(cookie),
      releaseIdentityContext(),
    );

    expect(response.status).toBe(200);
    expect(response.headers.get("cache-control")).toBe("no-store");
    await expect(response.json()).resolves.toMatchObject({
      release_sha: API_SHA,
      release_profile: "dev-admin",
      release_profile_valid: true,
      manifest_digest: API_DIGEST,
      web_release_sha: "",
      web_release_profile: "full",
      web_manifest_digest: "",
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("never backfills missing API release identity fields from Web env", async () => {
    stubReleaseIdentityEnv({
      ODAY_RELEASE_SHA: WEB_SHA,
      ODP_RELEASE_PROFILE: "dev-admin",
      ODP_RELEASE_MANIFEST_DIGEST: WEB_DIGEST,
    });
    const cookie = await productionSessionCookie();
    const payload = apiReleaseIdentityPayload({
      release_sha: "",
      release_profile: "",
      release_profile_valid: false,
    });
    delete payload.manifest_digest;
    const fetchMock = stubExternalTransport(
      async () =>
        new Response(JSON.stringify(payload), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
    );

    const response = await getVersionedApiRoute(
      releaseIdentityRequest(cookie),
      releaseIdentityContext(),
    );

    expect(response.status).toBe(200);
    expect(response.headers.get("cache-control")).toBe("no-store");
    const body = (await response.json()) as Record<string, unknown>;
    expect(body.release_sha).toBe("");
    expect(body.release_profile).toBe("");
    expect(body.release_profile_valid).toBe(false);
    expect("manifest_digest" in body).toBe(false);
    expect(body.web_release_sha).toBe(WEB_SHA);
    expect(body.web_release_profile).toBe("dev-admin");
    expect(body.web_manifest_digest).toBe(WEB_DIGEST);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("never backfills empty-string API manifest_digest from Web env (actual API contract)", async () => {
    stubReleaseIdentityEnv({
      ODAY_RELEASE_SHA: WEB_SHA,
      ODP_RELEASE_PROFILE: "dev-admin",
      ODP_RELEASE_MANIFEST_DIGEST: WEB_DIGEST,
    });
    const cookie = await productionSessionCookie();
    const payload = apiReleaseIdentityPayload({
      release_sha: API_SHA,
      release_profile: "dev-admin",
      release_profile_valid: true,
      manifest_digest: "",
    });
    const fetchMock = stubExternalTransport(
      async () =>
        new Response(JSON.stringify(payload), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
    );

    const response = await getVersionedApiRoute(
      releaseIdentityRequest(cookie),
      releaseIdentityContext(),
    );

    expect(response.status).toBe(200);
    expect(response.headers.get("cache-control")).toBe("no-store");
    const body = (await response.json()) as Record<string, unknown>;
    expect(body.release_sha).toBe(API_SHA);
    expect(body.release_profile).toBe("dev-admin");
    expect(body.release_profile_valid).toBe(true);
    expect(body.manifest_digest).toBe("");
    expect(body.web_release_sha).toBe(WEB_SHA);
    expect(body.web_release_profile).toBe("dev-admin");
    expect(body.web_manifest_digest).toBe(WEB_DIGEST);
    expect(body.manifest_digest).not.toBe(body.web_manifest_digest);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("preserves HTTP 504 WEB_API_UPSTREAM_TIMEOUT and emits no identity on upstream timeout", async () => {
    stubReleaseIdentityEnv({
      ODAY_RELEASE_SHA: WEB_SHA,
      ODP_RELEASE_PROFILE: "dev-admin",
      ODP_RELEASE_MANIFEST_DIGEST: WEB_DIGEST,
    });
    const cookie = await productionSessionCookie();
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
    const timeoutSpy = vi
      .spyOn(AbortSignal, "timeout")
      .mockImplementation((ms: number) => {
        const controller = new AbortController();
        setTimeout(() => {
          controller.abort(
            new DOMException(
              "The operation was aborted due to timeout",
              "TimeoutError",
            ),
          );
        }, ms);
        return controller.signal;
      });
    try {
      let upstreamSignal: AbortSignal | undefined;
      let markUpstreamStarted!: () => void;
      const upstreamStarted = new Promise<void>((resolve) => {
        markUpstreamStarted = resolve;
      });
      const fetchMock = stubExternalTransport(async (_url, init) => {
        upstreamSignal = init?.signal ?? undefined;
        markUpstreamStarted();
        expect(upstreamSignal).toBeInstanceOf(AbortSignal);
        return new Promise<Response>((_resolve, reject) => {
          upstreamSignal?.addEventListener(
            "abort",
            () => reject(upstreamSignal?.reason),
            { once: true },
          );
        });
      });

      const responsePromise = getVersionedApiRoute(
        releaseIdentityRequest(cookie),
        releaseIdentityContext(),
      );
      let settledEarly: Response | undefined;
      const onSettled = responsePromise.then((res) => {
        settledEarly = res;
      });
      await Promise.race([upstreamStarted, onSettled]);
      if (settledEarly && !upstreamSignal) {
        throw new Error(
          `Expected upstream fetch to start, got early HTTP ${settledEarly.status}: ${await settledEarly.clone().text()}`,
        );
      }
      expect(timeoutSpy).toHaveBeenCalledWith(10_000);
      expect(upstreamSignal).toBeInstanceOf(AbortSignal);
      await vi.advanceTimersByTimeAsync(9_999);
      expect(upstreamSignal?.aborted).toBe(false);

      await vi.advanceTimersByTimeAsync(1);
      const response = await responsePromise;
      expect(upstreamSignal?.aborted).toBe(true);
      expect(response.status).toBe(504);
      expect(response.headers.get("cache-control")).toBe("no-store");
      const body = (await response.json()) as Record<string, unknown>;
      expect(Object.keys(body)).toEqual(["error"]);
      expect(body).toMatchObject({
        error: {
          code: "WEB_API_UPSTREAM_TIMEOUT",
          retryable: true,
        },
      });
      for (const field of IDENTITY_FIELDS) {
        expect(field in body).toBe(false);
      }
      expect(fetchMock).toHaveBeenCalledTimes(2);
    } finally {
      vi.clearAllTimers();
      vi.useRealTimers();
      vi.restoreAllMocks();
    }
  });

  it("preserves HTTP 504 WEB_API_UPSTREAM_TIMEOUT and error-only no-store body when response body times out after 200 headers", async () => {
    stubReleaseIdentityEnv({
      ODAY_RELEASE_SHA: WEB_SHA,
      ODP_RELEASE_PROFILE: "dev-admin",
      ODP_RELEASE_MANIFEST_DIGEST: WEB_DIGEST,
    });
    const cookie = await productionSessionCookie();
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
    const timeoutSpy = vi
      .spyOn(AbortSignal, "timeout")
      .mockImplementation((ms: number) => {
        const controller = new AbortController();
        setTimeout(() => {
          controller.abort(
            new DOMException(
              "The operation was aborted due to timeout",
              "TimeoutError",
            ),
          );
        }, ms);
        return controller.signal;
      });
    try {
      let upstreamSignal: AbortSignal | undefined;
      let markUpstreamHeadersSent!: () => void;
      const upstreamHeadersSent = new Promise<void>((resolve) => {
        markUpstreamHeadersSent = resolve;
      });
      const fetchMock = stubExternalTransport(async (_url, init) => {
        upstreamSignal = init?.signal ?? undefined;
        expect(upstreamSignal).toBeInstanceOf(AbortSignal);
        const signal = upstreamSignal!;
        let onAbort: (() => void) | undefined;
        const bodyStream = new ReadableStream<Uint8Array>({
          start(controller) {
            onAbort = () => controller.error(signal.reason);
            signal.addEventListener("abort", onAbort, { once: true });
          },
          cancel() {
            if (onAbort) {
              signal.removeEventListener("abort", onAbort);
            }
          },
        });
        markUpstreamHeadersSent();
        return new Response(bodyStream, {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      });

      const responsePromise = getVersionedApiRoute(
        releaseIdentityRequest(cookie),
        releaseIdentityContext(),
      );
      let settledEarly: Response | undefined;
      const onSettled = responsePromise.then((res) => {
        settledEarly = res;
      });
      await Promise.race([upstreamHeadersSent, onSettled]);
      if (settledEarly && !upstreamSignal) {
        throw new Error(
          `Expected upstream fetch to send headers, got early HTTP ${settledEarly.status}: ${await settledEarly.clone().text()}`,
        );
      }
      expect(timeoutSpy.mock.calls).toEqual([[3_000], [10_000]]);
      expect(upstreamSignal).toBeInstanceOf(AbortSignal);
      await vi.advanceTimersByTimeAsync(9_999);
      expect(upstreamSignal?.aborted).toBe(false);

      await vi.advanceTimersByTimeAsync(1);
      expect(upstreamSignal?.aborted).toBe(true);
      const response = await responsePromise;
      expect(response.status).toBe(504);
      expect(response.headers.get("cache-control")).toBe("no-store");
      const body = (await response.json()) as Record<string, unknown>;
      expect(Object.keys(body)).toEqual(["error"]);
      expect(body).toEqual({
        error: {
          code: "WEB_API_UPSTREAM_TIMEOUT",
          summary: "The upstream API timed out.",
          retryable: true,
        },
      });
      for (const field of IDENTITY_FIELDS) {
        expect(field in body).toBe(false);
      }
      expect(fetchMock).toHaveBeenCalledTimes(2);
    } finally {
      vi.clearAllTimers();
      vi.useRealTimers();
      vi.restoreAllMocks();
    }
  });

  it("returns HTTP 502 WEB_API_UPSTREAM_UNAVAILABLE when response body errors before timeout after 200 headers", async () => {
    stubReleaseIdentityEnv({
      ODAY_RELEASE_SHA: WEB_SHA,
      ODP_RELEASE_PROFILE: "dev-admin",
      ODP_RELEASE_MANIFEST_DIGEST: WEB_DIGEST,
    });
    const cookie = await productionSessionCookie();
    const timeoutSpy = vi.spyOn(AbortSignal, "timeout");
    try {
      const fetchMock = stubExternalTransport(async (_url, init) => {
        const signal = init?.signal ?? undefined;
        expect(signal).toBeInstanceOf(AbortSignal);
        const bodyStream = new ReadableStream<Uint8Array>({
          start(controller) {
            controller.error(new TypeError("upstream connection reset"));
          },
        });
        return new Response(bodyStream, {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      });

      const response = await getVersionedApiRoute(
        releaseIdentityRequest(cookie),
        releaseIdentityContext(),
      );

      expect(timeoutSpy.mock.calls).toEqual([[3_000], [10_000]]);
      expect(response.status).toBe(502);
      expect(response.headers.get("cache-control")).toBe("no-store");
      const body = (await response.json()) as Record<string, unknown>;
      expect(Object.keys(body)).toEqual(["error"]);
      expect(body).toEqual({
        error: {
          code: "WEB_API_UPSTREAM_UNAVAILABLE",
          summary: "The upstream API is unavailable.",
          retryable: false,
        },
      });
      for (const field of IDENTITY_FIELDS) {
        expect(field in body).toBe(false);
      }
      expect(fetchMock).toHaveBeenCalledTimes(2);
    } finally {
      vi.restoreAllMocks();
    }
  });

  it.each(["{truncated", "null", "[]"])(
    "returns HTTP 502 WEB_API_UPSTREAM_UNAVAILABLE for invalid or non-object JSON payload %j",
    async (rawBody) => {
      stubReleaseIdentityEnv({
        ODAY_RELEASE_SHA: WEB_SHA,
        ODP_RELEASE_PROFILE: "dev-admin",
        ODP_RELEASE_MANIFEST_DIGEST: WEB_DIGEST,
      });
      const cookie = await productionSessionCookie();
      const fetchMock = stubExternalTransport(
        async () =>
          new Response(rawBody, {
            status: 200,
            headers: { "content-type": "application/json" },
          }),
      );

      const response = await getVersionedApiRoute(
        releaseIdentityRequest(cookie),
        releaseIdentityContext(),
      );

      expect(response.status).toBe(502);
      expect(response.headers.get("cache-control")).toBe("no-store");
      const body = (await response.json()) as Record<string, unknown>;
      expect(Object.keys(body)).toEqual(["error"]);
      expect(body).toMatchObject({
        error: {
          code: "WEB_API_UPSTREAM_UNAVAILABLE",
        },
      });
      for (const field of IDENTITY_FIELDS) {
        expect(field in body).toBe(false);
      }
      expect(fetchMock).toHaveBeenCalledTimes(2);
    },
  );

  it("preserves legacy session cookie upgrade on transformed 200 release-identity response", async () => {
    stubReleaseIdentityEnv({
      ODAY_RELEASE_SHA: WEB_SHA,
      ODP_RELEASE_PROFILE: "dev-admin",
      ODP_RELEASE_MANIFEST_DIGEST: WEB_DIGEST,
    });
    testSessionStore.oidcAccounts.set("legacy-user", {
      accountId: "account-123",
      subject: "user-123",
    });
    const now = Math.floor(Date.now() / 1000);
    const legacyCookie = await sealLegacyWebSession(
      {
        kind: "web-session",
        provider: "oidc",
        issuedAt: now,
        expiresAt: now + 600,
        subject: "legacy-user",
        accessToken: "real-access-token",
      },
      SECRET,
    );
    const fetchMock = stubExternalTransport(
      async () =>
        new Response(JSON.stringify(apiReleaseIdentityPayload()), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
    );

    const response = await getVersionedApiRoute(
      releaseIdentityRequest(legacyCookie),
      releaseIdentityContext(),
    );

    expect(response.status).toBe(200);
    expect(response.headers.get("cache-control")).toBe("no-store");
    expect(response.headers.get("set-cookie")).toContain(
      `${webSessionCookieName}=`,
    );
    await expect(response.json()).resolves.toMatchObject({
      release_sha: API_SHA,
      release_profile: "dev-admin",
      manifest_digest: API_DIGEST,
      web_release_sha: WEB_SHA,
      web_release_profile: "dev-admin",
      web_manifest_digest: WEB_DIGEST,
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("keeps streaming other /api/v1 routes without intercepting the response body", async () => {
    stubReleaseIdentityEnv({
      ODAY_RELEASE_SHA: WEB_SHA,
      ODP_RELEASE_PROFILE: "dev-admin",
      ODP_RELEASE_MANIFEST_DIGEST: WEB_DIGEST,
    });
    const cookie = await productionSessionCookie();
    const encoder = new TextEncoder();
    let streamController!: ReadableStreamDefaultController<Uint8Array>;
    let streamClosed = false;
    const streamPath = "/api/v1/operator/stream-check";
    const fetchMock = vi.fn(
      async (input: RequestInfo | URL): Promise<Response> => {
        const url = input instanceof URL ? input : new URL(String(input));
        if (fetchMock.mock.calls.length === 1) {
          expect(url.hostname).toBe("metadata.google.internal");
          return new Response(SERVICE_TOKEN, { status: 200 });
        }
        expect(String(url)).toBe(`${API_BASE_URL}${streamPath}`);
        const bodyStream = new ReadableStream<Uint8Array>({
          start(controller) {
            streamController = controller;
            controller.enqueue(encoder.encode("chunk-1:"));
          },
        });
        return new Response(bodyStream, {
          status: 200,
          headers: { "content-type": "text/plain" },
        });
      },
    );
    vi.stubGlobal("fetch", fetchMock);

    const request = new NextRequest(`https://web.example${streamPath}`, {
      method: "GET",
    });
    request.cookies.set(webSessionCookieName, cookie);
    const response = await getVersionedApiRoute(request, {
      params: Promise.resolve({ path: ["operator", "stream-check"] }),
    });

    expect(streamClosed).toBe(false);
    expect(response.status).toBe(200);
    expect(response.headers.get("cache-control")).toBe("no-store");

    streamController.enqueue(encoder.encode("chunk-2"));
    streamController.close();
    streamClosed = true;

    await expect(response.text()).resolves.toBe("chunk-1:chunk-2");
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it.each([401, 403, 404, 500, 503])(
    "fails closed on upstream HTTP %i without fabricating identity or switching sources",
    async (status) => {
      stubReleaseIdentityEnv({
        ODAY_RELEASE_SHA: WEB_SHA,
        ODP_RELEASE_PROFILE: "dev-admin",
        ODP_RELEASE_MANIFEST_DIGEST: WEB_DIGEST,
      });
      const cookie = await productionSessionCookie();
      const fetchMock = stubExternalTransport(
        async () =>
          new Response(JSON.stringify({ error: { code: "UPSTREAM_FAILURE" } }), {
            status,
            headers: { "content-type": "application/json" },
          }),
      );

      const response = await getVersionedApiRoute(
        releaseIdentityRequest(cookie),
        releaseIdentityContext(),
      );

      expect(response.status).toBe(status);
      expect(response.headers.get("cache-control")).toBe("no-store");
      const body = (await response.json()) as Record<string, unknown>;
      expect(body).toEqual({ error: { code: "UPSTREAM_FAILURE" } });
      for (const field of IDENTITY_FIELDS) {
        expect(field in body).toBe(false);
      }
      expect(fetchMock).toHaveBeenCalledTimes(2);
    },
  );

  it("fails closed without a session in production before contacting any upstream", async () => {
    stubReleaseIdentityEnv({
      ODAY_RELEASE_SHA: WEB_SHA,
      ODP_RELEASE_PROFILE: "dev-admin",
      ODP_RELEASE_MANIFEST_DIGEST: WEB_DIGEST,
    });
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    const response = await getVersionedApiRoute(
      releaseIdentityRequest(),
      releaseIdentityContext(),
    );

    expect(response.status).toBe(401);
    expect(response.headers.get("cache-control")).toBe("no-store");
    const body = (await response.json()) as Record<string, unknown>;
    expect(body).toMatchObject({
      error: { code: "WEB_SESSION_REQUIRED" },
    });
    for (const field of IDENTITY_FIELDS) {
      expect(field in body).toBe(false);
    }
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
