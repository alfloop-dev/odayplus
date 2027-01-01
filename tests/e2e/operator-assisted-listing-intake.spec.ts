import {
  expect,
  request as playwrightRequest,
  type APIRequestContext,
  type Browser,
  type Page,
  type TestInfo,
} from "@playwright/test";
import { existsSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import type { AssignmentReceipt, InitialAssignmentTargetPage, CanonicalIdentityReceipt, CanonicalIntakeAssistedEntryRequestReceipt, CanonicalIntakeReceipt, MatchCaseReceipt } from "@oday-plus/openapi-client";

import { test, createPgNavigationControl, deliverPgRetry, loginNativeSession, nativeBrowserInput, observeGet, openNativeIntakeList, openPgRadar, openPgScenario, pgIntakePath, PG_WEB, queuedOnce, readPgRetry, reloadAndRead, reloadPgIntake, sendPgRetry, submitNativeURL, type PgScenario } from "./_intakeScorePg";

import {
  acquireOperatorBackendLock,
  releaseOperatorBackendLock,
} from "./_operatorBackendLock";

/**
 * Assisted Listing Intake product gates (ODP-INTAKE-UX-QA-001).
 *
 * Every canonical flow uses the mounted Operator Console and the real FastAPI
 * service. Canonical promotion cases use isolated PostgreSQL, explicit
 * synthetic admission/model inputs, and the actual worker. Source revocation
 * exercises the real admission failure gate. The native reload control drops
 * one actual committed response; it never fabricates a server result.
 */

const API_BASE_URL = process.env.ODP_API_BASE_URL ?? "http://127.0.0.1:8099";
const PG_CASE = /^(canonical (2:|3:|4:|5 and 6:|native:)|retained )/;
// Explicit isolated fixture input; never a production default or catalog entry.
const SYNTHETIC_TARGET_FORMAT = "synthetic-manual-format:Browser/v1";

const MANAGER_HEADERS = {
  "x-roles": "expansion_user,site_reviewer",
  "x-operator-role": "expansion-manager",
  "x-tenant-id": "tenant-a",
};

test.describe.configure({ mode: "serial", timeout: 120_000 });
// The repository-wide Playwright context carries a broad all-product role set.
// Clear it here so these security scenarios exercise the application's active
// Operator role headers instead of accidentally inheriting administrator-like
// access from the test runner.
test.use({ extraHTTPHeaders: {} });

test.beforeAll(async () => {
  await acquireOperatorBackendLock();
});

test.afterAll(() => {
  releaseOperatorBackendLock();
});

async function selectNativeIntake(page: Page, intakeId: string, refresh = false) {
  if (refresh) {
    // The selected durable detail owns its original refresh control. It does
    // not reopen or refresh the inbox after a whole-page reload.
    // The detail read issued on mount (e.g. after a whole-page reload) must
    // settle first: a read still in flight would be superseded and aborted by
    // this refresh, and it is not the refresh's own read. Only the GET issued
    // after that point, by this click, is the refresh evidence; its own
    // response and body must be readable, so any failure fails this check.
    const refreshButton = page.getByTestId("intake-refresh-button");
    await expect(refreshButton).toBeEnabled();
    await expect(page.getByText("正在讀取所選收件與案件…", { exact: true })).toHaveCount(0);
    const issued = page.waitForRequest((request) => request.method() === "GET"
      && new URL(request.url()).pathname === `/api/v1/canonical-intakes/${intakeId}`);
    await refreshButton.click();
    const response = await (await issued).response();
    expect(response, "refresh read received no response").not.toBeNull();
    const body = await response!.text();
    expect(response!.status(), body).toBe(200);
    expect(JSON.parse(body).intake_id).toBe(intakeId);
    return;
  }
  await openNativeIntakeList(page);
  const reading = page.waitForResponse((response) => response.request().method() === "GET"
    && new URL(response.url()).pathname === `/api/v1/canonical-intakes/${intakeId}`);
  await page.getByRole("button", { name: new RegExp(intakeId) }).click();
  const response = await reading;
  // Fail on the actual native read refusal (with its typed detail), rather
  // than timing out looking for a confirmation action that cannot exist.
  expect(response.status(), await response.text()).toBe(200);
  expect((await response.json()).intake_id).toBe(intakeId);
}

// One fault control for the original native command callers. Only the browser
// response is lost: the ordinary BFF/API transaction must first really commit.
async function recoverNativeCommandResponse<R extends { audit_event_id: string; correlation_id?: string }>(page: Page,
  scope: { actor_id: string; tenant_id: string; intake_id: string }, commandPath: string,
  expectedStatus: 200 | 201 | 202, submit: () => Promise<unknown>,
  options: { storageFailure?: boolean; waitForReadyOnConflict?: boolean;
    beforeReload?: (receipt: R, key: string) => Promise<void>; receiptPath?: string; method?: "PUT" } = {}) {
  const method = options.method ?? "POST";
  if (method === "PUT") expect(commandPath).toMatch(/^\/api\/v1\/intakes\/[0-9a-f-]{36}\/assignment$/);
  let recordCommitted!: (result: { receipt: R; capturedKey: string }) => void;
  const committed = new Promise<{ receipt: R; capturedKey: string }>((resolve) => { recordCommitted = resolve; });
  const seenKeys: string[] = [];
  page.on("request", (request) => {
    if (request.method() === method && new URL(request.url()).pathname === commandPath)
      seenKeys.push(request.headers()["idempotency-key"]);
  });
  await page.route("**" + commandPath, async (route) => {
    expect(route.request().method()).toBe(method);
    const headers = route.request().headers();
    const capturedKey = headers["idempotency-key"];
    expect(capturedKey).toBeTruthy();
    expect(headers["if-actor-match"]).toBe(scope.actor_id);
    expect(headers["if-tenant-match"]).toBe(scope.tenant_id);
    const upstream = await route.fetch();
    expect(upstream.status(), await upstream.text()).toBe(expectedStatus);
    const receipt = await upstream.json() as R;
    await route.abort("failed");
    recordCommitted({ receipt, capturedKey });
  }, { times: 1 });
  await submit();
  await expect(page.getByRole("region", { name: "先前收件操作", exact: true }).getByRole("status"))
    .toContainText("原操作結果尚未確認");
  const { receipt, capturedKey } = await committed;
  const postCount = () => seenKeys.filter((key) => key === capturedKey).length;
  const referenceBefore = await page.evaluate(() => Object.entries(sessionStorage)
    .filter(([key]) => key.startsWith("oday.canonicalIntake.receipt.v1:")));
  expect(referenceBefore).toHaveLength(1);
  expect(referenceBefore[0][1]).toContain(capturedKey);
  expect(referenceBefore[0][1]).not.toContain("已核對原始解析欄位");
  // References are a closed contract, never a saved command body or reason.
  expect(JSON.parse(referenceBefore[0][1])).not.toHaveProperty("body");
  expect(JSON.parse(referenceBefore[0][1])).not.toHaveProperty("reason");
  const storageErrors: string[] = [];
  if (options.storageFailure) {
    const storageContext = await page.evaluateHandle(() => ({ storage: window.sessionStorage,
      descriptor: Object.getOwnPropertyDescriptor(window, "sessionStorage") }));
    const recordStorageError = (error: Error) => storageErrors.push(error.name);
    page.on("pageerror", recordStorageError);
    try {
      await page.evaluate(() => { Object.defineProperty(window, "sessionStorage", { configurable: true,
        get() { throw new DOMException("Synthetic accessor denial", "SecurityError"); } }); });
      await page.getByTestId("operator-command-trigger").click();
      await expect(page.getByRole("heading", { name: "瀏覽器無法保存或核對操作狀態" })).toBeVisible();
      await expect(page.getByTestId("operator-data-unavailable")).toHaveAttribute("data-failure-kind", "storage");
      await page.getByRole("button", { name: "重新載入", exact: true }).click();
      expect(postCount()).toBe(1);
      expect(await page.evaluate(({ storage }) => Object.entries(storage)
        .filter(([key]) => key.startsWith("oday.canonicalIntake.receipt.v1:")), storageContext)).toEqual(referenceBefore);
      expect(storageErrors).toEqual([]);
      await page.screenshot({ path: test.info().outputPath("native-storage-unavailable.png"), fullPage: true });
    } finally {
      await page.evaluate(({ descriptor }) => {
        if (descriptor) Object.defineProperty(window, "sessionStorage", descriptor);
        else Reflect.deleteProperty(window, "sessionStorage");
      }, storageContext);
      await storageContext.dispose(); page.off("pageerror", recordStorageError);
    }
    const freshBootstrap = page.waitForResponse((response) => response.request().method() === "GET"
      && new URL(response.url()).pathname === "/api/v1/operator/bootstrap");
    await page.getByRole("button", { name: "重新載入", exact: true }).click();
    expect((await freshBootstrap).status()).toBe(200);
    expect(postCount()).toBe(1);
    expect(await page.evaluate(() => Object.entries(sessionStorage)
      .filter(([key]) => key.startsWith("oday.canonicalIntake.receipt.v1:")))).toEqual(referenceBefore);
  }
  await options.beforeReload?.(receipt, capturedKey);
  const exactPath = options.receiptPath ?? commandPath + "/receipt";
  let [observedReceipt] = await reloadAndRead(page, [exactPath]);
  const initialReceiptStatus = observedReceipt.status();
  if (initialReceiptStatus === 409 && options.waitForReadyOnConflict) {
    expect(await observedReceipt.json()).toEqual({ detail: "CANONICAL_MATCH_CASE_CONCURRENT_CHANGE" });
    await expect(page.getByRole("button", { name: "查詢原操作回執", exact: true })).toBeEnabled();
    await expect(page.getByRole("button", { name: "重試原操作", exact: true })).toHaveCount(0);
    expect(postCount()).toBe(1);
    expect(await page.evaluate(() => Object.entries(sessionStorage)
      .filter(([key]) => key.startsWith("oday.canonicalIntake.receipt.v1:")))).toEqual(referenceBefore);
    expect(observedReceipt.request().headers()["idempotency-key"]).toBe(capturedKey);
    await expect.poll(async () => {
      const fresh = await page.request.get(`/api/v1/canonical-intakes/${scope.intake_id}`);
      expect(fresh.status()).toBe(200);
      return (await fresh.json()).processing_state;
    }, { timeout: 60_000 }).toBe("READY");
    const retried = page.waitForResponse((response) => response.request().method() === "GET"
      && new URL(response.url()).pathname === exactPath);
    await page.getByRole("button", { name: "查詢原操作回執", exact: true }).click();
    observedReceipt = await retried;
  }
  expect(observedReceipt.status(), await observedReceipt.text()).toBe(200);
  expect(await observedReceipt.json()).toMatchObject({ observation: "RECEIPT_COMMITTED",
    original_http_status: expectedStatus, receipt });
  const lookupHeaders = observedReceipt.request().headers();
  expect(lookupHeaders["idempotency-key"]).toBe(capturedKey);
  expect(lookupHeaders["if-actor-match"]).toBe(scope.actor_id);
  expect(lookupHeaders["if-tenant-match"]).toBe(scope.tenant_id);
  expect(observedReceipt.request().postData()).toBeNull();
  const status = page.getByRole("region", { name: "先前收件操作", exact: true }).getByRole("status");
  await expect(status).toContainText("原操作已收到回執");
  await expect(status).toContainText(receipt.audit_event_id);
  if (receipt.correlation_id !== undefined) await expect(status).toContainText(receipt.correlation_id);
  else {
    // AssignmentReceipt has no correlation field; never invent one from the Intake.
    expect(method).toBe("PUT"); await expect(status).toContainText("查詢編號 未提供");
  }
  await expect(page.getByRole("button", { name: "重試原操作", exact: true })).toHaveCount(0);
  expect(seenKeys).toEqual([capturedKey]);
  return { actor_id: scope.actor_id, tenant_id: scope.tenant_id, command_path: commandPath,
    key: capturedKey, receipt, postCount, sentKeys: () => [...seenKeys], whole_page_reload: true, recovered_by_exact_GET: true,
    initial_receipt_status: initialReceiptStatus, manual_read_retry: initialReceiptStatus === 409,
    storage_accessor_denial_gated: Boolean(options.storageFailure), storage_reference_preserved: true,
    storage_denial_uncaught_errors: storageErrors.length,
    same_provider_receipt_before_reload: Boolean(options.beforeReload) };
}

// The same mounted form and case detail, without any URL: an explicit source
// identifier creates the Intake and assisted entry continues that same Intake.
// Its own session context keeps each command's request evidence separate.
async function submitNativeManualIntake(browser: Browser, origin: string, input: ReturnType<typeof nativeBrowserInput>,
  manual: NonNullable<ReturnType<typeof nativeBrowserInput>["pure_manual"]>) {
  const context = await browser.newContext({ baseURL: origin, extraHTTPHeaders: {} });
  try {
    const page = await context.newPage();
    page.setDefaultTimeout(30_000);
    await loginNativeSession(page, input);
    await openNativeIntakeList(page);
    await page.getByRole("button", { name: "建立正式收件（網址或人工）", exact: true }).click();
    const method = page.getByRole("combobox", { name: "進件方式", exact: true });
    await method.selectOption("MANUAL");
    await expect(page.getByTestId("intake-url-input")).toHaveCount(0);
    await expect(page.getByTestId("intake-submit-button")).toBeDisabled();
    await method.focus();
    await page.keyboard.press("Tab");
    await expect(page.getByLabel("人工資料來源識別碼", { exact: true })).toBeFocused();
    await page.keyboard.type(manual.source_id);
    await page.getByRole("combobox", { name: /^正式收件範圍/ })
      .selectOption({ label: "不指定範圍（依目前帳號權限核對）" });
    const reason = "以已核准的無網址人工來源識別碼建立收件，並於同一收件補錄。";
    await page.getByLabel("送件原因", { exact: true }).fill(reason);
    const post = page.waitForRequest((request) => request.method() === "POST"
      && new URL(request.url()).pathname === "/api/v1/canonical-intakes");
    const submitted = await recoverNativeCommandResponse<CanonicalIntakeReceipt>(page, input,
      "/api/v1/canonical-intakes", 201, () => page.getByTestId("intake-submit-button").click(),
      { receiptPath: "/api/v1/canonical-intakes/submissions/receipt" });
    const body = (await post).postDataJSON();
    expect(body).toEqual({ intake_method: "MANUAL", source_id: manual.source_id, reason,
      scope: { brand_id: null, region_id: null, assigned_area_id: null, heat_zone_id: null } });
    expect(submitted.receipt).toMatchObject({ intake_method: "MANUAL", processing_state: "SUBMITTED", version: 1 });
    const intakeId = submitted.receipt.intake_id;
    const references = () => page.evaluate(() => JSON.stringify(Object.entries(sessionStorage)
      .filter(([key]) => key.startsWith("oday.canonicalIntake.receipt.v1:"))));
    expect(await references()).toContain("manual-submission");
    expect(await references()).not.toContain(manual.source_id);
    const awaitState = (state: string) => expect.poll(async () => {
      const actual = await page.request.get(`/api/v1/canonical-intakes/${intakeId}`);
      // The registered worker may commit between the API's fenced reads.
      if (actual.status() === 409) return "CONFLICT";
      expect(actual.status(), await actual.text()).toBe(200);
      return (await actual.json()).processing_state;
    }, { timeout: 60_000 }).toBe(state);
    await awaitState("AWAITING_ASSISTED_ENTRY");
    await page.getByTestId("intake-add-dialog").getByRole("button", { name: "取消", exact: true }).click();
    await expect(page.getByTestId("intake-add-dialog")).toHaveCount(0);
    await page.getByRole("button", { name: new RegExp(intakeId) }).click();
    await expect(page.getByTestId("intake-detail-id")).toHaveText(intakeId);
    await expect(page.getByTestId("intake-detail-stage")).toHaveText("待人工補錄");
    await page.getByTestId("assisted-address").fill(manual.fields.address);
    await page.getByTestId("assisted-rent").fill(String(manual.fields.rent));
    await page.getByTestId("assisted-area").fill(String(manual.fields.areaPing));
    await page.getByLabel("補錄原因", { exact: true }).fill("依合成人工來源資料補錄同一收件，並確認風險聲明。");
    await page.getByTestId("assisted-risk-ack").check();
    const entry = await recoverNativeCommandResponse<CanonicalIntakeAssistedEntryRequestReceipt>(page,
      { ...input, intake_id: intakeId }, `/api/v1/canonical-intakes/${intakeId}/assisted-entry-completions`, 202,
      () => page.getByTestId("assisted-save").click());
    expect(entry.receipt).toMatchObject({ status: "REQUESTED", intake_id: intakeId });
    expect(await references()).not.toContain(manual.fields.address);
    await awaitState("PARSING");
    await selectNativeIntake(page, intakeId, true);
    await expect(page.getByTestId("intake-detail-id")).toHaveText(intakeId);
    await page.screenshot({ path: test.info().outputPath("native-no-url-manual-same-intake.png"), fullPage: true });
    return [
      { ...submitted, variant: "manual-submit" as const, intake_id: intakeId, original_http_status: 201 as const, body },
      { ...entry, variant: "manual-entry" as const, intake_id: intakeId, original_http_status: 202 as const },
    ].map(({ postCount: count, sentKeys, ...proof }) => ({ ...proof, postCount: count(), post_keys_seen: sentKeys() }));
  } finally { await context.close(); }
}

// Both existing selections exercise the same original identity journey. The
// fixed product packet composes it with its submission/replay case instead of
// registering a 131st case; the separate native5 selection keeps its own case.
async function confirmNativePersistedResult({ page, request, browser }: {
  page: Page; request: APIRequestContext; browser: Browser;
}) {
    test.setTimeout(180_000);
    page.setDefaultTimeout(30_000);
    const inputPath = process.env.ODP_NATIVE_BROWSER_SCENARIO_FILE;
    expect(inputPath, "Owned native SQL preconditions are required").toBeTruthy();
    const input = nativeBrowserInput();
    const spoof = { "x-subject-id": input.actor_id, "x-tenant-id": input.tenant_id, "x-roles": "site_reviewer,expansion_user" };
    expect((await request.get(`${input.api_url}/api/v1/canonical-intakes`, { headers: spoof })).status()).toBe(401);
    expect((await request.get("/api/v1/canonical-intakes", { headers: spoof })).status()).toBe(401);
    await loginNativeSession(page, input);
    const bootstrap = await page.request.get("/api/v1/operator/bootstrap");
    expect(bootstrap.status(), await bootstrap.text()).toBe(200);
    if (input.manager_region_id) {
      const outside = await page.request.get(`/api/v1/canonical-intakes/${input.outside_intake_id}`);
      expect(outside.status(), await outside.text()).toBe(403);
      expect((await outside.json()).detail).toBe("SCOPE_DENIED");
      const ownRegion = await page.request.get(`/api/v1/canonical-intakes/${input.intake_id}`);
      expect(ownRegion.status(), await ownRegion.text()).toBe(200);
      expect((await ownRegion.json()).scope.region_id).toBe(input.manager_region_id);
    }
    let confirmationContext: Awaited<ReturnType<typeof browser.newContext>> | undefined;
    try {
    const submissionRecoveries: Array<Awaited<ReturnType<typeof recoverNativeCommandResponse<CanonicalIntakeReceipt | CanonicalIntakeAssistedEntryRequestReceipt>>> & {
      variant: "url-submit" | "manual-entry"; intake_id: string; original_http_status: 201 | 202;
    }> = [];
    const pureManualRecoveries = input.pure_manual
      ? await submitNativeManualIntake(browser, new URL(page.url()).origin, input, input.pure_manual) : [];
    if (input.url_manual) {
      await openNativeIntakeList(page);
      await page.getByRole("button", { name: "建立正式收件（網址或人工）", exact: true }).click();
      await page.getByLabel("物件頁網址", { exact: true }).fill(input.url_manual.original_url);
      await page.getByRole("combobox", { name: /^正式收件範圍/ })
        .selectOption({ label: "不指定範圍（依目前帳號權限核對）" });
      await page.getByLabel("送件原因", { exact: true }).fill("明確送入既有已核准人工補錄來源，核對真實新收件與回執。");
      const submitted = await recoverNativeCommandResponse<CanonicalIntakeReceipt>(page, input,
        "/api/v1/canonical-intakes", 201, () => page.getByTestId("intake-submit-button").click(),
        { receiptPath: "/api/v1/canonical-intakes/submissions/receipt" });
      expect(submitted.receipt.processing_state).toBe("SUBMITTED");
      const newIntakeId = submitted.receipt.intake_id;
      submissionRecoveries.push({ ...submitted, variant: "url-submit", intake_id: newIntakeId, original_http_status: 201 });
      expect(await page.evaluate(() => JSON.stringify(Object.entries(sessionStorage)
        .filter(([key]) => key.startsWith("oday.canonicalIntake.receipt.v1:"))))).not.toContain(input.url_manual.original_url);
      await page.screenshot({ path: test.info().outputPath("native-url-restored-exact-receipt.png"), fullPage: true });
      await expect.poll(async () => {
        const actual = await page.request.get(`/api/v1/canonical-intakes/${newIntakeId}`);
        expect(actual.status(), await actual.text()).toBe(200);
        return (await actual.json()).processing_state;
      }, { timeout: 60_000 }).toBe("AWAITING_ASSISTED_ENTRY");
      // A whole reload recovers only the exact receipt, not the lost form's
      // navigation callback. Dismiss the restored add route with its existing
      // control before selecting the committed Intake behind that modal.
      await page.getByTestId("intake-add-dialog").getByRole("button", { name: "取消", exact: true }).click();
      await expect(page.getByTestId("intake-add-dialog")).toHaveCount(0);
      await page.getByRole("button", { name: new RegExp(newIntakeId) }).click();
      await page.getByTestId("assisted-address").fill(input.url_manual.fields.address);
      await page.getByTestId("assisted-rent").fill(String(input.url_manual.fields.rent));
      await page.getByTestId("assisted-area").fill(String(input.url_manual.fields.areaPing));
      await page.getByLabel("補錄原因", { exact: true }).fill("人工核對隔離測試來源資料，保留原提案欄位與風險聲明。");
      await page.getByTestId("assisted-risk-ack").check();
      const manual = await recoverNativeCommandResponse<CanonicalIntakeAssistedEntryRequestReceipt>(page,
        { ...input, intake_id: newIntakeId }, `/api/v1/canonical-intakes/${newIntakeId}/assisted-entry-completions`, 202,
        () => page.getByTestId("assisted-save").click());
      expect(manual.receipt.status).toBe("REQUESTED");
      expect(manual.receipt.intake_id).toBe(newIntakeId);
      submissionRecoveries.push({ ...manual, variant: "manual-entry", intake_id: newIntakeId, original_http_status: 202 });
      expect(await page.evaluate(() => JSON.stringify(Object.entries(sessionStorage)
        .filter(([key]) => key.startsWith("oday.canonicalIntake.receipt.v1:"))))).not.toContain(input.url_manual.fields.address);
      await page.screenshot({ path: test.info().outputPath("native-manual-restored-exact-receipt.png"), fullPage: true });
      await expect.poll(async () => {
        const actual = await page.request.get(`/api/v1/canonical-intakes/${newIntakeId}`);
        expect(actual.status(), await actual.text()).toBe(200);
        return (await actual.json()).processing_state;
      }, { timeout: 60_000 }).toBe("MATCHING");
      // Keep this exact fresh Intake through the original parser, service
      // matcher, human confirmation and independent executor. The pre-parsed
      // fixture is context only, never a substitute for the new submission.
      let freshCase: { intake_id: string; match_case_id: string; outcome: string } | undefined;
      await expect.poll(async () => {
        const matched = await page.request.get(`/api/v1/intakes/${newIntakeId}/match-case`);
        expect([200, 404], await matched.text()).toContain(matched.status());
        if (matched.status() === 200) freshCase = await matched.json();
        return matched.status();
      }, { timeout: 60_000 }).toBe(200);
      expect(freshCase).toBeDefined();
      expect(freshCase!.intake_id).toBe(newIntakeId);
      expect(freshCase!.outcome).toBe("NEW");
      expect(freshCase!.match_case_id).toMatch(/^[0-9a-f-]{36}$/);
      expect(newIntakeId).not.toBe(input.intake_id);
      input.intake_id = newIntakeId;
      input.match_case_id = freshCase!.match_case_id;
      await page.getByRole("button", { name: "收起原操作回執", exact: true }).click();
      // Material human proposals cannot be confirmed by their own author.
      // Use a genuinely separate SQL manager and password session, retaining
      // the same fresh Intake/case and every original server guard.
      expect(input.independent_reviewer).toBeTruthy();
      expect(input.independent_reviewer!.actor_id).not.toBe(input.actor_id);
      confirmationContext = await browser.newContext({ baseURL: new URL(page.url()).origin, extraHTTPHeaders: {} });
      page = await confirmationContext.newPage();
      await loginNativeSession(page, input.independent_reviewer!);
      input.actor_id = input.independent_reviewer!.actor_id;
      await selectNativeIntake(page, input.intake_id);
    } else await selectNativeIntake(page, input.intake_id);
    const otherRecoveries: Array<Awaited<ReturnType<typeof recoverNativeCommandResponse<MatchCaseReceipt | CanonicalIdentityReceipt>>> & {
      operation: "createCanonicalMatchCase" | "reviewCanonicalIdentity"; resource_id: string; original_http_status: 200 | 201;
      variant: "case-create" | "case-append" | "identity-review";
    }> = [];
    let caseId = input.match_case_id;
    if (caseId === null) {
      expect(input.independent_reviewer).toBeTruthy();
      expect(input.independent_reviewer!.actor_id).not.toBe(input.actor_id);
      await page.getByRole("button", { name: "建立人工覆核案件", exact: true }).click();
      for (const id of input.context_property_ids) {
        const option = page.getByRole("checkbox", { name: new RegExp(id) });
        await expect(option).not.toBeChecked();
        await option.check();
      }
      await page.getByLabel(/人工判斷信心值/).fill("0.75");
      await page.getByLabel("人工關聯依據", { exact: true }).fill("已核對隔離資料庫內兩個正式主體及其實際版本，提交人工關聯依據。");
      await page.getByLabel("建立案件原因", { exact: true }).fill("兩個正式主體需要獨立人員覆核合併計畫。");
      await page.getByRole("checkbox", { name: "我已核對所選正式主體、版本與人工關聯依據" }).check();
      const created = await recoverNativeCommandResponse<MatchCaseReceipt>(page, input,
        `/api/v1/intakes/${input.intake_id}/match-case`, 201,
        () => page.getByRole("button", { name: "建立人工覆核案件", exact: true }).click());
      otherRecoveries.push({ ...created, operation: "createCanonicalMatchCase", resource_id: input.intake_id,
        original_http_status: 201, variant: "case-create" });
      caseId = created.receipt.match_case_id;
      expect(caseId).toMatch(/^[0-9a-f-]{36}$/);
      await expect(page.getByRole("region", { name: "先前收件操作", exact: true })).toContainText(`比對案件 ${caseId}`);
      await selectNativeIntake(page, input.intake_id, true);
      const originalCaseResponse = await page.request.get(`/api/v1/intakes/${input.intake_id}/match-case`);
      expect(originalCaseResponse.status(), await originalCaseResponse.text()).toBe(200);
      const originalCase = await originalCaseResponse.json();
      expect(input.append_property_id).toBeTruthy();
      await page.getByRole("button", { name: "追加人工覆核關聯", exact: true }).click();
      await page.getByRole("checkbox", { name: new RegExp(input.append_property_id!) }).check();
      for (const id of input.context_property_ids) {
        await expect(page.getByRole("checkbox", { name: new RegExp(id) })).toHaveCount(0);
      }
      await page.getByLabel(/人工判斷信心值/).fill("0.3750");
      await page.getByLabel("人工關聯依據", { exact: true }).fill("已核對額外正式主體及其實際版本，保留原始候選與信心值，追加人工關聯供獨立覆核。");
      await page.getByLabel("追加關聯原因", { exact: true }).fill("補充這個實際主體的人工覆核關聯，不更動原比對證據。");
      await page.getByRole("checkbox", { name: "我已核對所選正式主體、版本與人工關聯依據" }).check();
      await page.screenshot({ path: test.info().outputPath("native-manual-context.png"), fullPage: true });
      const viewport = page.viewportSize()!;
      await page.setViewportSize({ width: 390, height: 900 });
      await page.screenshot({ path: test.info().outputPath("native-manual-context-390.png"), fullPage: true });
      await page.setViewportSize(viewport);
      const appended = await recoverNativeCommandResponse<MatchCaseReceipt>(page, input,
        `/api/v1/intakes/${input.intake_id}/match-case`, 201,
        () => page.getByRole("button", { name: "提交人工關聯", exact: true }).click(),
        { beforeReload: input.append_receipt_probe ? async (receipt, key) => {
          // Preserve the original success-path stale-view guard: the visible
          // read-only probe first confirms the real committed append receipt.
          const observed = page.waitForResponse((response) => response.request().method() === "GET"
            && new URL(response.url()).pathname === `/api/v1/intakes/${input.intake_id}/match-case/receipt`);
          await page.getByRole("button", { name: "查詢原操作回執", exact: true }).click();
          const response = await observed;
          expect(response.status(), await response.text()).toBe(200);
          expect(response.request().headers()["idempotency-key"]).toBe(key);
          expect(await response.json()).toMatchObject({ observation: "RECEIPT_COMMITTED", original_http_status: 201, receipt });
          await expect(page.getByText(new RegExp(`已追加人工關聯至案件 ${caseId}`))).toBeVisible();
          await expect(page.getByRole("button", { name: "提出合併／拆分計畫", exact: true })).toHaveCount(0);
        } : undefined });
      otherRecoveries.push({ ...appended, operation: "createCanonicalMatchCase", resource_id: input.intake_id,
        original_http_status: 201, variant: "case-append" });
      const appendReceipt = appended.receipt;
      expect(appendReceipt.match_case_id).toBe(caseId);
      expect(appendReceipt.version).toBe(originalCase.version + 1);
      expect(appendReceipt.intake_version).toBe(originalCase.intake_version);
      await expect(page.getByText(/原操作已收到回執/)).toBeVisible();
      const updatedCaseResponse = await page.request.get(`/api/v1/intakes/${input.intake_id}/match-case`);
      expect(updatedCaseResponse.status(), await updatedCaseResponse.text()).toBe(200);
      const updatedCase = await updatedCaseResponse.json();
      expect(updatedCase.match_case_id).toBe(originalCase.match_case_id);
      expect(updatedCase.outcome).toBe(originalCase.outcome);
      expect(updatedCase.candidates.slice(0, originalCase.candidates.length)).toEqual(originalCase.candidates);
      expect(updatedCase.candidates.at(-1)).toMatchObject({ property_id: input.append_property_id,
        manual_context_version: appendReceipt.version });
      expect(Number(updatedCase.candidates.at(-1).confidence)).toBe(0.375);
      await selectNativeIntake(page, input.intake_id, true);
      await expect(page.getByText(`追加人工關聯 · 案件版本 ${appendReceipt.version}`, { exact: true })).toBeVisible();
      const graphContext = page.waitForResponse((candidate) => candidate.request().method() === "GET"
        && new URL(candidate.url()).pathname === `/api/v1/match-cases/${caseId}/identity-context`);
      await page.getByRole("button", { name: "提出合併／拆分計畫", exact: true }).click();
      const graphResponse = await graphContext;
      expect(graphResponse.status(), await graphResponse.text()).toBe(200);
      await page.getByLabel("身分計畫類型").selectOption("MERGE");
      await page.getByLabel("合併目標主體").selectOption(input.context_property_ids[1]);
      await page.getByRole("checkbox", { name: new RegExp(`來源 ${input.context_property_ids[0]}`) }).check();
      await page.getByLabel(/決策／覆核原因/).fill("已核對兩個正式主體、物件及來源關聯的現況，提案合併並交另一位人員獨立覆核。");
      await page.getByRole("checkbox", { name: /我已閱讀上述影響/ }).check();
      const proposed = page.waitForResponse((candidate) => candidate.request().method() === "POST"
        && new URL(candidate.url()).pathname === `/api/v1/match-cases/${caseId}/identity-decisions`);
      await page.getByRole("button", { name: "提交合併提案", exact: true }).click();
      const proposalResponse = await proposed;
      expect(proposalResponse.status(), await proposalResponse.text()).toBe(201);
      const proposal = await proposalResponse.json();
      expect(proposal.status).toBe("PENDING_REVIEW");
      const reviewerContext = await browser.newContext({ baseURL: new URL(page.url()).origin, extraHTTPHeaders: {} });
      try {
        const reviewerPage = await reviewerContext.newPage();
        await loginNativeSession(reviewerPage, input.independent_reviewer!);
        await selectNativeIntake(reviewerPage, input.intake_id);
        await reviewerPage.getByRole("button", { name: `檢視決策 ${proposal.decision_id}`, exact: true }).click();
        await reviewerPage.getByLabel("覆核結果").selectOption("APPROVE");
        await reviewerPage.getByLabel(/決策／覆核原因/).fill("由獨立登入的人員核對已記錄的合併計畫、實際主體與版本，核准交既有執行器處理。");
        await reviewerPage.getByRole("checkbox", { name: /我已閱讀上述影響/ }).check();
        const reviewed = await recoverNativeCommandResponse<CanonicalIdentityReceipt>(reviewerPage,
          { ...input, actor_id: input.independent_reviewer!.actor_id },
          `/api/v1/canonical-identity-decisions/${proposal.decision_id}/actions/review`, 200,
          () => reviewerPage.getByRole("button", { name: "確認核准", exact: true }).click());
        otherRecoveries.push({ ...reviewed, operation: "reviewCanonicalIdentity", resource_id: proposal.decision_id,
          original_http_status: 200, variant: "identity-review" });
        await expect.poll(async () => {
          const actual = await reviewerPage.request.get(`/api/v1/canonical-identity-decisions/${proposal.decision_id}`);
          expect(actual.status(), await actual.text()).toBe(200);
          const decision = await actual.json();
          return [decision.status, decision.job_status];
        }, { timeout: 60_000 }).toEqual(["EXECUTED", "SUCCEEDED"]);
      } finally {
        await reviewerContext.close();
      }
      // MERGE changes the graph only. Refresh the original session before the
      // original confirmation command applies parser fields and reaches READY.
      await selectNativeIntake(page, input.intake_id, true);
    }
    const observed = page.waitForResponse((candidate) => candidate.request().method() === "GET"
      && new URL(candidate.url()).pathname === `/api/v1/match-cases/${caseId}/identity-context`);
    await page.getByRole("button", { name: input.match_case_id === null ? "繼續確認原收件" : "檢視確認資料", exact: true }).click();
    const planning = await observed;
    expect(planning.status(), await planning.text()).toBe(200);
    await expect(page.getByRole("table", { name: "本次確認的補錄欄位" })).toBeVisible();
    await page.getByLabel("確認方式").selectOption("CREATE");
    await page.getByLabel(/決策／覆核原因/).fill("已核對原始解析欄位與實際案件，確認這筆隔離測試收件為新物件。");
    await page.getByRole("checkbox", { name: /我已閱讀上述影響/ }).check();
    const commandPath = `/api/v1/match-cases/${caseId}/identity-decisions`;
    const confirmed = await recoverNativeCommandResponse<CanonicalIdentityReceipt>(page, input, commandPath, 201,
      () => page.getByRole("button", { name: "確認為新物件", exact: true }).click(),
      { storageFailure: true, waitForReadyOnConflict: true });
    const { receipt, key: capturedKey, postCount } = confirmed;
    expect(receipt.job_status).toBe("QUEUED");
    await page.screenshot({ path: test.info().outputPath("native-restored-exact-receipt.png"), fullPage: true });
    await expect.poll(async () => {
      const fresh = await page.request.get(`/api/v1/canonical-intakes/${input.intake_id}`);
      expect(fresh.status()).toBe(200);
      return (await fresh.json()).processing_state;
    }, { timeout: 60_000 }).toBe("READY");
    await selectNativeIntake(page, input.intake_id, true);
    const persisted = page.getByRole("region", { name: "已落庫物件" });
    await expect(persisted).toBeVisible();
    const fresh = await page.request.get(`/api/v1/canonical-intakes/${input.intake_id}`);
    const actual = (await fresh.json()).resolution;
    expect(actual.listing_id).toMatch(/^[0-9a-f-]{36}$/);
    expect(actual.current_revision_id).toMatch(/^[0-9a-f-]{36}$/);
    await expect(persisted).toContainText(actual.listing_id);
    await expect(persisted).toContainText(actual.current_revision_id);
    await expect(persisted).toContainText(actual.effective_property_id);
    const savedFields = page.getByRole("table", { name: "已落庫欄位" });
    await expect(savedFields).toBeVisible();
    expect(actual.fields.length).toBeGreaterThan(0);
    for (const field of actual.fields) {
      expect(field.masked).toBe(false);
      expect(field.classification).toBe("INTERNAL");
      const savedRow = savedFields.getByRole("rowheader", { name: field.field_path, exact: true }).locator("..");
      await expect(savedRow).toContainText(String(field.effective));
    }
    await page.screenshot({ path: test.info().outputPath("native-persisted-result.png"), fullPage: true });
    for (const width of [768, 390]) {
      await page.setViewportSize({ width, height: 900 });
      await expect(savedFields).toBeVisible();
      await page.screenshot({ path: test.info().outputPath(`native-persisted-result-${width}.png`), fullPage: true });
    }
    // Sample through the final real READY/detail/viewport rendering, so a late
    // remount cannot send another command after the evidence was captured.
    expect(confirmed.sentKeys()).toEqual([capturedKey]);
    for (const recovery of otherRecoveries) {
      const expectedKeys = recovery.variant === "case-create"
        ? [recovery.key, otherRecoveries.find((entry) => entry.variant === "case-append")!.key] : [recovery.key];
      expect(recovery.sentKeys()).toEqual(expectedKeys);
      expect(recovery.postCount()).toBe(1);
    }
    for (const recovery of submissionRecoveries) {
      expect(recovery.sentKeys()).toEqual([recovery.key]);
      expect(recovery.postCount()).toBe(1);
    }
    writeFileSync(join(dirname(inputPath!), "native-receipt-reload.json"), JSON.stringify({
      actor_id: input.actor_id, tenant_id: input.tenant_id, match_case_id: caseId,
      ...confirmed, key: capturedKey, receipt, postCount: postCount(),
      post_keys_seen: confirmed.sentKeys(), storage_recovery_POSTs: postCount() - 1,
      other_command_recoveries: otherRecoveries.map(({ postCount: count, sentKeys, ...proof }) => ({
        ...proof, postCount: count(), post_keys_seen: sentKeys(),
      })),
      submission_command_recoveries: submissionRecoveries.map(({ postCount: count, sentKeys, ...proof }) => ({
        ...proof, postCount: count(), post_keys_seen: sentKeys(),
      })),
      pure_manual_command_recoveries: pureManualRecoveries,
    }), { mode: 0o600 });
    } finally {
      await confirmationContext?.close();
    }
}

if (process.env.ODP_NATIVE_BROWSER_SCENARIO_FILE && process.env.ODP_OPERATOR_PRODUCT_GATE !== "1") {
  test("canonical native: real password session confirms original parser fields and reads persisted result",
    confirmNativePersistedResult);
}

test.beforeEach(async ({}, info) => {
  // These positive cases have a separate physical PostgreSQL composition.
  // A missing fixture is a failure, never a skip or expected 503 substitute.
  if (PG_CASE.test(info.title)) return;
  const api = await playwrightRequest.newContext({
    baseURL: API_BASE_URL,
    extraHTTPHeaders: {
      ...MANAGER_HEADERS,
      "x-subject-id": "qa-reset-manager",
    },
  });
  const reset = await api.post("/api/v1/operator/network-listings/reset");
  expect(reset.status()).toBe(200);
  await api.dispose();
});

async function setOperatorSession(
  page: Page,
  role = "expansion-manager",
  subject = "qa-expansion-manager",
  tenant = "tenant-a",
) {
  await page.evaluate(
    ({ roleId, subjectId, tenantId }) => {
      window.sessionStorage.setItem("oday.operator.role", roleId);
      window.localStorage.setItem("oday.operator.role", roleId);
      window.sessionStorage.setItem("oday.operator.subject", subjectId);
      window.sessionStorage.setItem("oday.operator.tenant", tenantId);
    },
    { roleId: role, subjectId: subject, tenantId: tenant },
  );
}

async function requestPromotion(page: Page) {
  await expect(page.getByTestId("promotion-request-form")).toBeVisible({
    timeout: 15_000,
  });
  await expect(page.getByTestId("promotion-target-format")).toHaveValue("");
  await page.getByTestId("promotion-target-format").fill(SYNTHETIC_TARGET_FORMAT);
  await page
    .getByTestId("promotion-request-reason")
    .fill("商圈缺口、租金與坪效門檻已核對，提出 Candidate Site 晉升申請。");
  await page.getByTestId("promotion-request-ack").check();
  const [request, response] = await Promise.all([
    page.waitForRequest((candidate) =>
      candidate.url().includes("/promotion-requests"),
    ),
    page.waitForResponse((candidate) =>
      candidate.url().includes("/promotion-requests"),
    ),
    page.getByTestId("promotion-request-submit").click(),
  ]);
  const headers = await request.allHeaders();
  expect(request.postDataJSON().target_format_code).toBe(SYNTHETIC_TARGET_FORMAT);
  expect(headers["x-operator-role"]).toBe("expansion-manager");
  expect(headers["x-roles"]?.split(",").sort()).toEqual(
    ["expansion_user", "site_reviewer"].sort(),
  );
  expect(
    response.status(),
    `promotion request failed: ${await response.text()}`,
  ).toBe(202);
  expect((await response.json()).target_format_code).toBe(SYNTHETIC_TARGET_FORMAT);
  await expect(page.getByTestId("promotion-receipt")).toBeVisible({
    timeout: 15_000,
  });
  await expect(page.getByTestId("promotion-receipt-status")).toContainText(
    "PENDING_REVIEW",
  );
  await expect(page.getByTestId("promotion-receipt")).toContainText(SYNTHETIC_TARGET_FORMAT);
  return {
    decisionId:
      (await page.getByTestId("promotion-decision-id").textContent())?.trim() ??
      "",
    etag:
      (await page.getByTestId("promotion-version").textContent())?.trim() ?? "",
  };
}

async function reopenIntakeAs(
  page: Page,
  intakeId: string,
  subject: string,
  role = "expansion-manager",
  tenant = "tenant-a",
) {
  if (tenant !== "tenant-a") await page.setExtraHTTPHeaders({ ...MANAGER_HEADERS, "x-tenant-id": tenant, "x-subject-id": subject });
  await setOperatorSession(page, role, subject, tenant);
  await page.reload();
  // Package 10: while the durable URL context (selected + dialog) is active,
  // the intake detail owns the whole workspace surface and no Network tab
  // strip precedes it. Only when the URL carries no durable detail context may
  // the reviewer navigate through the Listing Radar tab and the inbox row.
  const detailDialog = page.getByTestId("intake-detail-dialog");
  // Mirror of isNetworkIntakeDetailRoute (NetworkFindAreasWorkspace).
  const url = new URL(page.url());
  const detailOwnsSurface =
    /^\/intake\/[^/]+$/.test(url.pathname) ||
    (Boolean(url.searchParams.get("selected")) &&
      ["detail", "fix", "decide", "assignmentSla"].includes(
        url.searchParams.get("dialog") ?? "",
      ));
  if (!detailOwnsSurface) {
    await page.getByTestId("network-tab-1").click();
    await expect(page.getByTestId("intake-inbox-view")).toBeVisible({
      timeout: 15_000,
    });
    await page.getByTestId(`intake-inbox-row-${intakeId}`).click();
  }
  await expect(detailDialog).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId("intake-detail-id")).toHaveText(intakeId);
}

test("canonical native: 1 exact submission replay keeps one durable Intake without retrieval", async ({ page, browser }) => {
  const input = nativeBrowserInput();
  await loginNativeSession(page, input);
  await openNativeIntakeList(page);
  await page.getByRole("button", { name: "建立正式收件（網址或人工）", exact: true }).click();
  const command = await submitNativeURL(page, input, input.fresh_urls.replay,
    "明確核對同一正式送件識別的合法重播，不能以相同網址猜測回執。");
  const replay = await page.request.post("/api/v1/canonical-intakes", {
    headers: { "Idempotency-Key": command.key, "If-Actor-Match": input.actor_id, "If-Tenant-Match": input.tenant_id },
    data: command.body,
  });
  expect(replay.status(), await replay.text()).toBe(201);
  expect(replay.headers()["idempotency-replayed"]).toBe("true");
  expect(await replay.json()).toEqual(command.receipt);
  const conflict = await page.request.post("/api/v1/canonical-intakes", {
    headers: { "Idempotency-Key": command.key, "If-Actor-Match": input.actor_id, "If-Tenant-Match": input.tenant_id },
    data: { ...command.body, reason: "Different explicit intent cannot borrow the accepted key" },
  });
  expect(conflict.status(), await conflict.text()).toBe(409);
  await page.reload();
  await expect(page.getByTestId("intake-detail-id")).toHaveText(command.receipt.intake_id);
  await expect(page.getByTestId("intake-detail-stage")).toHaveText("已送出");
  // The original V1 SLA controls on this fresh native SQL workflow, through the
  // real session, account-bound command owner and actual SQL registry policy.
  const summary = page.getByTestId("assignment-sla-summary");
  await expect(summary.getByTestId("asg-sla-status")).toContainText("正常 (On Track)");
  await expect(summary.getByTestId("asg-btn-claim")).toHaveCount(0);
  await summary.getByTestId("asg-btn-pause").click();
  const resumeAt = new Date(Date.now() + 26 * 3_600_000);
  const local = new Date(resumeAt.getTime() - resumeAt.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
  await page.getByTestId("native-pause-reason").fill("Synthetic approved hold");
  await page.getByTestId("native-pause-resume-at").fill(local);
  const slaAction = (action: string) => (response: { url(): string; request(): { method(): string } }) =>
    /\/api\/v1\/sla-instances\/[0-9a-f-]{36}\/actions\//.test(new URL(response.url()).pathname)
    && new URL(response.url()).pathname.endsWith("/" + action) && response.request().method() === "POST";
  const [paused] = await Promise.all([page.waitForResponse(slaAction("pause")), page.getByTestId("native-pause-submit").click()]);
  expect(paused.status(), await paused.text()).toBe(200);
  const pauseKey = paused.request().headers()["idempotency-key"];
  expect(pauseKey).toMatch(/^canonical-workflow:/);
  await expect(page.getByTestId("native-workflow-receipt")).toContainText("PAUSED");
  await page.getByRole("button", { name: "重新讀取指派與 SLA" }).click();
  await expect(summary.getByTestId("asg-sla-status")).toContainText("已暫停 (Paused)");
  const [resumed] = await Promise.all([page.waitForResponse(slaAction("resume")), summary.getByTestId("asg-btn-resume").click()]);
  expect(resumed.status(), await resumed.text()).toBe(200);
  expect(resumed.request().headers()["idempotency-key"]).not.toBe(pauseKey);
  await expect(page.getByTestId("native-workflow-receipt")).not.toContainText("PAUSED");
  await page.reload();
  await expect(page.getByTestId("intake-detail-id")).toHaveText(command.receipt.intake_id);
  await expect(summary.getByTestId("asg-sla-status")).not.toContainText("已暫停");
  const observed = await page.request.get(new URL(paused.url()).pathname + "/receipt", {
    headers: { "Idempotency-Key": pauseKey, "If-Actor-Match": input.actor_id, "If-Tenant-Match": input.tenant_id } });
  expect(observed.status(), await observed.text()).toBe(200);
  expect((await observed.json()).receipt).toEqual(await paused.json());
  // The same newly created ownerless native workflow now gets its FIRST owner
  // through the actual inline directory/form. No HTTP preassignment or legacy
  // transfer dialog may substitute this journey.
  const intakeId = command.receipt.intake_id;
  const beforeResponse = await page.request.get(`/api/v1/canonical-intakes/${intakeId}`);
  expect(beforeResponse.status(), await beforeResponse.text()).toBe(200);
  const before = await beforeResponse.json();
  expect(before.workflow).toMatchObject({ assignment_status: "UNASSIGNED", owner_subject_id: null, owner_role: null });
  expect(new Set([intakeId, before.workflow.assignment_id, before.workflow.sla_instance_id]).size).toBe(3);
  const directoryResponse = page.waitForResponse((response) => response.request().method() === "GET"
    && new URL(response.url()).pathname === `/api/v1/intakes/${intakeId}/assignment/targets`);
  await summary.getByTestId("asg-btn-assign").click();
  const directory = await directoryResponse;
  expect(directory.status(), await directory.text()).toBe(200);
  const targets = await directory.json() as InitialAssignmentTargetPage;
  expect(targets).toMatchObject({ intake_id: intakeId, intake_version: before.version,
    assignment_id: before.workflow.assignment_id, assignment_version: before.workflow.assignment_version, due_at: before.workflow.due_at });
  expect(input.independent_reviewer).toBeTruthy();
  const assignee = input.independent_reviewer!;
  expect(assignee.actor_id).not.toBe(input.actor_id);
  const target = targets.items.find((item) => item.subject_id === assignee.actor_id && item.owner_role === "site-reviewer");
  expect(target, "Actual scoped SQL Registry must return the independently authenticated recipient").toBeDefined();
  await expect(page.getByTestId("native-assign-submit")).toBeDisabled();
  await page.getByTestId("native-assign-target").selectOption(JSON.stringify([target!.subject_id, target!.owner_role]));
  await expect(page.getByTestId("native-assign-submit")).toBeDisabled();
  const initialReason = "明確指派給另一位已核對範圍與角色的處理人員，沿用已記錄的政策期限。";
  await page.getByTestId("native-assign-reason").fill(initialReason);
  const revocations: { kind: string; key: string; status: number; directory_rechecked: boolean; workflow_unchanged: boolean }[] = [];
  const controlDirectory = dirname(process.env.ODP_NATIVE_BROWSER_SCENARIO_FILE!);
  const controlAssignmentRole = async (phase: string) => {
    const request = join(controlDirectory, "native-assignment-control.json");
    writeFileSync(request + ".tmp", JSON.stringify(phase)); renameSync(request + ".tmp", request);
    const ack = join(controlDirectory, "native-assignment-control-ack.json");
    await expect.poll(() => existsSync(ack) ? JSON.parse(readFileSync(ack, "utf8")) : null).toBe(phase);
  };
  for (const kind of ["target", "actor"] as const) {
    // The original form still holds the observed recipient and real versions.
    // Revoke only after the bound browser transport has dispatched its PUT, so
    // this proves the API's current SQL check, not merely a hidden UI action.
    let directoryRechecked = false;
    await page.route(`**/api/v1/intakes/${intakeId}/assignment`, async (route) => {
      expect(route.request().method()).toBe("PUT");
      await controlAssignmentRole(kind + "-revoked");
      const currentDirectory = await page.request.get(`/api/v1/intakes/${intakeId}/assignment/targets`);
      if (kind === "actor") expect(currentDirectory.status(), await currentDirectory.text()).toBe(403);
      else {
        expect(currentDirectory.status(), await currentDirectory.text()).toBe(200);
        const current = await currentDirectory.json() as InitialAssignmentTargetPage;
        expect(current.items.some((item) => item.subject_id === target!.subject_id && item.owner_role === target!.owner_role)).toBe(false);
      }
      directoryRechecked = true;
      await route.continue();
    });
    let deniedKey = "";
    let deniedStatus = 0;
    try {
      const [denied] = await Promise.all([page.waitForResponse((response) => response.request().method() === "PUT"
        && new URL(response.url()).pathname === `/api/v1/intakes/${intakeId}/assignment`),
      page.getByTestId("native-assign-submit").click()]);
      deniedKey = denied.request().headers()["idempotency-key"]; deniedStatus = denied.status();
      expect(deniedStatus, await denied.text()).toBe(403);
      expect(denied.request().headers()["if-match"]).toBe(`W/"${targets.intake_version}"`);
      await expect(page.getByTestId("native-assign-submit")).toBeEnabled();
      await expect(page.getByTestId("native-workflow-receipt")).toHaveCount(0);
    } finally {
      await page.unroute(`**/api/v1/intakes/${intakeId}/assignment`);
      await controlAssignmentRole(kind + "-restored");
    }
    const unchanged = await page.request.get(`/api/v1/canonical-intakes/${intakeId}`);
    expect(unchanged.status(), await unchanged.text()).toBe(200);
    const current = await unchanged.json();
    expect(current.version).toBe(before.version); expect(current.workflow).toEqual(before.workflow);
    revocations.push({ kind, key: deniedKey, status: deniedStatus, directory_rechecked: directoryRechecked, workflow_unchanged: true });
    // Explicit rejection clears no successful receipt and permits another
    // human attempt, unlike the uncertain lost-response control below.
    await expect(page.getByTestId("native-assign-reason")).toHaveValue(initialReason);
  }
  expect(new Set(revocations.map((entry) => entry.key)).size).toBe(2);
  const initialPut = page.waitForRequest((request) => request.method() === "PUT"
    && new URL(request.url()).pathname === `/api/v1/intakes/${intakeId}/assignment`);
  const assigned = await recoverNativeCommandResponse<AssignmentReceipt>(page,
    { ...input, intake_id: intakeId }, `/api/v1/intakes/${intakeId}/assignment`, 200,
    () => page.getByTestId("native-assign-submit").click(), { method: "PUT", beforeReload: async (receipt, key) => {
      expect(receipt).toMatchObject({ assignment_id: targets.assignment_id, status: "ASSIGNED",
        owner_subject_id: target!.subject_id, version: targets.assignment_version + 1 });
      const references = await page.evaluate(() => Object.entries(sessionStorage)
        .filter(([name]) => name.startsWith("oday.canonicalIntake.receipt.v1:")));
      expect(references).toHaveLength(1);
      expect(JSON.parse(references[0][1])).toEqual({ kind: "workflow", action: "assign", key, resourceId: intakeId,
        expectedVersion: targets.intake_version, assignmentId: targets.assignment_id, assignmentVersion: targets.assignment_version });
      expect(references[0][1]).not.toContain(initialReason); expect(references[0][1]).not.toContain(target!.subject_id);
    } });
  const put = await initialPut;
  expect(put.headers()["if-match"]).toBe(`W/"${targets.intake_version}"`);
  expect(put.postDataJSON()).toEqual({ owner_subject_id: target!.subject_id, owner_role: target!.owner_role,
    due_at: targets.due_at, reason: initialReason });
  const afterResponse = await page.request.get(`/api/v1/canonical-intakes/${intakeId}`);
  expect(afterResponse.status(), await afterResponse.text()).toBe(200);
  const after = await afterResponse.json();
  expect(after.version).toBe(before.version);
  expect(after.workflow).toMatchObject({ assignment_id: targets.assignment_id, assignment_version: assigned.receipt.version,
    assignment_status: "ASSIGNED", owner_subject_id: target!.subject_id });
  const deniedClaim = await page.request.post(`/api/v1/assignments/${targets.assignment_id}/actions/claim`, {
    headers: { "Idempotency-Key": `synthetic-non-assignee:${crypto.randomUUID()}`, "If-Match": `W/"${assigned.receipt.version}"` },
    data: { reason: "A manager cannot claim another assignee's work" } });
  expect(deniedClaim.status(), await deniedClaim.text()).toBe(403);
  const assigneeContext = await browser.newContext({ baseURL: new URL(page.url()).origin, extraHTTPHeaders: {} });
  let claimReceipt!: AssignmentReceipt;
  let claimKey!: string;
  try {
    const assigneePage = await assigneeContext.newPage();
    await loginNativeSession(assigneePage, assignee);
    await selectNativeIntake(assigneePage, intakeId);
    await expect(assigneePage.getByTestId("asg-btn-assign")).toHaveCount(0);
    const [claimed] = await Promise.all([assigneePage.waitForResponse((response) => response.request().method() === "POST"
      && new URL(response.url()).pathname === `/api/v1/assignments/${targets.assignment_id}/actions/claim`),
    assigneePage.getByTestId("asg-btn-claim").click()]);
    expect(claimed.status(), await claimed.text()).toBe(200);
    claimKey = claimed.request().headers()["idempotency-key"];
    expect(claimed.request().headers()["if-match"]).toBe(`W/"${assigned.receipt.version}"`);
    expect(claimed.request().headers()["if-actor-match"]).toBe(assignee.actor_id);
    claimReceipt = await claimed.json() as AssignmentReceipt;
    expect(claimReceipt).toMatchObject({ assignment_id: targets.assignment_id, owner_subject_id: assignee.actor_id,
      status: "CLAIMED", version: assigned.receipt.version + 1 });
    await assigneePage.reload();
    await expect(assigneePage.getByTestId("assignment-sla-summary")).toContainText("CLAIMED");
  } finally { await assigneeContext.close(); }
  // Reopen through the original inbox, not the pre-command form or an inferred
  // optimistic state; both real sessions must observe the persisted claim.
  await page.getByTestId("intake-return-button").click();
  await page.getByRole("button", { name: new RegExp(intakeId) }).click();
  await expect(summary).toContainText("CLAIMED");
  writeFileSync(join(dirname(process.env.ODP_NATIVE_BROWSER_SCENARIO_FILE!), "native-initial-assignment.json"), JSON.stringify({
    intake_id: intakeId, actor_id: input.actor_id, assignee_id: assignee.actor_id, tenant_id: input.tenant_id,
    initial: { intake_version: targets.intake_version, assignment_id: targets.assignment_id,
      assignment_version: targets.assignment_version, due_at: targets.due_at },
    owner_role: target!.owner_role, assign_key: assigned.key, assigned: assigned.receipt, claim_key: claimKey, claimed: claimReceipt,
    revocations,
    whole_page_reload: assigned.whole_page_reload, recovered_by_exact_GET: assigned.recovered_by_exact_GET,
    assign_PUT_count: assigned.postCount(), non_assignee_claim_status: deniedClaim.status(), reopened_claimed: true,
  }));
  await page.getByTestId("intake-return-button").click();
  await expect(page.getByRole("button", { name: new RegExp(intakeId) })).toHaveCount(1);
  if (process.env.ODP_OPERATOR_PRODUCT_GATE === "1") {
    // A separate real session keeps replay's tab-local receipt state out of
    // the identity fault/reload controls. It uses the same owned SQL scenario,
    // not a retained fixture or an extra test/report producer.
    const identityContext = await browser.newContext({ baseURL: new URL(page.url()).origin, extraHTTPHeaders: {} });
    try {
      await confirmNativePersistedResult({ page: await identityContext.newPage(),
        request: identityContext.request, browser });
    } finally {
      await identityContext.close();
    }
  }
});

test("canonical 2: retained assisted-entry-only keeps URL and validates durable manual input", async ({
  page,
}) => {
  const { api, scenario } = await openPgScenario(page, { retainedHistory: "assisted-entry-only" });
  try {
  // Explicit retained history, not proof of fresh source-policy admission.
  expect(scenario.listing_id).toBeNull();

  await expect(page.getByTestId("intake-detail-stage")).toHaveText(
    "待人工補錄",
  );
  await expect(page.getByTestId("intake-detail-dialog")).toContainText(
    "僅人工補錄",
  );
  await page.getByTestId("assisted-save").click();
  await expect(page.getByTestId("intake-assisted-error")).toContainText(
    "地址、租金、坪數",
  );

  await page
    .getByTestId("assisted-address")
    .fill("新北市板橋區府中路 26 號 1F");
  await page.getByTestId("assisted-rent").fill("54000");
  await page.getByTestId("assisted-area").fill("22");
  await page.getByTestId("assisted-save").click();
  await expect(page.getByTestId("intake-assisted-error")).toContainText(
    "了解人工補錄的風險",
  );

  await page.getByTestId("assisted-risk-ack").check();
  const [corrected] = await Promise.all([
    page.waitForResponse((response) => new URL(response.url()).pathname ===
      `/api/v1/operator/network-listings/intake/${scenario.intake_id}/correct` && response.request().method() === "POST"),
    page.getByTestId("assisted-save").click(),
  ]);
  expect(corrected.status(), await corrected.text()).toBe(200);
  expect(corrected.request().headers()["idempotency-key"]).toBeTruthy();
  await expect(page.getByTestId("intake-parsed-lineage")).toBeVisible({
    timeout: 15_000,
  });
  await expect(page.getByTestId("intake-timeline-audit-section")).toContainText(
    "人工補錄",
  );
  const restored = await reloadPgIntake(page, scenario);
  expect(restored).toMatchObject({ id: scenario.intake_id, version: 2 });
  await expect(page.getByTestId("intake-parsed-lineage")).toContainText("新北市板橋區府中路 26 號 1F");
  const read = await api.get(`/api/v1/operator/network-listings/intake/${scenario.intake_id}`, {
    headers: { ...MANAGER_HEADERS, "x-tenant-id": scenario.tenant_id, "x-subject-id": scenario.proposer_id },
  });
  expect(read.status(), await read.text()).toBe(200);
  expect(await read.json()).toMatchObject({ originalUrl: scenario.original_url, policy: "ASSISTED_ENTRY_ONLY",
    capturedAt: null, rawSnapshot: null, parserVersion: null, version: 2,
    parsedFields: { address: { correctedValue: "新北市板橋區府中路 26 號 1F" } } });
  } finally { await api.dispose(); }
});

test("canonical 3: retained possible match requires explicit reason and risk acknowledgement", async ({
  page,
}) => {
  const { api, scenario } = await openPgScenario(page, { retainedHistory: "possible-match" });
  try {
  expect(scenario.listing_id).toBeTruthy();

  await expect(page.getByTestId("intake-detail-stage")).toHaveText(
    "待人工覆核",
  );
  await expect(page.getByTestId("intake-detail-match")).toHaveText("疑似重複");
  await expect(page.getByTestId("no-auto-merge-warning")).toContainText(
    "絕不自動合併",
  );

  await page.getByTestId("decide-action-create").click();
  await page.getByTestId("intake-decide-submit").click();
  await expect(page.getByTestId("intake-decide-error")).toContainText(
    "必須填寫原因",
  );
  await page
    .getByTestId("intake-decide-reason")
    .fill("現場確認樓層與來源物件 ID 均不同，判定為獨立物件。");
  await page.getByTestId("intake-decide-submit").click();
  await expect(page.getByTestId("intake-decide-error")).toContainText(
    "了解此決策的影響",
  );
  await page.getByTestId("intake-decide-risk-ack").check();
  await page.getByTestId("intake-decide-submit").click();

  await expect(page.getByTestId("intake-detail-stage")).toHaveText("可決策");
  await expect(page.getByTestId("intake-timeline-audit-section")).toContainText(
    "現場確認樓層",
  );
  const restored = await reloadPgIntake(page, scenario);
  expect(restored).toMatchObject({ id: scenario.intake_id, version: 2, stage: "READY" });
  await expect(page.getByTestId("intake-detail-stage")).toHaveText("可決策");
  const read = await api.get(`/api/v1/operator/network-listings/intake/${scenario.intake_id}`, {
    headers: { ...MANAGER_HEADERS, "x-tenant-id": scenario.tenant_id, "x-subject-id": scenario.proposer_id },
  });
  expect(read.status(), await read.text()).toBe(200);
  expect(await read.json()).toMatchObject({ id: scenario.intake_id, version: 2, stage: "READY",
    matchResult: { outcome: "NEW" } });
  } finally { await api.dispose(); }
});


type PgEvidence = PgScenario & {
  scope: string;
  read_model_runtime: { scope: string; infer_calls: number };
  promotion: { status: string; candidate_site_id: string; site_score_job_id: string } | null;
  job: { job_id: string; status: string; attempt: number; generation: number;
    result: { report_id: string; prediction_run_id: string; sitescore_run_id: string } | null } | null;
  delivery: { job_id: string; status: string } | null;
  candidates: { id: string; score: number | null; model_version: string | null }[];
  reports: { report_id: string; candidate_site_id: string; model_version: string; sitescore_run_id: string }[];
  inferences: { job_status: string; promotion_status: string; report_count_before_inference: number }[];
  event_types: string[];
  lineage: { prediction_run_exists: boolean; sitescore_run_exists: boolean; prediction_count: number };
};

async function pgEvidence(api: APIRequestContext, scenario: PgScenario, info: TestInfo, label: string) {
  const response = await api.get(`/_synthetic/evidence/${scenario.scenario_id}`);
  expect(response.ok(), await response.text()).toBe(true);
  const value = await response.json() as PgEvidence;
  expect(value.scope).toBe("ISOLATED_SYNTHETIC_PG_BROWSER_NOT_PRODUCTION_ADMISSION");
  expect(value.read_model_runtime).toEqual({ scope: "SYNTHETIC_READ_ONLY_NO_PRODUCTION_MODEL", infer_calls: 0 });
  await info.attach(label, { body: JSON.stringify(value, null, 2), contentType: "application/json" });
  return value;
}


async function approvePgPromotion(page: Page, scenario: PgScenario) {
  await reopenIntakeAs(page, scenario.intake_id, scenario.reviewer_id, "expansion-manager", scenario.tenant_id);
  await expect(page.getByTestId("promotion-second-actor-ok")).toBeVisible();
  await page.getByTestId("promotion-review-reason").fill("明示 synthetic PostgreSQL fixture：獨立覆核來源與量測資料後受理真實工作。");
  await page.getByTestId("promotion-review-ack").check();
  await page.getByTestId("promotion-approve-btn").click();
  await expect(page.getByTestId("promotion-confirmation-dialog")).toBeVisible();
  await expect(page.getByTestId("promotion-review-summary")).toContainText(scenario.reviewer_id);
  await expect(page.getByTestId("promotion-review-summary")).toContainText(SYNTHETIC_TARGET_FORMAT);
  const [response] = await Promise.all([
    page.waitForResponse((r) => r.url().includes("/actions/review") && r.request().method() === "POST"),
    page.getByTestId("promotion-confirm-approve-btn").click(),
  ]);
  expect([200, 202], await response.text()).toContain(response.status());
  const receipt = await response.json();
  expect(receipt.status).toBe("SCORE_QUEUED");
  expect(receipt.target_format_code).toBe(SYNTHETIC_TARGET_FORMAT);
  await expect(page.getByTestId("promotion-receipt-status")).toContainText("SCORE_QUEUED");
  await expect(page.getByTestId("sitescore-job-state")).toContainText("QUEUED");
  return receipt;
}

async function drainPgWorker(api: APIRequestContext, scenario: PgScenario) {
  const response = await api.post("/_synthetic/worker/drain", { data: { scenario_id: scenario.scenario_id }, timeout: 45_000 });
  expect(response.ok(), await response.text()).toBe(true);
}

async function refreshPromotion(page: Page) {
  const [response] = await Promise.all([
    page.waitForResponse((r) => r.url().includes("/promotion-decisions/") && r.request().method() === "GET"),
    page.getByTestId("promotion-refresh-btn").click(),
  ]);
  expect(response.status()).toBe(200);
}

function assertRealScoredResult(value: PgEvidence, candidateId: string, jobId: string) {
  expect(value.promotion?.status).toBe("COMPLETED");
  expect(value.job?.status).toBe("SUCCEEDED");
  expect(value.job?.job_id).toBe(jobId);
  expect(value.delivery).toMatchObject({ job_id: jobId, status: "succeeded" });
  expect(value.candidates).toHaveLength(1);
  expect(value.candidates[0].id).toBe(candidateId);
  expect(value.candidates[0].score).toBeNull();
  expect(value.reports).toHaveLength(1);
  expect(value.reports[0]).toMatchObject({ candidate_site_id: candidateId, model_version: "sitescore:synthetic-browser-v1" });
  expect(value.job?.result?.report_id).toBe(value.reports[0].report_id);
  expect(value.job?.result?.sitescore_run_id).toBe(value.reports[0].sitescore_run_id);
  expect(value.job?.result?.prediction_run_id).toBeTruthy();
  expect(value.lineage).toEqual({ prediction_run_exists: true, sitescore_run_exists: true, prediction_count: 1 });
  expect(value.inferences).toHaveLength(1);
  expect(value.inferences[0]).toMatchObject({ job_status: "RUNNING", promotion_status: "COMPLETED", report_count_before_inference: 0 });
  expect(value.event_types.filter((t) => t === "candidate.promotion_completed")).toHaveLength(1);
}

test("canonical 4: independent reviewer completes promotion with durable Candidate and SiteScore receipts", async ({ page }, info) => {
  const browserErrors: string[] = [];
  const consoleErrors: string[] = [];
  page.on("pageerror", (error) => browserErrors.push(error.message));
  page.on("console", (message) => { if (message.type() === "error") consoleErrors.push(message.text()); });
  const { api, scenario } = await openPgScenario(page, { entry: "radar" });
  try {
    await requestPromotion(page);
    await expect(page.getByTestId("promotion-self-review-denied")).toContainText("SELF_REVIEW_DENIED");
    await expect(page.getByTestId("promotion-candidate-pending")).toBeVisible();
    await expect(page.getByTestId("promotion-score-job-pending")).toBeVisible();
    const receipt = await approvePgPromotion(page, scenario);
    const queued = await pgEvidence(api, scenario, info, "actual-pg-queued");
    expect(queued.job).toMatchObject({ job_id: receipt.site_score_job_id, status: "QUEUED", attempt: 0 });
    expect(queued.candidates).toHaveLength(1);
    expect(queued.candidates[0].model_version).toBeNull();
    expect(queued.reports).toEqual([]);
    await drainPgWorker(api, scenario);
    const result = await pgEvidence(api, scenario, info, "actual-pg-worker-result");
    assertRealScoredResult(result, receipt.candidate_site_id, receipt.site_score_job_id);
    await refreshPromotion(page);
    await expect(page.getByTestId("promotion-receipt-status")).toContainText("COMPLETED");
    await expect(page.getByTestId("sitescore-job-state")).toContainText("SUCCEEDED");
    await expect(page.getByTestId("promotion-receipt-reviewer")).toContainText(scenario.reviewer_id);
    await expect(page.getByTestId("promotion-audit-event-id")).not.toHaveText("");
    await expect(page.getByTestId("promotion-correlation-id")).not.toHaveText("");
    // The Intake GET, promotion lookup and job GET are separate protected
    // reads. A document load (or just the Intake response) proves none of
    // the later hydration. Bind all three without retrying any refusal.
    const [intakeRead, promotionRead, jobRead] = await reloadAndRead(page, [
      pgIntakePath(scenario),
      `/api/v1/intakes/${scenario.intake_id}/promotion-decision`,
      `/api/v1/jobs/${receipt.site_score_job_id}/receipt`,
    ]);
    expect(intakeRead.status(), await intakeRead.text()).toBe(200);
    expect((await intakeRead.json()).id).toBe(scenario.intake_id);
    expect(promotionRead.status(), await promotionRead.text()).toBe(200);
    expect(await promotionRead.json()).toMatchObject({ promotion_decision_id: receipt.promotion_decision_id,
      candidate_site_id: receipt.candidate_site_id, site_score_job_id: receipt.site_score_job_id, status: "COMPLETED" });
    expect(jobRead.status(), await jobRead.text()).toBe(200);
    expect(await jobRead.json()).toMatchObject({ job_id: receipt.site_score_job_id, status: "SUCCEEDED" });
    await expect(page.getByTestId("sitescore-job-id")).toHaveText(receipt.site_score_job_id);
    await expect(page.getByTestId("sitescore-job-state")).toContainText("SUCCEEDED");
    for (const [width, height] of [[1440, 1000], [1024, 900], [390, 844]]) {
      await page.setViewportSize({ width, height });
      await page.getByTestId("sitescore-job-state").scrollIntoViewIfNeeded();
      await expect(page.getByTestId("sitescore-job-state")).toBeVisible();
      const screenshot = info.outputPath(`synthetic-pg-worker-success-${width}.png`);
      await page.screenshot({ path: screenshot });
      await info.attach(`synthetic-pg-worker-success-${width}`, { path: screenshot, contentType: "image/png" });
    }
    // The same actual listing now points to the independently approved candidate.
    // Reads must select that exact candidate, including after reload; no legacy
    // convert command or arbitrary first-card selection may replace this path.
    await page.setViewportSize({ width: 1440, height: 1000 });
    const control = await createPgNavigationControl(api);
    await info.attach("actual-pg-navigation-control", { body: JSON.stringify(control.evidence, null, 2), contentType: "application/json" });
    expect(control.candidateId).not.toBe(receipt.candidate_site_id);
    const navigationWrites: string[] = [];
    const observeNavigation = (request: import("@playwright/test").Request) => {
      if (request.method() !== "GET" && request.url().includes("/api/v1/")) navigationWrites.push(request.url());
    };
    page.on("request", observeNavigation);
    try {
      // Select both actual candidates. At least one is not the first row,
      // regardless of the API's ordering; neither has a fixed fixture ID.
      for (const [record, candidateId] of [[control.scenario, control.candidateId], [scenario, receipt.candidate_site_id]] as const) {
        await openPgRadar(page, record);
        const action = page.getByTestId(`listing-navigate-${record.listing_id}`);
        await expect(action).toBeEnabled({ timeout: 30_000 });
        await expect(action).toHaveText("前往候選點");
        await action.click();
        await expect(page.getByTestId("network-panel-candidates")).toBeVisible({ timeout: 30_000 });
        // The panel updates before Next finishes committing its URL transition.
        await expect(page).toHaveURL((url) => url.pathname === "/operator" && url.searchParams.get("candidate") === candidateId);
        expect(new URL(page.url()).pathname).toBe("/operator");
        expect(new URL(page.url()).searchParams.get("candidate")).toBe(candidateId);
        await expect(page.getByTestId(`candidate-row-${candidateId}`)).toHaveAttribute("data-active", "true");
        await expect(page.locator('[data-testid^="candidate-row-"][data-active="true"]')).toHaveCount(1);
        await page.reload();
        await expect(page).toHaveURL((url) => url.pathname === "/operator" && url.searchParams.get("candidate") === candidateId);
        await expect(page.getByTestId(`candidate-row-${candidateId}`)).toHaveAttribute("data-active", "true", { timeout: 30_000 });
        await expect(page.getByTestId("network-candidate-table").locator('[data-testid^="candidate-row-"]')).toHaveCount(2);
        await expect(page.getByTestId(`candidate-state-data-${candidateId}`)).toContainText("資料齊備");
        await expect(page.getByTestId(`candidate-state-job-${candidateId}`)).toContainText("SUCCEEDED");
        await expect(page.getByTestId(`candidate-state-report-${candidateId}`)).toContainText("v1");
        await expect(page.getByTestId(`candidate-state-review-${candidateId}`)).toContainText("本次讀取無審核紀錄");
      }
      expect(navigationWrites).toEqual([]);
    } finally {
      page.off("request", observeNavigation);
    }
    for (const [width, height] of [[1440, 1000], [1024, 900], [390, 844]]) {
      await page.setViewportSize({ width, height });
      const candidate = page.getByTestId(`candidate-row-${receipt.candidate_site_id}`);
      await candidate.scrollIntoViewIfNeeded();
      await expect(candidate).toHaveAttribute("data-active", "true");
      const screenshot = info.outputPath(`synthetic-pg-radar-candidate-${width}.png`);
      await page.screenshot({ path: screenshot });
      await info.attach(`synthetic-pg-radar-candidate-${width}`, { path: screenshot, contentType: "image/png" });
    }
    const afterNavigation = await pgEvidence(api, scenario, info, "actual-pg-navigation-readonly");
    assertRealScoredResult(afterNavigation, receipt.candidate_site_id, receipt.site_score_job_id);
    await info.attach("synthetic-pg-browser-console", { body: JSON.stringify({
      scope: "Synthetic fixture with real PostgreSQL and worker; not production UAT", browserErrors, consoleErrors,
    }, null, 2), contentType: "application/json" });
    expect(browserErrors).toEqual([]);
    expect(consoleErrors.filter((text) => /TypeError|ReferenceError|Unhandled|shell route error/.test(text))).toEqual([]);
  } finally { await api.dispose(); }
});

test("canonical 5 and 6: SCORE_FAILED retains Candidate and same-key replay queues only once", async ({ page }, info) => {
  const { api, scenario } = await openPgScenario(page);
  try {
    await requestPromotion(page);
    const receipt = await approvePgPromotion(page, scenario);
    const policyUrl = `/_synthetic/scenarios/${scenario.scenario_id}/source-policy`;
    expect((await api.post(policyUrl, { data: { production_enabled: false } })).ok()).toBe(true);
    await drainPgWorker(api, scenario);
    const failed = await pgEvidence(api, scenario, info, "actual-pg-source-revoked-before-acceptance");
    expect(failed.promotion?.status).toBe("SCORE_FAILED");
    expect(failed.job?.status).toBe("FAILED");
    expect(failed.candidates).toHaveLength(1);
    expect(failed.candidates[0].id).toBe(receipt.candidate_site_id);
    expect(failed.reports).toEqual([]);
    expect(failed.inferences).toEqual([]);
    await refreshPromotion(page);
    await expect(page.getByTestId("candidate-retained-note")).toContainText(receipt.candidate_site_id);
    await expect(page.getByTestId("sitescore-job-state")).toContainText("FAILED");
    const intakeUrl = page.url();
    await page.goto(`${PG_WEB}/operator?ws=network&tab=candidates&candidate=${receipt.candidate_site_id}`);
    await expect(page.getByTestId(`candidate-row-${receipt.candidate_site_id}`)).toContainText("候選點評分失敗");
    await expect(page.getByTestId(`candidate-state-data-${receipt.candidate_site_id}`)).toContainText("資料齊備");
    // Revoked source admission cannot authorize discovery of a job receipt.
    // Keep the persisted failure visible without inventing a verified job.
    await expect(page.getByTestId(`candidate-state-job-${receipt.candidate_site_id}`)).toContainText("尚未核驗");
    await expect(page.getByTestId(`candidate-state-report-${receipt.candidate_site_id}`)).toContainText("本次讀取無保存報告");
    await expect(page.getByTestId(`candidate-state-review-${receipt.candidate_site_id}`)).toContainText("本次讀取無審核紀錄");
    await info.attach("actual-pg-failed-candidate-states", { body: await page.getByTestId("candidate-workflow-facts").innerText(), contentType: "text/plain" });
    await page.screenshot({ path: info.outputPath("actual-pg-failed-candidate-states.png") });
    await page.goto(intakeUrl);
    await expect(page.getByTestId("sitescore-job-state")).toContainText("FAILED");
    expect((await api.post(policyUrl, { data: { production_enabled: true } })).ok()).toBe(true);
    await page.getByTestId("sitescore-replay-reason").fill("Synthetic source registry approval fixture restored; authorized replay of the same real job.");
    await page.getByTestId("sitescore-replay-ack").check();
    const [sent, response] = await Promise.all([
      page.waitForRequest((r) => r.url().includes(`/jobs/${receipt.site_score_job_id}/retry`)),
      page.waitForResponse((r) => r.url().includes(`/jobs/${receipt.site_score_job_id}/retry`)),
      page.getByTestId("sitescore-replay-btn").click(),
    ]);
    expect(response.status(), await response.text()).toBe(202);
    expect(response.headers()["idempotency-replayed"]).toBe("false");
    const first = await response.json();
    const sentHeaders = await sent.allHeaders();
    const repeated = await api.post(`/api/v1/jobs/${receipt.site_score_job_id}/retry`, {
      data: sent.postDataJSON(), headers: { ...MANAGER_HEADERS, "x-tenant-id": scenario.tenant_id,
        "x-subject-id": scenario.reviewer_id, "X-Correlation-Id": sentHeaders["x-correlation-id"],
        "Idempotency-Key": sentHeaders["idempotency-key"], "If-Match": sentHeaders["if-match"] },
    });
    expect(repeated.status(), await repeated.text()).toBe(202);
    expect(repeated.headers()["idempotency-replayed"]).toBe("true");
    expect(await repeated.json()).toEqual(first);
    const requeued = await pgEvidence(api, scenario, info, "actual-pg-single-replay");
    expect(requeued.job?.status).toBe("QUEUED");
    expect(requeued.job?.attempt).toBe(failed.job?.attempt);
    expect(requeued.job?.generation).toBe((failed.job?.generation ?? 0) + 1);
    expect(requeued.candidates.map((c) => c.id)).toEqual([receipt.candidate_site_id]);
    await drainPgWorker(api, scenario);
    const result = await pgEvidence(api, scenario, info, "actual-pg-replayed-result");
    assertRealScoredResult(result, receipt.candidate_site_id, receipt.site_score_job_id);
    expect(result.job?.attempt).toBe((failed.job?.attempt ?? 0) + 1);
    await refreshPromotion(page);
    await expect(page.getByTestId("promotion-receipt-status")).toContainText("COMPLETED");
    await expect(page.getByTestId("promotion-candidate-id")).toHaveText(receipt.candidate_site_id);
    await expect(page.getByTestId("sitescore-job-state")).toContainText("SUCCEEDED");
  } finally { await api.dispose(); }
});

test("canonical native: source policy fails closed for fresh blocked and unknown sources", async ({ page }) => {
  const input = nativeBrowserInput();
  await loginNativeSession(page, input);
  await openNativeIntakeList(page);
  for (const policy of ["SOURCE_BLOCKED", "POLICY_UNKNOWN"] as const) {
    const source = input.policy_sources[policy];
    await page.getByRole("button", { name: "建立正式收件（網址或人工）", exact: true }).click();
    await expect(page.getByTestId("intake-submit-button")).toBeDisabled();
    await page.getByTestId("intake-url-input").fill(source.original_url);
    await page.getByRole("combobox", { name: /^正式收件範圍/ })
      .selectOption({ label: `沿用收件 ${input.intake_id} 的範圍` });
    const reason = `明確核對 ${policy} 的真實來源政策拒絕；送件回執不代表已獲准擷取。`;
    await page.getByLabel("送件原因", { exact: true }).fill(reason);
    const [response] = await Promise.all([
      page.waitForResponse((candidate) => candidate.request().method() === "POST"
        && new URL(candidate.url()).pathname === "/api/v1/canonical-intakes"),
      page.getByTestId("intake-submit-button").click(),
    ]);
    expect(response.status(), await response.text()).toBe(201);
    const receipt = await response.json() as CanonicalIntakeReceipt;
    expect(receipt).toMatchObject({ processing_state: "SUBMITTED", version: 1, intake_method: "URL" });
    const body = response.request().postDataJSON();
    expect(body).toEqual({ intake_method: "URL", original_url: source.original_url, scope: input.fresh_scope, reason });
    const headers = await response.request().allHeaders();
    expect(headers["if-actor-match"]).toBe(input.actor_id);
    expect(headers["if-tenant-match"]).toBe(input.tenant_id);
    expect(headers["idempotency-key"]).toBeTruthy();
    await expect(page.getByTestId("intake-detail-id")).toHaveText(receipt.intake_id);
    const path = `/api/v1/canonical-intakes/${receipt.intake_id}?include_source=true&include_history=true&include_evidence=true`;
    let observed: any;
    // Read-only observation of the actual registered workers, not a retry of
    // submission, legacy-fresh refusal, retained quarantine or mocked policy.
    await expect.poll(async () => {
      const read = await page.request.get(path);
      if (read.status() === 409) return "CONFLICT";
      expect(read.status(), await read.text()).toBe(200);
      observed = await read.json();
      return observed.processing_state;
    }, { timeout: 60_000 }).toBe("QUARANTINED");
    expect(observed).toMatchObject({ intake_id: receipt.intake_id, version: 4, resolution: null,
      submitter_subject_id: input.actor_id, correlation_id: receipt.correlation_id,
      source_info: { source_id: source.source_id, recorded_policy_state: policy },
      processing_evidence: { items: [], next_cursor: null } });
    expect(observed.processing_history.items.map((item: any) => item.to_state)).toEqual([
      "SUBMITTED", "CHECKING_IDENTITY", "CHECKING_SOURCE_POLICY", "QUARANTINED",
    ]);
    await selectNativeIntake(page, receipt.intake_id, true);
    await expect(page.getByTestId("intake-detail-stage")).toHaveText("已隔離");
    await expect(page.getByTestId("native-intake-evidence-panel")).toContainText(policy);
    await expect(page.getByTestId("native-intake-stage-timeline")).toContainText("來源政策 → 已隔離");
    // Native quarantine has no legacy steward/final-decision shortcut.
    await expect(page.getByTestId("intake-detail-actions")).toHaveCount(0);
    await expect(page.getByTestId("decide-action-create")).toHaveCount(0);
    writeFileSync(join(dirname(process.env.ODP_NATIVE_BROWSER_SCENARIO_FILE!), `native-policy-${policy}.json`),
      JSON.stringify({ receipt, key: headers["idempotency-key"], body, observed }), { mode: 0o600 });
    await page.getByTestId("intake-return-button").click();
  }
});

test("retained retryable retrieval failure exposes code, correlation, recovery and preserved durable state", async ({
  page,
}) => {
  const { api, scenario } = await openPgScenario(page, { retainedHistory: "retrieval-timeout" });
  try {
  await expect(page.getByTestId("intake-detail-stage")).toHaveText("處理失敗");
  // Canonical Package 10 recovery surface (IntakeErrorRecovery).
  const failure = page.getByTestId("intake-error-recovery");
  await expect(failure).toContainText("ODP-INTAKE-RETRIEVAL-TIMEOUT");
  await expect(page.getByTestId("error-retryable-badge")).toContainText(
    "不可直接重試",
  );
  await expect(page.getByTestId("error-correlation-id")).not.toHaveText("—");
  await expect(page.getByTestId("error-correlation-id")).not.toHaveText(
    "UNAVAILABLE",
  );
  // This retained case has no durable job: nothing can be queued again, so no retry is offered.
  expect(await readPgRetry(api, scenario)).toMatchObject({ stage: "FAILED", job_id: null, jobs: [] });
  await expect(page.getByTestId("error-action-retry")).toHaveCount(0);
  await page.getByTestId("error-toggle-preserved-input").click();
  await expect(page.getByTestId("error-preserved-input-json")).toContainText(scenario.original_url);
  const restored = await reloadPgIntake(page, scenario);
  expect(restored).toMatchObject({ id: scenario.intake_id, version: 1, stage: "FAILED" });
  await expect(page.getByTestId("error-code")).toHaveText("[ODP-INTAKE-RETRIEVAL-TIMEOUT]");
  await expect(page.getByTestId("error-correlation-id")).not.toHaveText("UNAVAILABLE");
  } finally { await api.dispose(); }

  // With its own failed job the same failure is retried from the detail screen.
  // ``lost`` loses the answer to the first press, keeps the first real refresh
  // pending, and presses the real button again with the same key; ``stale`` was
  // retried by another session after this page was read. Both must leave the
  // job queued once. Both use this one page, so the faults ``lost`` injects must
  // be gone before its own reload and before ``stale``: ``intercepted`` counts
  // every request they took over, ``released`` is that count once removed.
  const listPath = "/api/v1/operator/network-listings/intake";
  const isListUrl = (url: URL) => url.pathname === listPath;
  const intercepted = { retry: 0, list: 0 };
  let released = { ...intercepted };
  for (const situation of ["lost", "stale"] as const) {
    const linked = await openPgScenario(page, { retainedHistory: "linked-retrieval-failure" });
    try {
      const path = `${pgIntakePath(linked.scenario)}/retry`;
      const isRetryUrl = (url: URL) => url.pathname === path;
      const failed = await readPgRetry(linked.api, linked.scenario);
      const queued = queuedOnce(failed);
      await expect(page.getByTestId("intake-detail-header")).toContainText(`版本 v${failed.version}`);
      await expect(page.getByTestId("error-retryable-badge")).toContainText("可自動重試");
      const retry = page.getByTestId("error-action-retry");
      await expect(retry).toBeVisible();
      await expect(retry).toBeEnabled();

      const keys: string[] = [];
      let holdRefresh = true;
      const observe = (request: import("@playwright/test").Request) => {
        if (request.method() === "POST" && new URL(request.url()).pathname === path) {
          keys.push(request.headers()["idempotency-key"]);
          if (keys.length >= 2) holdRefresh = false;
        }
      };
      page.on("request", observe);
      let receipt: unknown;
      if (situation === "lost") {
        let resolveCommitted!: (answer: { status: number; body: unknown }) => void;
        const committed = new Promise<{ status: number; body: unknown }>((resolve) => {
          resolveCommitted = resolve;
        });
        let resolveRefreshStarted!: () => void;
        const refreshStarted = new Promise<void>((resolve) => {
          resolveRefreshStarted = resolve;
        });
        let releaseRefresh!: () => void;
        const refreshGate = new Promise<void>((resolve) => {
          releaseRefresh = resolve;
        });
        const heldRefreshRequests = new Set<import("@playwright/test").Request>();
        const heldRefreshStatuses: number[] = [];
        let postReplayRefresh: ReturnType<typeof observeGet> | null = null;
        const retryRoute = async (route: import("@playwright/test").Route) => {
          intercepted.retry += 1;
          if (route.request().method() !== "POST") {
            await route.continue();
            return;
          }
          // Drop one actual committed response; never fabricate a server result.
          const upstream = await route.fetch();
          const body = await upstream.json();
          await route.abort("failed");
          resolveCommitted({ status: upstream.status(), body });
        };
        const holdOrContinue = async (route: import("@playwright/test").Route) => {
          if (route.request().method() !== "GET" || !holdRefresh) {
            await route.continue();
            return;
          }
          const upstream = await route.fetch();
          heldRefreshStatuses.push(upstream.status());
          heldRefreshRequests.add(route.request());
          resolveRefreshStarted();
          await refreshGate;
          await route.fulfill({ response: upstream });
        };
        const refreshesInFlight: Promise<void>[] = [];
        const refreshRoute = (route: import("@playwright/test").Route) => {
          intercepted.list += 1;
          const handling = holdOrContinue(route);
          refreshesInFlight.push(handling);
          return handling;
        };
        try {
          await page.route(isRetryUrl, retryRoute, { times: 1 });
          await page.route(isListUrl, refreshRoute);
          await retry.click();
          const answer = await committed;
          expect(answer.status, JSON.stringify(answer.body)).toBe(200);
          receipt = answer.body;
          expect(receipt).toMatchObject({ id: linked.scenario.intake_id, jobId: failed.job_id,
            stage: "SUBMITTED", version: failed.version + 1 });
          await refreshStarted;
          await expect(page.getByTestId("error-code")).toContainText("ODP-INTAKE-NETWORK");
          await expect(page.getByTestId("intake-return-button")).toBeEnabled();
          await expect(page.getByTestId("intake-detail-header")).toContainText(`版本 v${failed.version}`);
          await expect(page.getByTestId("intake-detail-stage")).toHaveText("處理失敗");
          await expect(retry).toBeVisible();
          await expect(retry).toBeEnabled();
          expect(keys).toHaveLength(1);
          expect(keys[0]).toBeTruthy();

          // Press the real retry button a second time while the first refresh is still held.
          postReplayRefresh = observeGet(page, (request) =>
            !heldRefreshRequests.has(request) && new URL(request.url()).pathname === listPath,
            "lost.postReplayRefresh");
          const [replayed] = await Promise.all([
            page.waitForResponse((response) => response.request().method() === "POST"
              && new URL(response.url()).pathname === path),
            retry.click(),
          ]);
          holdRefresh = false;
          releaseRefresh();
          expect(replayed.status(), await replayed.text()).toBe(200);
          expect(await replayed.json()).toEqual(receipt);
          expect(keys).toHaveLength(2);
          expect(keys[0]).toBeTruthy();
          expect(keys[1]).toBe(keys[0]);
          const refreshed = await postReplayRefresh.wait();
          expect(refreshed.response.status(), await refreshed.response.text()).toBe(200);
          expect(heldRefreshStatuses.length).toBeGreaterThanOrEqual(1);
          expect(heldRefreshStatuses.every((code) => code === 200)).toBe(true);
        } finally {
          holdRefresh = false;
          releaseRefresh();
          postReplayRefresh?.cancel();
          page.off("request", observe);
          // Playwright passes a request still held here on by itself once its route is
          // removed, so let every handler finish first. It finds a route by the matcher
          // it was registered with: an equal new function would remove nothing.
          await Promise.allSettled(refreshesInFlight);
          await Promise.all([page.unroute(isRetryUrl, retryRoute), page.unroute(isListUrl, refreshRoute)]);
        }
        // Both faults did happen: one lost answer and at least the one held refresh.
        released = { ...intercepted };
        expect(released.retry).toBe(1);
        expect(released.list).toBeGreaterThanOrEqual(heldRefreshStatuses.length);
        await expect(page.getByTestId("intake-detail-stage")).toHaveText("已送出");
        await expect(page.getByTestId("intake-detail-header")).toContainText(`版本 v${failed.version + 1}`);
        await expect(retry).toHaveCount(0);
        await expect(page.getByTestId("intake-error-recovery")).toHaveCount(0);
        expect(await readPgRetry(linked.api, linked.scenario)).toEqual(queued);

        const denied = await sendPgRetry(linked.api, linked.scenario, `${keys[0]}-new-intent`);
        expect(denied.status(), await denied.text()).toBe(409);
        expect((await denied.json()).detail).toBe("INTAKE_JOB_NOT_RETRYABLE");
        expect(await readPgRetry(linked.api, linked.scenario)).toEqual(queued);
      } else {
        const elsewhere = await sendPgRetry(linked.api, linked.scenario, `other-session-${linked.scenario.scenario_id}`);
        expect(elsewhere.status(), await elsewhere.text()).toBe(200);
        receipt = await elsewhere.json();
        const reread = observeGet(page, (request) => isListUrl(new URL(request.url())), "stale.reread");
        try {
          const [refused] = await Promise.all([
            page.waitForResponse((response) => response.request().method() === "POST"
              && new URL(response.url()).pathname === path),
            retry.click(),
          ]);
          expect(refused.status(), await refused.text()).toBe(409);
          expect((await refused.json()).detail).toBe("INTAKE_JOB_NOT_RETRYABLE");
          const { response } = await reread.wait();
          expect(response.status(), await response.text()).toBe(200);
        } finally { reread.cancel(); }
        expect(receipt).toMatchObject({ id: linked.scenario.intake_id, jobId: failed.job_id,
          stage: "SUBMITTED", version: failed.version + 1 });
        // The page says what happened, rereads the case and stops offering what the command would refuse.
        await expect(page.getByTestId("error-code")).toContainText("ODP-INTAKE-CONFLICT");
        await expect(page.getByTestId("intake-detail-stage")).toHaveText("已送出");
        await expect(page.getByTestId("intake-detail-header")).toContainText(`版本 v${failed.version + 1}`);
        await expect(retry).toHaveCount(0);
        await expect(page.getByTestId("error-retryable-badge")).toContainText("不可直接重試");
        expect(await readPgRetry(linked.api, linked.scenario)).toEqual(queued);
        expect(keys).toHaveLength(1);
        expect(keys[0]).toBeTruthy();
        page.off("request", observe);
      }
      const [caseRead, listRead] = await reloadAndRead(page, [pgIntakePath(linked.scenario), listPath]);
      expect(caseRead.status(), await caseRead.text()).toBe(200);
      expect(await caseRead.json()).toMatchObject({ id: linked.scenario.intake_id,
        jobId: failed.job_id, stage: "SUBMITTED", version: failed.version + 1, retryAvailable: false });
      expect(listRead.status(), await listRead.text()).toBe(200);
      expect(intercepted, `${situation}: a removed fault still took over a request`).toEqual(released);
      expect(await readPgRetry(linked.api, linked.scenario)).toEqual(queued);
      await expect(page.getByTestId("intake-detail-stage")).toHaveText("已送出");
      await expect(page.getByTestId("intake-detail-header")).toContainText(`版本 v${failed.version + 1}`);
      await expect(retry).toHaveCount(0);

      // Delivered is no longer failed either: still nothing to retry.
      const delivered = await deliverPgRetry(linked.api, linked.scenario, queued);
      expect(await reloadPgIntake(page, linked.scenario)).toMatchObject({ id: linked.scenario.intake_id,
        jobId: failed.job_id, stage: "QUARANTINED", version: delivered.version, retryAvailable: false });
      await expect(page.getByTestId("intake-detail-stage")).toHaveText("已隔離");
      await expect(retry).toHaveCount(0);
      expect(intercepted, `${situation}: a removed fault still took over a request`).toEqual(released);
    } finally { await linked.api.dispose(); }
  }
});

test("retained governance reviewer gets masked read-only intake while unrelated roles fail closed", async ({
  page,
}) => {
  const { api, scenario } = await openPgScenario(page, { retainedHistory: "possible-match" });
  try {
  const intakeId = scenario.intake_id;
  const before = await api.get(`/api/v1/operator/network-listings/intake/${intakeId}`, {
    headers: { ...MANAGER_HEADERS, "x-tenant-id": scenario.tenant_id, "x-subject-id": scenario.proposer_id },
  });
  expect(before.status(), await before.text()).toBe(200);
  const original = await before.json();
  expect(original.heatZoneId).toBeNull();
  await page.goto(`${PG_WEB}/operator?ws=network&tab=radar`);
  await expect(page.getByTestId("intake-inbox-view")).toBeVisible({ timeout: 15_000 });
  // The inherited area must be visible. Clearing it explicitly includes
  // unassigned intakes, and that choice must survive detail and role reloads.
  await expect(page.getByTestId("intake-filter-heat-zone")).toHaveValue("HZ-01");
  const [allAreas] = await Promise.all([
    page.waitForResponse((response) => {
      const url = new URL(response.url());
      return url.pathname === "/api/v1/operator/network-listings/intake"
        && response.request().method() === "GET" && !url.searchParams.has("selectedHeatZoneId");
    }),
    page.getByTestId("intake-filter-heat-zone").fill(""),
  ]);
  expect(allAreas.status()).toBe(200);
  await expect.poll(() => new URL(page.url()).searchParams.get("heatZoneId")).toBe("");
  await expect(page.getByTestId(`intake-inbox-row-${intakeId}`)).toBeVisible();

  // Explicit synthetic authenticated headers and UI subject must change
  // together. A persona label alone never grants governance read authority.
  await page.setExtraHTTPHeaders({ "x-roles": "auditor", "x-operator-role": "pm-audit",
    "x-subject-id": "qa-governance-reviewer", "x-tenant-id": scenario.tenant_id });
  await setOperatorSession(page, "pm-audit", "qa-governance-reviewer", scenario.tenant_id);
  await page.reload();
  await page.getByTestId("network-tab-1").click();
  await expect(page.getByTestId("intake-read-only")).toBeVisible({
    timeout: 15_000,
  });
  await expect(page.getByTestId("intake-add-button")).toHaveCount(0);
  await expect(page.getByTestId("intake-filter-heat-zone")).toHaveValue("");
  expect(new URL(page.url()).searchParams.get("heatZoneId")).toBe("");
  // The durable intake deep link can restore the detail after a role switch.
  // Only open the row when that restoration did not already happen.
  if (!(await page.getByTestId("intake-detail-dialog").isVisible())) {
    await page.getByTestId(`intake-inbox-row-${intakeId}`).click();
  }
  await expect(page.getByTestId("intake-detail-dialog")).toBeVisible();
  await expect(page.getByTestId("intake-detail-actions")).toHaveCount(0);
  await expect(page.getByTestId("fix-field-address")).toHaveCount(0);
  // Canonical Package 10 lineage grid renders server-masked fields as
  // "•••• [MASKED]" inside lineage-row-<key>; the masking view checkbox is
  // off by default, so [MASKED] here proves the API masked contactPhone.
  await expect(
    page.getByTestId("lineage-row-contactPhone").first(),
  ).toContainText("[MASKED]");
  await page.getByTestId("intake-return-button").click();
  await expect(page.getByTestId("intake-inbox-view")).toBeVisible({
    timeout: 15_000,
  });

  for (const [role, systemRole] of [
    ["ops-lead", "operations_manager"],
    ["cs-lead", "operations_manager"],
    ["field-lead", "regional_supervisor"],
    ["marketing-manager", "marketing_manager"],
  ] as const) {
    const denied = await page.request.get(
      "/api/v1/operator/network-listings/intake",
      {
        headers: {
          "x-operator-role": role,
          "x-roles": systemRole,
          "x-subject-id": `qa-${role}`,
          "x-tenant-id": scenario.tenant_id,
        },
      },
    );
    expect(denied.status()).toBe(403);

    await page.setExtraHTTPHeaders({ "x-operator-role": role, "x-roles": systemRole,
      "x-subject-id": `qa-${role}`, "x-tenant-id": scenario.tenant_id });
    await setOperatorSession(page, role, `qa-${role}`, scenario.tenant_id);
    const [bootstrap] = await Promise.all([
      page.waitForResponse((response) =>
        response.url().includes("/api/v1/operator/bootstrap") &&
        response.request().headers()["x-operator-role"] === role,
      ),
      page.reload(),
    ]);
    expect(bootstrap.status()).toBe(200);
    const body = await bootstrap.json();
    expect(body.navigation.allowedWorkspaces).not.toContain("network");
    expect(body.navigation.allowedTabs.network).toEqual([]);
    // Package 10 keeps the workspace label locked when the role cannot read
    // any tabs. Clicking it must not issue a protected Network request.
    const locked = page.getByRole("button", { name: /展店與店網/ });
    await expect(locked).toBeVisible();
    await expect(locked).toHaveAttribute("aria-disabled", "true");
    const protectedRequests: string[] = [];
    const recordRequest = (request: import("@playwright/test").Request) => {
      if (new URL(request.url()).pathname.includes("/api/v1/operator/network-")) protectedRequests.push(request.url());
    };
    page.on("request", recordRequest);
    try {
      // Intentionally try the locked control; normal Playwright clicks wait for aria-disabled to clear.
      await locked.click({ force: true });
      await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
      await expect(page.getByTestId("network-tab-1")).toHaveCount(0);
      await expect(page.getByTestId("intake-add-button")).toHaveCount(0);
      expect(protectedRequests).toEqual([]);
    } finally {
      page.off("request", recordRequest);
    }
  }
  const after = await api.get(`/api/v1/operator/network-listings/intake/${intakeId}`, {
    headers: { ...MANAGER_HEADERS, "x-tenant-id": scenario.tenant_id, "x-subject-id": scenario.proposer_id },
  });
  expect(after.status(), await after.text()).toBe(200);
  expect(await after.json()).toEqual(original);
  } finally { await api.dispose(); }
});
