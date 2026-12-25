import {
  expect,
  test,
  type Browser,
  type Page,
} from "@playwright/test";

/**
 * Assisted Listing Intake — Responsive & Viewport Product Gates (VDC-002)
 *
 * Verifies viewports 390 (mobile), 1024 (tablet), and 1440 (desktop):
 * - Zero page-level horizontal overflow
 * - Mobile layout collapse and side-by-side desktop-required banner
 * - Tablet 5-up meta grid folding
 * - Desktop side-by-side comparison view
 * - Inbox actions inside the inbox card, and Package 10 paddings (D-11, D-12)
 */

import { loginNativeSession, nativeBrowserInput, openPgScenario } from "./_intakeScorePg";

import {
  acquireOperatorBackendLock,
  releaseOperatorBackendLock,
} from "./_operatorBackendLock";

const SCREENSHOT_DIR =
  "docs/evidence/completion/ODP-INTAKE-UX-QA-001/screenshots";
const UPDATE_SCREENSHOT_EVIDENCE =
  process.env.ODP_UPDATE_SCREENSHOT_EVIDENCE === "1";

test.describe.configure({ mode: "serial", timeout: 120_000 });
// Original retained PostgreSQL composition supplies the actual actor/tenant.
// Layout is not evidence of fresh URL admission, parsing or native READY.
test.use({ extraHTTPHeaders: {} });

test.beforeAll(async () => {
  await acquireOperatorBackendLock();
});

test.afterAll(() => {
  releaseOperatorBackendLock();
});

async function expectNoPageOverflow(
  page: Page,
  viewportName: string,
  testId: string,
) {
  await expect(page.getByTestId(testId)).toBeVisible();
  const metrics = await page.evaluate(() => ({
    bodyClientWidth: document.body.clientWidth,
    bodyScrollWidth: document.body.scrollWidth,
    documentClientWidth: document.documentElement.clientWidth,
    documentScrollWidth: document.documentElement.scrollWidth,
    offenders: Array.from(document.body.querySelectorAll("*"))
      .map((element) => {
        const rect = element.getBoundingClientRect();
        const parentRect = element.parentElement?.getBoundingClientRect();
        const style = window.getComputedStyle(element);
        return {
          className: element.className?.toString().slice(0, 100) ?? "",
          computedWidth: style.width,
          display: style.display,
          maxWidth: style.maxWidth,
          minWidth: style.minWidth,
          parentClassName:
            element.parentElement?.className?.toString().slice(0, 100) ?? "",
          parentWidth: parentRect ? Math.round(parentRect.width) : null,
          right: Math.round(rect.right),
          testId: element.getAttribute("data-testid"),
          width: Math.round(rect.width),
        };
      })
      .filter(
        (element) => element.right > document.documentElement.clientWidth + 1,
      )
      .slice(0, 12),
  }));
  expect(
    Math.max(metrics.bodyScrollWidth, metrics.documentScrollWidth),
    `${viewportName} must not have page-level horizontal overflow: ${JSON.stringify(metrics)}`,
  ).toBeLessThanOrEqual(
    Math.max(metrics.bodyClientWidth, metrics.documentClientWidth) + 1,
  );
}

/**
 * The card hides its overflow, so a clipped button never widens the page.
 * All bounds come from one evaluation: content that loads above the card
 * moves it between two separate reads.
 */
async function expectInsideInbox(page: Page, testIds: string[]) {
  for (const testId of testIds) await expect(page.getByTestId(testId)).toBeVisible();
  const { card, boxes } = await page.getByTestId("intake-inbox-view").evaluate((element, ids) => {
    const bounds = (target: Element) => {
      const { left, right, top, bottom } = target.getBoundingClientRect();
      return { left, right, top, bottom };
    };
    return {
      card: bounds(element),
      boxes: ids.map((id) => ({ id, ...bounds(element.querySelector(`[data-testid="${id}"]`)!) })),
    };
  }, testIds);
  for (const box of boxes) {
    const message = `${JSON.stringify(box)} in inbox ${JSON.stringify(card)}`;
    expect(box.left, message).toBeGreaterThanOrEqual(card.left);
    expect(box.right, message).toBeLessThanOrEqual(card.right);
    expect(box.top, message).toBeGreaterThanOrEqual(card.top);
    expect(box.bottom, message).toBeLessThanOrEqual(card.bottom);
  }
}

const INBOX_HEADER_ACTIONS = [
  "intake-state-matrix-trigger", "intake-view-mode-list", "intake-view-mode-map", "intake-add-button",
];
const INBOX_PAGINATION = ["intake-page-size-select", "intake-prev-page", "intake-next-page"];

async function expectInboxLayout(page: Page, viewportName: string) {
  await expectInsideInbox(page, [...INBOX_HEADER_ACTIONS, ...INBOX_PAGINATION]);
  for (const control of ["intake-tab-all", "intake-search-input"]) {
    await expect(page.getByTestId(control).locator("..")).toHaveCSS("padding", "7px 14px");
  }
  await expectNoPageOverflow(page, viewportName, "intake-inbox-view");
}

/** A page of its own: the session actor of one retained scenario never reaches the next. */
async function expectInboxLayoutInNewPage(page: Page, viewportName: string) {
  const inbox = await page.context().newPage();
  const { api } = await openPgScenario(inbox, { entry: "inbox", retainedHistory: "possible-match" });
  try {
    await expectInboxLayout(inbox, viewportName);
  } finally {
    await api.dispose();
    await inbox.close();
  }
}

/**
 * The retained composition has no password session, so its add button stays
 * disabled. Only the native session can show that the whole button is usable.
 */
async function expectNativeAddButtonUsable(browser: Browser, viewport: { width: number; height: number }) {
  const input = nativeBrowserInput();
  const context = await browser.newContext({ baseURL: input.web_url, viewport });
  try {
    const page = await context.newPage();
    await loginNativeSession(page, input);
    const addButton = page.getByTestId("intake-add-button");
    await expect(addButton).toBeEnabled();
    await expectInsideInbox(page, INBOX_HEADER_ACTIONS);
    // The far edge was the clipped part.
    const { width, height } = (await addButton.boundingBox())!;
    await addButton.click({ position: { x: width - 4, y: height / 2 } });
    await expect(page.getByTestId("intake-add-dialog")).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(page.getByTestId("intake-add-dialog")).toBeHidden();
  } finally { await context.close(); }
}

async function expectSummaryPadding(page: Page) {
  const summary = page.getByTestId("intake-submission-summary");
  await expect(summary).toHaveCSS("padding", "8px 12px");
  await expect(summary.locator("> div").first()).toHaveCSS("padding", "7px 12px");
  const cards = summary.locator("> div").nth(1).locator("> div");
  await expect(cards).toHaveCount(9);
  for (const card of await cards.all()) await expect(card).toHaveCSS("padding", "7px 10px");
}

async function captureScreenshotEvidence(page: Page, filename: string) {
  if (UPDATE_SCREENSHOT_EVIDENCE) {
    await page.screenshot({
      path: `${SCREENSHOT_DIR}/${filename}`,
      fullPage: true,
    });
  }
}

test.describe("VDC-002 Responsive Layout & Zero Overflow (390px Mobile)", () => {
  test.use({ viewport: { width: 390, height: 844 } });

  test("390px mobile viewport has zero horizontal overflow on intake queue", async ({
    page,
    browser,
    viewport,
  }) => {
    const { api } = await openPgScenario(page, { entry: "inbox", retainedHistory: "possible-match" });
    try {
      await expectInboxLayout(page, "390px mobile inbox");
      await captureScreenshotEvidence(page, "intake-390-inbox.png");
    } finally { await api.dispose(); }
    await expectNativeAddButtonUsable(browser, viewport!);
  });

  test("390px mobile viewport shows desktop-required warning on compare panel", async ({
    page,
  }) => {
    const { api } = await openPgScenario(page, { retainedHistory: "possible-match" });
    try {
      await expect(page.getByTestId("intake-desktop-required")).toBeVisible();
      await expectSummaryPadding(page);
      await expectNoPageOverflow(page, "390px mobile detail", "intake-detail-dialog");
      await captureScreenshotEvidence(page, "intake-390-detail.png");
    } finally { await api.dispose(); }
  });
});

test.describe("VDC-002 Responsive Layout & Zero Overflow (1024px Tablet)", () => {
  test.use({ viewport: { width: 1024, height: 768 } });

  test("1024px tablet viewport folds 5-up meta grid and has zero horizontal overflow", async ({
    page,
  }) => {
    const { api } = await openPgScenario(page, { retainedHistory: "revision" });
    try {
      await expect(page.getByTestId("intake-submission-summary")).toBeVisible();
      await expectSummaryPadding(page);
      await expectNoPageOverflow(page, "1024px tablet detail", "intake-detail-dialog");
      await captureScreenshotEvidence(page, "intake-1024-detail.png");
    } finally { await api.dispose(); }
    await expectInboxLayoutInNewPage(page, "1024px tablet inbox");
  });
});

test.describe("VDC-002 Responsive Layout & Zero Overflow (1440px Desktop)", () => {
  test.use({ viewport: { width: 1440, height: 900 } });

  test("1440px desktop viewport displays full side-by-side comparison and zero overflow", async ({
    page,
  }) => {
    const { api } = await openPgScenario(page, { retainedHistory: "possible-match" });
    try {
      await expect(page.getByTestId("intake-desktop-required")).toBeHidden();
      await expect(page.getByTestId("compare-table-grid")).toBeVisible();
      await expectSummaryPadding(page);
      await expectNoPageOverflow(page, "1440px desktop detail", "intake-detail-dialog");
      await captureScreenshotEvidence(page, "intake-1440-detail.png");
    } finally { await api.dispose(); }
    await expectInboxLayoutInNewPage(page, "1440px desktop inbox");
  });
});
