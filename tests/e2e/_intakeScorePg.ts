import { expect, request as playwrightRequest, test as playwrightTest, type APIRequestContext, type Page, type Request, type Response } from "@playwright/test";
import { randomUUID } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import type { CanonicalIntakeReceipt, NativeIntakeScope } from "@oday-plus/openapi-client";

export type ObservedGet = {
  response: Response;
  startedAt: string | null;
  completedAt: string;
  elapsedMs: number | null;
};

/**
 * Observe a single matching GET request for either its HTTP response or an
 * early `requestfailed` / `close` termination without hanging for the test
 * timeout or emitting an unhandled rejection before `wait()` is awaited.
 */
export function observeGet(page: Page, predicate: (request: Request) => boolean, label: string) {
  const started = new WeakMap<Request, { startedAt: string; startedMs: number }>();
  let settled = false;
  let outcome: { ok: true; value: ObservedGet } | { ok: false; error: Error } | null = null;
  let notify: (() => void) | null = null;
  const finish = (result: { ok: true; value: ObservedGet } | { ok: false; error: Error }) => {
    if (settled) return;
    settled = true;
    outcome = result;
    cleanup();
    notify?.();
  };
  const onRequest = (request: Request) => {
    if (request.method() !== "GET" || !predicate(request)) return;
    started.set(request, { startedAt: new Date().toISOString(), startedMs: performance.now() });
  };
  const onResponse = (response: Response) => {
    const request = response.request();
    if (request.method() !== "GET" || !predicate(request)) return;
    const timing = started.get(request);
    const completedAt = new Date().toISOString();
    const elapsedMs = timing ? Math.round(performance.now() - timing.startedMs) : null;
    finish({ ok: true, value: { response, startedAt: timing?.startedAt ?? null, completedAt, elapsedMs } });
  };
  const onRequestFailed = (request: Request) => {
    if (request.method() !== "GET" || !predicate(request)) return;
    const timing = started.get(request);
    const failedAt = new Date().toISOString();
    const elapsedMs = timing ? Math.round(performance.now() - timing.startedMs) : null;
    const parsed = new URL(request.url());
    const reason = request.failure()?.errorText ?? "unknown";
    finish({
      ok: false,
      error: new Error(
        `${label}: GET ${parsed.pathname}${parsed.search} failed before response (${reason}; ` +
        `startedAt=${timing?.startedAt ?? "unknown"}, failedAt=${failedAt}, elapsedMs=${elapsedMs ?? "unknown"})`,
      ),
    });
  };
  const onClose = () => {
    finish({ ok: false, error: new Error(`${label}: page closed before GET response`) });
  };
  const cleanup = () => {
    page.off("request", onRequest);
    page.off("response", onResponse);
    page.off("requestfailed", onRequestFailed);
    page.off("close", onClose);
  };
  page.on("request", onRequest);
  page.on("response", onResponse);
  page.on("requestfailed", onRequestFailed);
  page.on("close", onClose);
  return {
    async wait(): Promise<ObservedGet> {
      if (!settled) {
        await new Promise<void>((resolve) => { notify = resolve; });
      }
      const result = outcome;
      if (result === null) throw new Error(`${label}: GET observer settled without an outcome`);
      if (result.ok === false) throw result.error;
      return result.value;
    },
    cancel: cleanup,
  };
}

function getFailureContext(observed: ObservedGet, label: string) {
  const parsed = new URL(observed.response.url());
  return `${label}: GET ${parsed.pathname}${parsed.search} returned ${observed.response.status()} ` +
    `(startedAt=${observed.startedAt ?? "unknown"}, completedAt=${observed.completedAt}, elapsedMs=${observed.elapsedMs ?? "unknown"})`;
}

export type NativeBrowserInput = {
  username: string; password: string; actor_id: string; tenant_id: string; intake_id: string;
  match_case_id: string | null; api_url: string; web_url: string; manager_region_id: string | null; outside_intake_id: string;
  context_property_ids: string[]; append_property_id: string | null; append_receipt_probe: boolean;
  independent_reviewer: { username: string; password: string; actor_id: string } | null;
  url_manual: { original_url: string; fields: { address: string; rent: number; areaPing: number } } | null;
  pure_manual: { source_id: string; fields: { address: string; rent: number; areaPing: number } } | null;
  fresh_urls: { presentation: string; durability: string; duplicate: string; replay: string; keyboard: string; landmarks: string; find_areas?: string };
  find_areas_zone_ids: string[];
  fresh_scope: NativeIntakeScope;
  policy_sources: Record<"SOURCE_BLOCKED" | "POLICY_UNKNOWN", { source_id: string; original_url: string }>
    & Partial<Record<"APPROVED_RETRIEVAL" | "ASSISTED_ENTRY_ONLY" | "AUTH_REQUIRED", { source_id: string; original_url: string }>>;
};

export function nativeBrowserInput(): NativeBrowserInput {
  const path = process.env.ODP_NATIVE_BROWSER_SCENARIO_FILE;
  expect(path, "Original owned native SQL/password-session composition is required").toBeTruthy();
  return JSON.parse(readFileSync(path!, "utf8")) as NativeBrowserInput;
}

// Bind only native cases to the existing production-session composition. The
// same specs also contain POC and retained-PG cases: changing the whole packet's
// baseURL would silently move those consumers to the wrong authentication mode.
// The original helper creates this origin together with its SQL credentials.
export const test = playwrightTest.extend({
  baseURL: async ({ baseURL }, use, info) => {
    await use(info.title.startsWith("canonical native:") || info.title.startsWith("canonical policy:")
      ? nativeBrowserInput().web_url : baseURL);
  },
});

export async function loginNativeSession(page: Page, account: { username: string; password: string; actor_id: string }) {
  await page.goto("/login?returnTo=" + encodeURIComponent("/operator?ws=network&tab=radar"));
  await page.getByLabel("使用者帳號").fill(account.username);
  await page.getByLabel("密碼", { exact: true }).fill(account.password);
  await page.getByRole("button", { name: "登入", exact: true }).click();
  await expect(page).toHaveURL(/\/operator\?/);
  const session = await page.request.get("/auth/session");
  expect(session.status()).toBe(200);
  expect((await session.json()).subject).toBe(account.actor_id);
}

export async function openNativeIntakeList(page: Page) {
  const listing = () => observeGet(page, (request) =>
    new URL(request.url()).pathname === "/api/v1/canonical-intakes", "openNativeIntakeList");
  const pending = listing();
  try {
    await page.getByRole("button", { name: "選取收件／比對案件", exact: true }).click();
    let observed = await pending.wait();
    if (observed.response.status() === 409) {
      // Original visible refresh, not a command retry or suppressed failure.
      await expect(page.getByTestId("canonical-intake-case-picker").getByRole("alert")).toBeVisible();
      const reloaded = listing();
      try {
        await page.getByRole("button", { name: "重新讀取", exact: true }).click();
        observed = await reloaded.wait();
      } finally {
        reloaded.cancel();
      }
    }
    expect(observed.response.status(), `${getFailureContext(observed, "openNativeIntakeList")}\n${await observed.response.text()}`).toBe(200);
  } finally {
    pending.cancel();
  }
}

/** Both original specs submit the actual form, never the retired HTTP producer. */
export async function submitNativeURL(page: Page, input: NativeBrowserInput, url: string, reason: string,
  activation: "click" | "enter" = "click") {
  await expect(page.getByTestId("intake-add-dialog")).toBeVisible();
  await expect(page.getByTestId("intake-submit-button")).toBeDisabled();
  await expect(page.getByRole("combobox", { name: /^正式收件範圍/ })).toHaveValue("");
  await expect(page.getByLabel("送件原因", { exact: true })).toHaveValue("");
  await page.getByTestId("intake-url-input").fill(url);
  await page.getByRole("combobox", { name: /^正式收件範圍/ })
    .selectOption({ label: `沿用收件 ${input.intake_id} 的範圍` });
  await page.getByLabel("送件原因", { exact: true }).fill(reason);
  const posts: string[] = [];
  const observe = (request: import("@playwright/test").Request) => {
    if (request.method() === "POST" && new URL(request.url()).pathname.startsWith("/api/v1/"))
      posts.push(new URL(request.url()).pathname);
  };
  page.on("request", observe);
  try {
    const detail = () => observeGet(page, (request) =>
      new URL(request.url()).pathname.startsWith("/api/v1/canonical-intakes/"), "submitNativeURL.detail");
    const pendingDetail = detail();
    try {
      const [response] = await Promise.all([
        page.waitForResponse((candidate) => candidate.request().method() === "POST"
          && new URL(candidate.url()).pathname === "/api/v1/canonical-intakes"),
        activation === "enter" ? page.getByTestId("intake-url-input").press("Enter")
          : page.getByTestId("intake-submit-button").click(),
      ]);
      expect(response.status(), await response.text()).toBe(201);
      const request = response.request(), headers = await request.allHeaders();
      const body = request.postDataJSON();
      expect(body).toEqual({ intake_method: "URL", original_url: url, scope: input.fresh_scope, reason });
      expect(headers["if-actor-match"]).toBe(input.actor_id);
      expect(headers["if-tenant-match"]).toBe(input.tenant_id);
      expect(headers["if-match"]).toBeUndefined();
      expect(headers["idempotency-key"]).toBeTruthy();
      const receipt = await response.json() as CanonicalIntakeReceipt;
      expect(receipt).toMatchObject({ intake_method: "URL", processing_state: "SUBMITTED", version: 1 });
      await expect(page.getByTestId("intake-detail-id")).toHaveText(receipt.intake_id);
      let detailObserved = await pendingDetail.wait();
      if (detailObserved.response.status() === 409 || detailObserved.response.status() === 503) {
        await expect(page.getByTestId("canonical-intake-case-picker").getByRole("alert")).toBeVisible();
        const reloaded = detail();
        try {
          await page.getByTestId("intake-refresh-button").click();
          detailObserved = await reloaded.wait();
        } finally {
          reloaded.cancel();
        }
      }
      expect(detailObserved.response.status(), `${getFailureContext(detailObserved, "submitNativeURL.detail")}\n${await detailObserved.response.text()}`).toBe(200);
      await expect(page.getByTestId("intake-detail-stage")).toHaveText("已送出");
      const selected = new URL(page.url());
      expect(selected.pathname).toBe(`/intake/${receipt.intake_id}`);
      expect(selected.searchParams.get("intakeKind")).toBe("canonical");
      expect(posts).toEqual(["/api/v1/canonical-intakes"]);
      const command = { receipt, body, key: headers["idempotency-key"] };
      // The owning Python harness independently verifies these actual receipts
      // and one complete SQL graph per accepted key, including replay absence.
      writeFileSync(join(dirname(process.env.ODP_NATIVE_BROWSER_SCENARIO_FILE!),
        `native-url-command-${receipt.intake_id}.json`), JSON.stringify(command), { mode: 0o600 });
      return command;
    } finally {
      pendingDetail.cancel();
    }
  } finally { page.off("request", observe); }
}

export const PG_API = process.env.ODP_SCORE_BROWSER_API_URL ?? "http://127.0.0.1:38299";
export const PG_WEB = process.env.ODP_SCORE_BROWSER_WEB_URL ?? "http://127.0.0.1:38300";
export const PG_CONTROL = process.env.ODP_SCORE_BROWSER_CONTROL_KEY ?? "synthetic-browser-control-20261013-local-only";
const MANAGER_HEADERS = { "x-roles": "expansion_user,site_reviewer", "x-operator-role": "expansion-manager" };

export type PgScenario = {
  scenario_id: string; intake_id: string; listing_id: string | null; original_url: string; tenant_id: string;
  proposer_id: string; reviewer_id: string;
};

export async function openPgScenario(page: Page, options: {
  entry?: "intake" | "radar" | "inbox";
  retainedHistory?: "assisted-entry-only" | "possible-match" | "retrieval-timeout" | "revision" | "auth-required" | "policy-unknown"
    | "linked-retrieval-failure";
} = {}) {
  const api = await playwrightRequest.newContext({ baseURL: PG_API, extraHTTPHeaders: { "x-synthetic-control": PG_CONTROL } });
  const response = await api.post("/_synthetic/scenarios", options.retainedHistory
    ? { data: { retained_history: options.retainedHistory } } : undefined);
  expect(response.status(), await response.text()).toBe(200);
  const scenario = await response.json() as PgScenario;
  await page.setExtraHTTPHeaders({ ...MANAGER_HEADERS, "x-tenant-id": scenario.tenant_id, "x-subject-id": scenario.proposer_id });
  await page.addInitScript(({ tenant, proposer }) => {
    // Initialize this fresh fixture context, but do not overwrite an explicit
    // in-test role switch on reload (governance/read-only and denied roles).
    if (!sessionStorage.getItem("oday.operator.role")) sessionStorage.setItem("oday.operator.role", "expansion-manager");
    if (!localStorage.getItem("oday.operator.role")) localStorage.setItem("oday.operator.role", "expansion-manager");
    if (!sessionStorage.getItem("oday.operator.subject")) sessionStorage.setItem("oday.operator.subject", proposer);
    sessionStorage.setItem("oday.operator.tenant", tenant);
  }, { tenant: scenario.tenant_id, proposer: scenario.proposer_id });
  if (options.entry === "inbox") {
    // The document navigation is not completion of the async inbox read.
    // Bind the actual populated, all-area server page before layout/axe scans.
    const listing = observeGet(page, (request) =>
      new URL(request.url()).pathname === "/api/v1/operator/network-listings/intake"
      && !new URL(request.url()).searchParams.has("selectedHeatZoneId"), "openPgScenario.inbox");
    try {
      await page.goto(`${PG_WEB}/operator?ws=network&tab=radar&heatZoneId=`);
      const observed = await listing.wait();
      expect(observed.response.status(), `${getFailureContext(observed, "openPgScenario.inbox")}\n${await observed.response.text()}`).toBe(200);
      expect((await observed.response.json()).items.map((item: { id: string }) => item.id)).toContain(scenario.intake_id);
    } finally {
      listing.cancel();
    }
    await expect(page.getByTestId(`intake-inbox-row-${scenario.intake_id}`)).toBeVisible({ timeout: 30_000 });
    return { api, scenario };
  }
  if (options.entry === "radar") {
    await openPgRadar(page, scenario);
    const action = page.getByTestId(`listing-navigate-${scenario.listing_id}`);
    await expect(action).toBeEnabled({ timeout: 30_000 });
    await expect(action).toHaveText("查看收件與審查");
    const writes: string[] = [];
    const observe = (request: import("@playwright/test").Request) => {
      if (request.method() !== "GET" && request.url().includes("/api/v1/")) writes.push(request.url());
    };
    page.on("request", observe);
    try {
      await action.click();
      await expect(page.getByTestId("intake-detail-id")).toHaveText(scenario.intake_id, { timeout: 30_000 });
      expect(new URL(page.url()).pathname).toBe(`/intake/${scenario.intake_id}`);
      expect(writes).toEqual([]);
    } finally {
      page.off("request", observe);
    }
  } else {
    // These retained records have no HeatZone. Explicitly open all areas,
    // just as the Inbox entry above does, rather than inheriting HZ-01 and
    // racing an omitted-row/direct-GET remount while testing local validation.
    // The separate omission/503 regression still exercises that real reader.
    const listing = observeGet(page, (request) =>
      new URL(request.url()).pathname === "/api/v1/operator/network-listings/intake"
      && !new URL(request.url()).searchParams.has("selectedHeatZoneId"), "openPgScenario.intake");
    try {
      await page.goto(`${PG_WEB}/intake/${scenario.intake_id}?ws=network&tab=radar&heatZoneId=`);
      const observed = await listing.wait();
      expect(observed.response.status(), `${getFailureContext(observed, "openPgScenario.intake")}\n${await observed.response.text()}`).toBe(200);
      expect((await observed.response.json()).items.map((item: { id: string }) => item.id)).toContain(scenario.intake_id);
    } finally {
      listing.cancel();
    }
  }
  await expect(page.getByTestId("intake-detail-id")).toHaveText(scenario.intake_id, { timeout: 30_000 });
  const retainedStage = { "assisted-entry-only": "待人工補錄", "possible-match": "待人工覆核", "retrieval-timeout": "處理失敗", "revision": "可決策",
    "auth-required": "待人工補錄", "policy-unknown": "已隔離", "linked-retrieval-failure": "處理失敗" };
  await expect(page.getByTestId("intake-detail-stage")).toHaveText(options.retainedHistory
    ? retainedStage[options.retainedHistory] : "可決策");
  return { api, scenario };
}

/**
 * Reload once and return, in the given order, the response to the first GET the
 * new document issued matching each predicate. Callers keep their own status,
 * body and identity assertions.
 */
async function reloadAndObserve(page: Page, matchers: readonly { predicate: (request: Request) => boolean; label: string }[]) {
  // The old document keeps reading until the new one commits, and its response
  // bodies are discarded at that commit. Adopt only a GET issued afterwards.
  const issuedAfterReload = new Set<import("@playwright/test").Request>();
  let answered = false, committed = false;
  const observeResponse = (candidate: import("@playwright/test").Response) => {
    if (candidate.request().isNavigationRequest() && candidate.frame() === page.mainFrame()) answered = true;
  };
  const observeCommit = (frame: import("@playwright/test").Frame) => {
    // Next's same-document URL updates also fire this event before the reload answers.
    if (answered && frame === page.mainFrame()) committed = true;
  };
  const observeRequest = (request: import("@playwright/test").Request) => {
    if (committed) issuedAfterReload.add(request);
  };
  page.on("response", observeResponse);
  page.on("framenavigated", observeCommit);
  page.on("request", observeRequest);
  const observers = matchers.map(({ predicate, label }) => observeGet(page, (request) =>
    issuedAfterReload.has(request) && predicate(request), label));
  try {
    const reads = Promise.all(observers.map((observer) => observer.wait()));
    const [observed] = await Promise.all([reads, page.reload()]);
    return observed;
  } finally {
    for (const observer of observers) observer.cancel();
    page.off("response", observeResponse);
    page.off("framenavigated", observeCommit);
    page.off("request", observeRequest);
  }
}

export async function reloadAndRead(page: Page, paths: readonly string[]) {
  const observed = await reloadAndObserve(page, paths.map((path) => ({
    predicate: (request) => new URL(request.url()).pathname === path,
    label: `reloadAndRead(${path})`,
  })));
  return observed.map((entry) => entry.response);
}

export const pgIntakePath = (scenario: PgScenario) => `/api/v1/operator/network-listings/intake/${scenario.intake_id}`;

/** A document reload is not completion of the original async Intake read. */
export async function reloadPgIntake(page: Page, scenario: PgScenario) {
  const [response] = await reloadAndRead(page, [pgIntakePath(scenario)]);
  expect(response.status(), await response.text()).toBe(200);
  const record = await response.json();
  expect(record.id).toBe(scenario.intake_id);
  return record;
}

type RetryReceipt = { job_id: string | null; stage: string };
/** What PostgreSQL holds for one case: its own retrieval jobs, not the promotion's SiteScore job. */
export type PgRetryEvidence = {
  stage: string; version: number; job_id: string | null;
  jobs: Array<{ job_id: string; status: string; delivery_state: string | null; attempts: number; version: number }>;
  retry_audits: RetryReceipt[]; retry_receipts: Array<RetryReceipt & { version: number }>;
};

export async function readPgRetry(api: APIRequestContext, scenario: PgScenario): Promise<PgRetryEvidence> {
  const response = await api.get(`/_synthetic/evidence/${scenario.scenario_id}`);
  expect(response.status(), await response.text()).toBe(200);
  return (await response.json()).intake_retry;
}

/** The one job of a failed case after exactly one accepted retry; nothing else may have changed. */
export function queuedOnce(failed: PgRetryEvidence): PgRetryEvidence {
  expect(failed).toMatchObject({ stage: "FAILED", retry_audits: [], retry_receipts: [] });
  expect(failed.job_id).toBeTruthy();
  expect(failed.jobs).toHaveLength(1);
  expect(failed.jobs).toEqual([expect.objectContaining({
    job_id: failed.job_id,
    status: "failed",
    delivery_state: "dead_letter",
  })]);
  expect(failed.jobs[0].attempts).toBeGreaterThan(0);
  const receipt = { job_id: failed.job_id, stage: "SUBMITTED" };
  return { stage: "SUBMITTED", version: failed.version + 1, job_id: failed.job_id,
    jobs: [{ job_id: failed.job_id!, status: "queued", delivery_state: null, attempts: 0, version: failed.jobs[0].version + 1 }],
    retry_audits: [receipt], retry_receipts: [{ ...receipt, version: failed.version + 1 }] };
}

/** Send a retry outside the page: the browser's own command again, or a new intent with a new key. */
export async function sendPgRetry(api: APIRequestContext, scenario: PgScenario, key: string) {
  return api.post(`${pgIntakePath(scenario)}/retry`, { data: {}, headers: { ...MANAGER_HEADERS,
    "x-tenant-id": scenario.tenant_id, "x-subject-id": scenario.proposer_id,
    "Idempotency-Key": key, "X-Correlation-Id": randomUUID() } });
}

/** The registered worker takes the queued job itself. Its source gate refuses this synthetic source, so nothing is fetched. */
export async function deliverPgRetry(api: APIRequestContext, scenario: PgScenario, queued: PgRetryEvidence) {
  const drained = await api.post("/_synthetic/worker/drain", { data: { scenario_id: scenario.scenario_id }, timeout: 45_000 });
  expect(drained.status(), await drained.text()).toBe(200);
  const delivered = (await drained.json()).intake_retry as PgRetryEvidence;
  expect(delivered).toMatchObject({ stage: "QUARANTINED", version: queued.version + 1, job_id: queued.job_id,
    retry_audits: queued.retry_audits, retry_receipts: queued.retry_receipts });
  expect(delivered.jobs).toHaveLength(1);
  expect(delivered.jobs).toEqual([expect.objectContaining({
    job_id: queued.job_id,
    status: "succeeded",
    delivery_state: null,
    attempts: 1,
  })]);
  expect(delivered.jobs[0].version).toBeGreaterThan(queued.jobs[0].version);
  return delivered;
}

export type PgInboxPage = { items: Array<{ id: string; stage: string; retryAvailable?: boolean }> };

const isPgInboxRetryRequest = (retryable: "true" | "false") => (request: Request) => {
  const url = new URL(request.url());
  return url.pathname === "/api/v1/operator/network-listings/intake"
    && url.searchParams.get("retryable") === retryable;
};

/** Wait until the inbox has left loading and rendered either its empty state or rows. */
export async function expectPgInboxRendered(page: Page, items: readonly { id: string }[]) {
  await expect(page.getByTestId("intake-inbox-loading")).toHaveCount(0);
  if (items.length === 0) {
    await expect(page.getByTestId("intake-inbox-empty")).toBeVisible();
    await expect(page.getByTestId("intake-table")).toHaveCount(0);
  } else {
    await expect(page.getByTestId("intake-table")).toBeVisible();
    await expect(page.getByTestId(`intake-inbox-row-${items[0].id}`)).toBeVisible();
  }
}

async function readRenderedPgInbox(page: Page, observed: ObservedGet, label: string): Promise<PgInboxPage> {
  expect(observed.response.status(), `${getFailureContext(observed, label)}\n${await observed.response.text()}`).toBe(200);
  const body = await observed.response.json() as PgInboxPage;
  await expectPgInboxRendered(page, body.items);
  return body;
}

/** Pre-register observation of one retryable-filtered inbox GET and its rendered state. */
export function observePgInboxByRetry(page: Page, retryable: "true" | "false", label: string) {
  const pending = observeGet(page, isPgInboxRetryRequest(retryable), label);
  return {
    async waitRendered(): Promise<PgInboxPage> {
      const observed = await pending.wait();
      return readRenderedPgInbox(page, observed, label);
    },
    cancel: pending.cancel,
  };
}

/** Use the inbox's own retry filter and wait for the page of rows it asked for and rendered. */
export async function filterPgInboxByRetry(page: Page, retryable: "true" | "false"): Promise<PgInboxPage> {
  const label = `filterPgInboxByRetry(${retryable})`;
  const pending = observePgInboxByRetry(page, retryable, label);
  try {
    await page.getByTestId("intake-filter-retryable").selectOption(retryable);
    return await pending.waitRendered();
  } finally {
    pending.cancel();
  }
}

/** Reload once while observing the new document's retryable-filtered inbox GET and rendered state. */
export async function reloadPgInboxByRetry(page: Page, retryable: "true" | "false"): Promise<PgInboxPage> {
  const label = `reloadPgInboxByRetry(${retryable})`;
  const [observed] = await reloadAndObserve(page, [{ predicate: isPgInboxRetryRequest(retryable), label }]);
  return readRenderedPgInbox(page, observed, label);
}

/** Enter the actual Radar with a measured, durable listing; no UI route stub. */
export async function openPgRadar(page: Page, scenario: PgScenario) {
  expect(scenario.listing_id, "Radar navigation requires an actually resolved listing").toBeTruthy();
  await page.goto(`${PG_WEB}/operator?ws=network&tab=radar`);
  await expect(page.getByTestId("network-panel-listings")).toBeVisible({ timeout: 30_000 });
  await page.getByTestId("listing-filter-all").click();
  await expect(page.getByTestId(`listing-row-${scenario.listing_id}`)).toBeVisible({ timeout: 30_000 });
}

/** A second durable candidate proves selection is not a first-card fallback. */
export async function createPgNavigationControl(api: import("@playwright/test").APIRequestContext) {
  const seeded = await api.post("/_synthetic/scenarios");
  expect(seeded.status(), await seeded.text()).toBe(200);
  const scenario = await seeded.json() as PgScenario;
  const proposer = { ...MANAGER_HEADERS, "x-tenant-id": scenario.tenant_id, "x-subject-id": scenario.proposer_id };
  const reviewer = { ...MANAGER_HEADERS, "x-tenant-id": scenario.tenant_id, "x-subject-id": scenario.reviewer_id };
  const correlationId = randomUUID();
  const record = await api.get(`/api/v1/intakes/${scenario.intake_id}`, { headers: proposer });
  expect(record.status(), await record.text()).toBe(200);
  const requested = await api.post(`/api/v1/intakes/${scenario.intake_id}/promotion-requests`, {
    headers: { ...proposer, "If-Match": `W/"${(await record.json()).version}"`,
      "Idempotency-Key": `synthetic-nav-request-${scenario.scenario_id}`, "X-Correlation-Id": correlationId },
    data: { target_format_code: "synthetic-navigation-control-format", reason: "Explicit synthetic navigation control; independently measured listing.",
      gate_snapshot_sha256: "a".repeat(64), risk_acknowledged: true },
  });
  expect(requested.status(), await requested.text()).toBe(202);
  const decision = await requested.json();
  const reviewed = await api.post(`/api/v1/promotion-decisions/${decision.promotion_decision_id}/actions/review`, {
    headers: { ...reviewer, "If-Match": `W/"${decision.version}"`,
      "Idempotency-Key": `synthetic-nav-review-${scenario.scenario_id}`, "X-Correlation-Id": correlationId },
    data: { decision: "APPROVE", reason: "Independent synthetic reviewer approves the second navigation control.", risk_acknowledged: true },
  });
  expect(reviewed.status(), await reviewed.text()).toBe(200);
  const receipt = await reviewed.json();
  expect(receipt.status).toBe("SCORE_QUEUED");
  const drained = await api.post("/_synthetic/worker/drain", { data: { scenario_id: scenario.scenario_id }, timeout: 45_000 });
  expect(drained.status(), await drained.text()).toBe(200);
  const evidence = await drained.json();
  expect(evidence.job.status).toBe("SUCCEEDED");
  expect(evidence.promotion.candidate_site_id).toBe(receipt.candidate_site_id);
  expect(evidence.read_model_runtime).toEqual({ scope: "SYNTHETIC_READ_ONLY_NO_PRODUCTION_MODEL", infer_calls: 0 });
  expect(evidence.inferences).toHaveLength(1);
  return { scenario, candidateId: receipt.candidate_site_id as string, evidence };
}
