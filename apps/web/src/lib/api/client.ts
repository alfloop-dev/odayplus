import { createOdpApiClient, type OdpApiClient } from "@oday-plus/openapi-client";
import { cookies, headers } from "next/headers";
import {
  resolveGoogleMetadataIdentityToken,
  type ServiceIdentityTokenResolver,
} from "../auth/cloudRunIdentity";
import {
  readWebSession,
  webSessionCookieName,
} from "../auth/session";
import {
  allowLegacyTrustedHeaders,
  isProductionWebRuntime,
} from "../auth/runtime";

/**
 * Resolve the backend client for server components. Production requests are
 * authenticated only from the encrypted HttpOnly web session and carry the
 * Cloud Run service identity token required by private API transport.
 */
export async function getServerApiClient(dependencies: {
  resolveServiceIdentityToken?: ServiceIdentityTokenResolver;
  environment?: NodeJS.ProcessEnv;
} = {}): Promise<OdpApiClient | null> {
  const environment = dependencies.environment ?? process.env;
  const defaultHeaders: Record<string, string> = {};
  const production = isProductionWebRuntime(environment);
  try {
    const cookieStore = await cookies();
    const session = await readWebSession(
      cookieStore.get(webSessionCookieName)?.value,
      { environment },
    );
    if (session?.accessToken) {
      defaultHeaders.authorization = `Bearer ${session.accessToken}`;
    } else if (production) {
      return null;
    }

    const requestHeaders = await headers();
    const correlation = requestHeaders.get("x-correlation-id");
    const operatorRole = requestHeaders.get("x-operator-role");
    if (correlation) defaultHeaders["x-correlation-id"] = correlation;
    if (operatorRole) defaultHeaders["x-operator-role"] = operatorRole;

    if (!session && allowLegacyTrustedHeaders(environment)) {
      for (const name of ["x-subject-id", "x-roles", "x-tenant-id"]) {
        const value = requestHeaders.get(name);
        if (value) defaultHeaders[name] = value;
      }
    }
  } catch {
    if (production) return null;
  }

  if (production) {
    const baseUrl = environment.ODP_API_BASE_URL?.trim();
    const audience = environment.ODP_API_SERVICE_AUDIENCE?.trim();
    if (!baseUrl || !audience) return null;
    try {
      const serviceIdentityToken = await (
        dependencies.resolveServiceIdentityToken ??
        resolveGoogleMetadataIdentityToken
      )(audience);
      defaultHeaders["x-serverless-authorization"] =
        `Bearer ${serviceIdentityToken}`;
    } catch {
      return null;
    }
    return createOdpApiClient({ baseUrl, defaultHeaders });
  }
  return createOdpApiClient({ defaultHeaders });
}
