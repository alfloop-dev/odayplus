"use client";

// Governed geocoder address search & canonical adoption — provider port (ODP-CAP-GEOCODER-SEARCH-001).
//
// Owned layer  : the ONLY call path the geocoder search & adoption surface uses,
//                its error vocabulary, the #1418 billing guard, and the parser
//                that decides which provider rows are admissible as candidates.
// Not changing : backend authorization, tenant isolation, or durable storage in
//                NetworkListingService.
// Composes with: ../operatorNetworkClient's OperatorApiError contract, so a
//                geocoder failure renders through the same error envelope
//                (summary / next action / code / correlation ID) as every other
//                network surface.
//
// THE INVARIANT: every failure path returns { ok: false, error }. There is no
// path through this module that produces a GeocodeCandidate with a coordinate
// that was defaulted, interpolated, or otherwise invented, or calls the retired
// direct provider gateway.

import type { OperatorApiError, OperatorApiResult } from "../operatorNetworkClient";
import { newCorrelationId, randomToken } from "../operatorNetworkClient";
import {
  evaluateBillableGeocodeTrigger,
  isTrustedGeocodeProvider,
  normalizeAddress,
} from "./geocoderPolicy";
import type {
  GeocodeAddressChangeKind,
  GeocodeAdoptionResponse,
  GeocodeAuditEvent,
  GeocodeCandidate,
  GeocodeSearchResult,
} from "./geocoderTypes";

export type GeocoderApiError = OperatorApiError;
export type GeocoderResult<T> = OperatorApiResult<T>;
export type GeocoderAdoptResult =
  | { ok: true; value: GeocodeAdoptionResponse }
  | { ok: false; error: GeocoderApiError }
  | { ok: false; superseded: true };

/** Canonical BFF routes backed by NetworkListingService. */
export const CANONICAL_GEOCODE_SEARCH_PATH =
  "/api/v1/operator/network-listings/geocode/search";
export const CANONICAL_GEOCODE_ADOPT_PATH =
  "/api/v1/operator/network-listings/geocode/adopt";

/** Client-side timeout. Longer than a healthy lookup, shorter than the UI's patience. */
const REQUEST_TIMEOUT_MS = 10_000;

const STATUS_ERRORS: Record<number, { code: string; next: string; retryable: boolean }> = {
  400: {
    code: "ODP-GEOCODER-QUERY-INVALID",
    next: "請輸入含縣市、路名與門牌的完整地址後重新搜尋。",
    retryable: false,
  },
  401: {
    code: "ODP-GEOCODER-UNAUTHORIZED",
    next: "地址服務憑證未生效，請洽平台維運；此畫面不會以估計座標代替。",
    retryable: false,
  },
  403: {
    code: "ODP-GEOCODER-FORBIDDEN",
    next: "你的角色不可執行此地址定位操作，請改由展店角色操作。",
    retryable: false,
  },
  404: {
    code: "ODP-GEOCODER-NOT-FOUND",
    next: "找不到指定的候選點或區域，請重新載入列表後再試。",
    retryable: false,
  },
  409: {
    code: "ODP-GEOCODER-CONFLICT",
    next: "候選點版本或冪等請求衝突，請重新整理後確認最新狀態。",
    retryable: false,
  },
  422: {
    code: "ODP-GEOCODER-POLICY-REJECTED",
    next: "請確認地址、來源資訊與人工覆核欄位皆符合規範後重試。",
    retryable: false,
  },
  429: {
    code: "ODP-GEOCODER-RATE-LIMITED",
    next: "地址服務已達流量上限，請稍後再搜尋。",
    retryable: true,
  },
  502: {
    code: "ODP-GEOCODER-UPSTREAM",
    next: "上游地址服務回應異常，請稍後重試；必要時改用人工輸入座標並留下覆核理由。",
    retryable: true,
  },
  503: {
    code: "ODP-GEOCODER-UNAVAILABLE",
    next: "地址服務尚未設定或暫停服務，請洽平台維運。",
    retryable: true,
  },
  504: {
    code: "ODP-GEOCODER-UPSTREAM-TIMEOUT",
    next: "上游地址服務逾時，請稍後重試。",
    retryable: true,
  },
};

/** True when a URL targets the retired direct gateway host. */
export function isFrozenProviderGatewayUrl(url: string): boolean {
  const lowered = url.trim().toLowerCase();
  if (!lowered) return false;
  return lowered.includes("provider-gateway");
}

/** The configured geocoder endpoint, or null when absent, mock, or retired gateway. */
export function resolveGeocoderUrl(): string | null {
  const configured = (process.env.NEXT_PUBLIC_ODP_GEOCODER_URL ?? "").trim();
  if (!configured || configured.startsWith("mock://") || isFrozenProviderGatewayUrl(configured)) {
    return null;
  }
  return configured;
}

export function isGeocoderConfigured(): boolean {
  return resolveGeocoderUrl() !== null;
}

/**
 * The unconfigured state. This is an honest empty surface, not a degraded one:
 * the operator is told the lookup did not happen, so nothing on screen can be
 * mistaken for a provider answer.
 */
export function unconfiguredGeocoderError(): GeocoderApiError {
  return {
    status: 0,
    code: "ODP-GEOCODER-UNCONFIGURED",
    summary:
      "尚未設定地址定位服務，地址搜尋無法使用。",
    nextAction:
      "請聯繫平台維運設定地址服務位址（不使用已停用直連閘道）。此畫面不會顯示模擬座標，也不會以行政區中心點代替實際定位。",
    correlationId: null,
    occurredAt: new Date().toISOString(),
    retryable: false,
  };
}

/** Error returned locally when #1418 prevents a duplicate billable lookup. */
export function unchangedAddressGeocodeError(correlationId: string | null = null): GeocoderApiError {
  return {
    status: 0,
    code: "ODP-GEOCODER-UNCHANGED-ADDRESS",
    summary: "地址未變更，依 #1418 規範不會重複呼叫計費定位服務。",
    nextAction: "請先新增或修改地址內容（縣市、路名或門牌），再執行定位搜尋。",
    correlationId,
    occurredAt: new Date().toISOString(),
    retryable: false,
  };
}

/** Stable idempotency key for one logical adopt/reject action across retries. */
export function newGeocodeAdoptIdempotencyKey(scopeKey: string): string {
  const normalized = scopeKey.replace(/[^A-Za-z0-9._:-]/g, "-").slice(0, 48) || "geocode";
  return `geocode-adopt-${normalized}-${randomToken()}`;
}

/**
 * Search the geocoder for an address.
 *
 * `deps.fetchImpl` exists so tests drive the parser and the error mapping
 * without a network or a global patch. Production workspace callers pass
 * `endpointUrl: CANONICAL_GEOCODE_SEARCH_PATH`.
 */
export async function searchAddress(
  query: string,
  deps: {
    fetchImpl?: typeof fetch;
    endpointUrl?: string;
    correlationId?: string;
    headers?: Record<string, string>;
    timeoutMs?: number;
    addressChangeKind?: GeocodeAddressChangeKind;
    previousAddress?: string | null;
    heatZoneId?: string | null;
  } = {},
): Promise<GeocoderResult<GeocodeSearchResult>> {
  const correlationId = deps.correlationId ?? newCorrelationId();
  const trigger = evaluateBillableGeocodeTrigger({
    query,
    addressChangeKind: deps.addressChangeKind,
    previousAddress: deps.previousAddress,
  });
  if (!trigger.allowed) {
    return { ok: false, error: unchangedAddressGeocodeError(correlationId) };
  }

  const rawEndpoint = deps.endpointUrl?.trim();
  const url = rawEndpoint
    ? rawEndpoint.startsWith("mock://") || isFrozenProviderGatewayUrl(rawEndpoint)
      ? null
      : rawEndpoint
    : resolveGeocoderUrl();
  if (!url) return { ok: false, error: unconfiguredGeocoderError() };

  const fetchImpl = deps.fetchImpl ?? (typeof fetch !== "undefined" ? fetch : undefined);
  if (!fetchImpl) {
    return { ok: false, error: unconfiguredGeocoderError() };
  }

  const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
  const timer = controller
    ? setTimeout(() => controller.abort(), deps.timeoutMs ?? REQUEST_TIMEOUT_MS)
    : null;

  const isCanonicalPath = url === CANONICAL_GEOCODE_SEARCH_PATH || url.endsWith(CANONICAL_GEOCODE_SEARCH_PATH);
  const bodyPayload: Record<string, unknown> = { address: query };
  if (isCanonicalPath) {
    if (deps.addressChangeKind) bodyPayload.addressChangeKind = deps.addressChangeKind;
    if (deps.previousAddress) bodyPayload.previousAddress = deps.previousAddress;
    if (deps.heatZoneId) bodyPayload.heatZoneId = deps.heatZoneId;
  }

  try {
    const response = await fetchImpl(url, {
      method: "POST",
      cache: "no-store",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        "X-Correlation-Id": correlationId,
        ...(deps.headers ?? {}),
      },
      body: JSON.stringify(bodyPayload),
      signal: controller?.signal,
    });

    if (!response.ok) {
      return { ok: false, error: await toStatusError(response, correlationId) };
    }

    // A body that will not parse is a failure, not an empty result: "no
    // candidates" and "we could not read the answer" must not look alike.
    let payload: unknown;
    try {
      payload = await response.json();
    } catch {
      return {
        ok: false,
        error: {
          status: response.status,
          code: "ODP-GEOCODER-MALFORMED",
          summary: "地址服務回應格式無法解析，本次搜尋沒有取得任何可用座標。",
          nextAction: "請重試一次；若持續發生，請附上 correlation ID 通報平台維運。",
          correlationId,
          occurredAt: new Date().toISOString(),
          retryable: true,
        },
      };
    }

    return { ok: true, value: parseSearchPayload(payload, query, correlationId) };
  } catch (error) {
    return { ok: false, error: toTransportError(error, correlationId) };
  } finally {
    if (timer !== null) clearTimeout(timer);
  }
}

/**
 * Persist an adopted geocode candidate or audited rejection through the
 * canonical Network Listings BFF endpoint.
 */
export async function adoptGeocodeCandidate(
  input: {
    audit: GeocodeAuditEvent;
    heatZoneId?: string | null;
    candidateId?: string | null;
    expectedVersion?: number | null;
    idempotencyKey: string;
  },
  deps: {
    fetchImpl?: typeof fetch;
    headers?: Record<string, string>;
    correlationId?: string;
    timeoutMs?: number;
    sessionGuard?: () => Promise<boolean>;
  } = {},
): Promise<GeocoderAdoptResult> {
  const correlationId = deps.correlationId || input.audit.correlationId || newCorrelationId();
  const { audit } = input;

  if (audit.action !== "search_rejected") {
    const selected = audit.selected;
    if (
      !selected
      || !Number.isFinite(selected.latitude)
      || !Number.isFinite(selected.longitude)
      || !selected.precision?.trim()
      || !selected.providerRequestId?.trim()
      || !isTrustedGeocodeProvider(selected.provider)
    ) {
      return {
        ok: false,
        error: {
          status: 0,
          code: "ODP-GEOCODER-SOURCE-UNAVAILABLE",
          summary: "缺少可驗證的地址來源或有效座標，系統拒絕保存。",
          nextAction: "請重新透過已核准的定位服務搜尋地址後再採用。",
          correlationId,
          occurredAt: new Date().toISOString(),
          retryable: false,
        },
      };
    }
  }

  const fetchImpl = deps.fetchImpl ?? (typeof fetch !== "undefined" ? fetch : undefined);
  if (!fetchImpl) {
    return { ok: false, error: unconfiguredGeocoderError() };
  }

  if (deps.sessionGuard && !(await deps.sessionGuard())) {
    return { ok: false, superseded: true };
  }

  const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
  const timer = controller
    ? setTimeout(() => controller.abort(), deps.timeoutMs ?? REQUEST_TIMEOUT_MS)
    : null;

  const requestHeaders: Record<string, string> = {
    "Content-Type": "application/json",
    Accept: "application/json",
    "Idempotency-Key": input.idempotencyKey,
    "X-Correlation-Id": correlationId,
    ...(deps.headers ?? {}),
  };
  if (typeof input.expectedVersion === "number" && Number.isInteger(input.expectedVersion) && input.expectedVersion >= 1) {
    requestHeaders["If-Match"] = String(input.expectedVersion);
  }

  const bodyPayload = {
    action: audit.action,
    addressRaw: audit.addressRaw,
    heatZoneId: input.heatZoneId ?? null,
    candidateId: input.candidateId ?? null,
    selected: audit.selected
      ? {
          latitude: audit.selected.latitude,
          longitude: audit.selected.longitude,
          precision: audit.selected.precision,
          confidence: Number.isFinite(audit.selected.confidence) ? audit.selected.confidence : null,
          provider: audit.selected.provider,
          providerRequestId: audit.selected.providerRequestId,
          formattedAddress: audit.selected.formattedAddress,
          observedAt: audit.occurredAt,
        }
      : null,
    flags: audit.flags,
    requirement: audit.requirement,
    reviewReason: audit.reviewReason,
    reviewAcknowledged: audit.reviewAcknowledged,
    riskSummary: audit.riskSummary,
    expectedVersion: input.expectedVersion ?? null,
  };

  try {
    const response = await fetchImpl(CANONICAL_GEOCODE_ADOPT_PATH, {
      method: "POST",
      cache: "no-store",
      headers: requestHeaders,
      body: JSON.stringify(bodyPayload),
      signal: controller?.signal,
    });
    if (deps.sessionGuard && !(await deps.sessionGuard())) {
      return { ok: false, superseded: true };
    }
    if (!response.ok) {
      return { ok: false, error: await toStatusError(response, correlationId) };
    }
    let payload: unknown;
    try {
      payload = await response.json();
    } catch {
      return {
        ok: false,
        error: {
          status: response.status,
          code: "ODP-GEOCODER-MALFORMED",
          summary: "座標保存回應格式無法解析，請重新整理確認實際保存狀態。",
          nextAction: "請保留同一操作並重試（相同 Idempotency-Key 不會重複建立候選）。",
          correlationId,
          occurredAt: new Date().toISOString(),
          retryable: true,
        },
      };
    }
    if (deps.sessionGuard && !(await deps.sessionGuard())) {
      return { ok: false, superseded: true };
    }
    if (!isRecord(payload) || (payload.status !== "adopted" && payload.status !== "rejected") || !isRecord(payload.geocodeReceipt)) {
      return {
        ok: false,
        error: {
          status: response.status,
          code: "ODP-GEOCODER-MALFORMED",
          summary: "座標保存回應缺少必要收據欄位，無法確認保存成功。",
          nextAction: "請重新整理確認候選點狀態，或以同一操作重試。",
          correlationId,
          occurredAt: new Date().toISOString(),
          retryable: false,
        },
      };
    }
    return { ok: true, value: payload as unknown as GeocodeAdoptionResponse };
  } catch (error) {
    if (deps.sessionGuard && !(await deps.sessionGuard())) {
      return { ok: false, superseded: true };
    }
    return { ok: false, error: toTransportError(error, correlationId) };
  } finally {
    if (timer !== null) clearTimeout(timer);
  }
}

/**
 * Parse a provider payload into candidates.
 *
 * Accepts both shapes on the wire: the gateway's current single-result
 * `{ result, request_id, observed_at }` and the multi-candidate
 * `{ results: [...] }` the production endpoint will return. Rows without two
 * finite coordinates are dropped and counted in `rejectedRowCount`.
 */
export function parseSearchPayload(
  payload: unknown,
  query: string,
  correlationId: string,
): GeocodeSearchResult {
  const searchedAt = new Date().toISOString();
  const normalizedQuery = normalizeAddress(query).normalized;
  const body = isRecord(payload) ? payload : {};

  const rows: unknown[] = Array.isArray(body.results)
    ? body.results
    : isRecord(body.result)
      ? [body.result]
      : [];

  const candidates: GeocodeCandidate[] = [];
  let rejectedRowCount = 0;

  rows.forEach((row, index) => {
    const candidate = toCandidate(row, {
      query,
      index,
      fallbackRequestId: readString(body.request_id) || correlationId,
      fallbackObservedAt: readString(body.observed_at) || searchedAt,
      fallbackProvider: readString(body.upstream),
    });
    if (candidate) candidates.push(candidate);
    else rejectedRowCount += 1;
  });

  return { query, normalizedQuery, candidates, correlationId, searchedAt, rejectedRowCount };
}

/**
 * Convert one provider row into a candidate, or null if it is not admissible.
 *
 * Coordinates are the hard gate. Everything else degrades to an empty string or
 * a value the policy will flag — but a row missing latitude or longitude, or
 * carrying a non-finite one, is never given a placeholder position.
 */
function toCandidate(
  row: unknown,
  context: {
    query: string;
    index: number;
    fallbackRequestId: string;
    fallbackObservedAt: string;
    fallbackProvider: string;
  },
): GeocodeCandidate | null {
  if (!isRecord(row)) return null;

  const latitude = readFiniteNumber(row.latitude ?? row.lat);
  const longitude = readFiniteNumber(row.longitude ?? row.lng ?? row.lon);
  if (latitude === null || longitude === null) return null;

  const providerRequestId =
    readString(row.provider_request_id) || readString(row.request_id) || context.fallbackRequestId;
  // Confidence is deliberately NOT defaulted to a passing value. An absent
  // confidence yields NaN, which the policy reads as below-threshold and routes
  // to human review — the opposite of assuming the provider was sure.
  const confidence = readFiniteNumber(row.confidence);

  return {
    candidateId: `${providerRequestId}#${context.index}`,
    addressRaw: context.query,
    formattedAddress:
      readString(row.formatted_address) || readString(row.normalized_address) || readString(row.address),
    latitude,
    longitude,
    precision: readString(row.precision) || readString(row.geocode_precision),
    confidence: confidence === null ? Number.NaN : confidence,
    provider: readString(row.provider_id) || readString(row.provider) || context.fallbackProvider,
    providerRequestId,
    adminCity: readString(row.city) || readString(row.admin_city),
    adminDistrict: readString(row.district) || readString(row.admin_district),
    observedAt: readString(row.observed_at) || context.fallbackObservedAt,
  };
}

async function toStatusError(response: Response, correlationId: string): Promise<GeocoderApiError> {
  const mapped = STATUS_ERRORS[response.status];
  // The server's own copy is preferred over anything invented here; `detail` is
  // the FastAPI convention the gateway and API both use.
  let detail = "";
  try {
    const body: unknown = await response.json();
    if (isRecord(body)) detail = readString(body.detail) || readString(body.message);
  } catch {
    detail = "";
  }

  return {
    status: response.status,
    code: mapped?.code ?? `ODP-GEOCODER-HTTP-${response.status}`,
    summary: detail || `地址服務回應 ${response.status}，本次搜尋沒有取得任何可用座標。`,
    nextAction: mapped?.next ?? "請稍後重試；若持續發生，請附上 correlation ID 通報平台維運。",
    correlationId: response.headers?.get?.("X-Correlation-Id") ?? correlationId,
    occurredAt: new Date().toISOString(),
    retryable: mapped ? mapped.retryable : response.status >= 500,
  };
}

function toTransportError(error: unknown, correlationId: string): GeocoderApiError {
  const isAbort = error instanceof Error && error.name === "AbortError";
  return {
    status: 0,
    code: isAbort ? "ODP-GEOCODER-TIMEOUT" : "ODP-GEOCODER-NETWORK",
    summary: isAbort
      ? "地址服務逾時未回應，本次搜尋沒有取得任何可用座標。"
      : "無法連線至地址服務，本次搜尋沒有取得任何可用座標。",
    nextAction: "請確認網路連線後重試；你輸入的地址已保留，畫面不會顯示推估位置。",
    correlationId,
    occurredAt: new Date().toISOString(),
    retryable: true,
  };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function readString(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

/** Numbers only — a numeric *string* is a provider contract violation, not a coordinate. */
function readFiniteNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}
