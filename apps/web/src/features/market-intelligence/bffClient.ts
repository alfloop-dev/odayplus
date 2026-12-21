/**
 * Browser-safe Market Intelligence BFF client & URL context helpers (W33).
 *
 * Strictly free of `next/headers` so it can be shared between the server
 * MarketIntelligencePanel and the client NetworkFindAreasWorkspace without
 * pulling server-only APIs into client bundles.
 */

import type { components, paths } from "../../api/generated/market-intelligence/types";
import {
  operatorLoadFailureFromError,
  operatorLoadFailureFromResponse,
  type OperatorLoadFailure,
} from "../../../features/operator/operatorDataMode";

export type MarketIntelligenceSearchParams = Record<
  string,
  string | string[] | undefined
>;

export type CoverageQuery = NonNullable<
  paths["/market-intelligence/coverage"]["get"]["parameters"]["query"]
>;

export type CoverageSurface = components["schemas"]["CoverageSurface"];
export type SiteEvidenceChain = components["schemas"]["SiteEvidenceChain"];
export type CandidateCompareResult = components["schemas"]["CandidateCompareResult"];

export type MarketIntelligenceDataVersion = {
  surfaceId: string | null;
  versionLabel: string | null;
  readiness: string | null;
  periodGrain: string | null;
  observedAt: string | null;
};

export type MarketIntelligenceQueryState = {
  filters: CoverageQuery;
  siteId: string | undefined;
  siteIds: string[];
};

export const MARKET_INTELLIGENCE_FILTER_KEYS = [
  "surface_id",
  "admin_code",
  "h3_index",
  "business_date",
  "readiness",
  "state",
  "limit",
  "site_id",
  "site_ids",
] as const;

export type MarketIntelligenceRead<T> =
  | { ok: true; value: T | null }
  | { ok: false; failure: OperatorLoadFailure }
  | { ok: false; superseded: true };

function first(
  params: MarketIntelligenceSearchParams,
  name: string,
): string | undefined {
  const value = params[name];
  return Array.isArray(value) ? value[0] : value;
}

function positiveInteger(value: string | undefined): number | undefined {
  if (!value) return undefined;
  const parsed = Number(value);
  return Number.isInteger(parsed) && parsed > 0 ? parsed : undefined;
}

export function shouldShowMarketIntelligence(
  params: MarketIntelligenceSearchParams,
): boolean {
  return (
    first(params, "ws") === "network" &&
    first(params, "panel") === "market-intelligence"
  );
}

export function parseMarketIntelligenceParams(
  params: MarketIntelligenceSearchParams | URLSearchParams,
): MarketIntelligenceQueryState {
  const record: MarketIntelligenceSearchParams =
    params instanceof URLSearchParams
      ? Object.fromEntries(params.entries())
      : params;
  const siteId = first(record, "site_id")?.trim() || undefined;
  const siteIds = Array.from(
    new Set(
      (first(record, "site_ids") ?? "")
        .split(",")
        .map((value) => value.trim())
        .filter(Boolean),
    ),
  );
  const filters: CoverageQuery = {
    surface_id: first(record, "surface_id")?.trim() || undefined,
    admin_code: first(record, "admin_code")?.trim() || undefined,
    h3_index: first(record, "h3_index")?.trim() || undefined,
    business_date: first(record, "business_date")?.trim() || undefined,
    readiness: first(record, "readiness")?.trim() || undefined,
    state: first(record, "state")?.trim() || undefined,
    limit: positiveInteger(first(record, "limit")),
  };
  return { filters, siteId, siteIds };
}

export function serializeMarketIntelligenceParams(
  existing: URLSearchParams,
  updates: Partial<{
    panel: "market-intelligence" | null;
    surface_id: string | null;
    admin_code: string | null;
    h3_index: string | null;
    business_date: string | null;
    readiness: string | null;
    state: string | null;
    limit: number | null;
    site_id: string | null;
    site_ids: string[] | null;
  }>,
): URLSearchParams {
  const next = new URLSearchParams(existing.toString());
  if ("panel" in updates) {
    if (updates.panel) next.set("panel", updates.panel);
    else next.delete("panel");
  }
  const stringKeys = [
    "surface_id",
    "admin_code",
    "h3_index",
    "business_date",
    "readiness",
    "state",
    "site_id",
  ] as const;
  for (const key of stringKeys) {
    if (key in updates) {
      const value = updates[key];
      if (value && value.trim()) next.set(key, value.trim());
      else next.delete(key);
    }
  }
  if ("limit" in updates) {
    if (typeof updates.limit === "number" && Number.isInteger(updates.limit) && updates.limit > 0) {
      next.set("limit", String(updates.limit));
    } else {
      next.delete("limit");
    }
  }
  if ("site_ids" in updates) {
    const cleaned = Array.from(new Set((updates.site_ids ?? []).map((id) => id.trim()).filter(Boolean)));
    if (cleaned.length > 0) next.set("site_ids", cleaned.join(","));
    else next.delete("site_ids");
  }
  return next;
}

function buildQueryString(params: object): string {
  const query = new URLSearchParams();
  for (const [name, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== "") {
      query.set(name, String(value));
    }
  }
  const encoded = query.toString();
  return encoded ? `?${encoded}` : "";
}

function isObjectRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

async function readBffJson<T>(
  label: string,
  path: string,
  correlationId: string,
  deps: {
    headers?: Record<string, string>;
    fetchImpl?: typeof fetch;
    sessionGuard?: () => Promise<boolean>;
  },
): Promise<MarketIntelligenceRead<T>> {
  const transport = deps.fetchImpl ?? fetch;
  const guard = deps.sessionGuard;
  try {
    if (guard && !(await guard())) return { ok: false, superseded: true };
    const response = await transport(`/api/v1${path}`, {
      cache: "no-store",
      headers: {
        Accept: "application/json",
        "X-Correlation-Id": correlationId,
        ...(deps.headers ?? {}),
      },
    });
    if (guard && !(await guard())) return { ok: false, superseded: true };
    if (response.status === 404) {
      return { ok: true, value: null };
    }
    if (!response.ok) {
      const failure = await operatorLoadFailureFromResponse(response, label, correlationId);
      if (guard && !(await guard())) return { ok: false, superseded: true };
      return { ok: false, failure };
    }
    let body: unknown;
    try {
      body = await response.json();
    } catch {
      if (guard && !(await guard())) return { ok: false, superseded: true };
      return {
        ok: false,
        failure: {
          correlationId: response.headers?.get?.("x-correlation-id") ?? correlationId,
          httpStatus: response.status,
          kind: "unknown",
          occurredAt: new Date().toISOString(),
          technicalDetail: `${label} returned invalid JSON`,
        },
      };
    }
    if (guard && !(await guard())) return { ok: false, superseded: true };
    if (!isObjectRecord(body)) {
      return {
        ok: false,
        failure: {
          correlationId: response.headers?.get?.("x-correlation-id") ?? correlationId,
          httpStatus: response.status,
          kind: "unknown",
          occurredAt: new Date().toISOString(),
          technicalDetail: `${label} returned a non-object body`,
        },
      };
    }
    return { ok: true, value: body as T };
  } catch (error) {
    if (guard && !(await guard())) return { ok: false, superseded: true };
    return { ok: false, failure: operatorLoadFailureFromError(error, label, correlationId) };
  }
}

export function extractMarketIntelligenceDataVersion(
  coverage: CoverageSurface | null,
  evidence: SiteEvidenceChain | null,
): MarketIntelligenceDataVersion {
  const rawCoverage = isObjectRecord(coverage) ? coverage : null;
  const rawEvidence = isObjectRecord(evidence) ? evidence : null;
  const readText = (obj: Record<string, unknown> | null, ...keys: string[]): string | null => {
    if (!obj) return null;
    for (const key of keys) {
      const val = obj[key];
      if (typeof val === "string" && val.trim()) return val.trim();
    }
    return null;
  };
  return {
    surfaceId: readText(rawCoverage, "surface_id"),
    versionLabel:
      readText(rawCoverage, "published_version", "dataset_version", "snapshot_version", "version")
      ?? readText(rawEvidence, "published_version", "dataset_version", "snapshot_version"),
    readiness: readText(rawCoverage, "readiness"),
    periodGrain: readText(rawEvidence, "period_grain") ?? readText(rawCoverage, "period_grain"),
    observedAt:
      readText(rawCoverage, "observed_at", "as_of", "business_date", "generated_at")
      ?? readText(rawEvidence, "observed_at", "as_of", "generated_at"),
  };
}

export function fetchMarketCoverageBff(
  filters: CoverageQuery,
  deps: {
    headers?: Record<string, string>;
    fetchImpl?: typeof fetch;
    sessionGuard?: () => Promise<boolean>;
    correlationId?: string;
  } = {},
): Promise<MarketIntelligenceRead<CoverageSurface>> {
  return readBffJson<CoverageSurface>(
    "market-intelligence-coverage",
    `/market-intelligence/coverage${buildQueryString(filters)}`,
    deps.correlationId ?? "corr-mi-coverage-read",
    deps,
  );
}

export function fetchSiteEvidenceBff(
  siteId: string,
  deps: {
    headers?: Record<string, string>;
    fetchImpl?: typeof fetch;
    sessionGuard?: () => Promise<boolean>;
    correlationId?: string;
  } = {},
): Promise<MarketIntelligenceRead<SiteEvidenceChain>> {
  return readBffJson<SiteEvidenceChain>(
    "market-intelligence-evidence",
    `/market-intelligence/evidence/${encodeURIComponent(siteId)}`,
    deps.correlationId ?? "corr-mi-evidence-read",
    deps,
  );
}

export function fetchCandidateCompareBff(
  siteIds: string[],
  deps: {
    headers?: Record<string, string>;
    fetchImpl?: typeof fetch;
    sessionGuard?: () => Promise<boolean>;
    correlationId?: string;
  } = {},
): Promise<MarketIntelligenceRead<CandidateCompareResult>> {
  return readBffJson<CandidateCompareResult>(
    "market-intelligence-compare",
    `/market-intelligence/compare${buildQueryString({ site_ids: siteIds.join(",") })}`,
    deps.correlationId ?? "corr-mi-compare-read",
    deps,
  );
}
