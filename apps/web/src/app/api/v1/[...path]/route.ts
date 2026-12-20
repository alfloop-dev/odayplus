import { NextResponse, type NextRequest } from "next/server";
import { proxyApiRequest } from "../../../../lib/auth/proxy";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

type RouteContext = { params: Promise<{ path: string[] }> };

async function transformReleaseIdentityResponse(
  response: Response,
  responseHeaders: Headers,
): Promise<NextResponse> {
  // Use the SAME authenticated upstream resolver as business writes. Report
  // the Web revision separately; never trust the CLI's independent API URL.
  const payload = await response.json();
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    throw new Error("Invalid upstream release-identity payload");
  }
  const headers = new Headers(responseHeaders);
  headers.set("cache-control", "no-store");
  headers.delete("content-length");
  headers.delete("content-encoding");
  return NextResponse.json(
    {
      ...payload,
      web_release_sha:
        process.env.ODAY_RELEASE_SHA ??
        process.env.ODP_RELEASE_COMMIT_SHA ??
        "",
      web_release_profile:
        process.env.ODP_RELEASE_PROFILE?.trim() || "full",
      web_manifest_digest: process.env.ODP_RELEASE_MANIFEST_DIGEST ?? "",
    },
    { status: response.status, headers },
  );
}

async function handler(
  request: NextRequest,
  context: RouteContext,
): Promise<Response> {
  const { path } = await context.params;
  const upstreamPath = `/api/v1/${path.map(encodeURIComponent).join("/")}`;
  const isReleaseIdentityGet =
    request.method === "GET" &&
    upstreamPath === "/api/v1/platform/release-identity";
  return proxyApiRequest(
    request,
    upstreamPath,
    process.env,
    isReleaseIdentityGet
      ? { transformOkResponse: transformReleaseIdentityResponse }
      : undefined,
  );
}

export const GET = handler;
export const POST = handler;
export const PUT = handler;
export const PATCH = handler;
export const DELETE = handler;
export const HEAD = handler;
export const OPTIONS = handler;

