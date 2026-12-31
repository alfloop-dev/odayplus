import { createHash } from "node:crypto";
import AxeBuilder from "@axe-core/playwright";
import { expect, type Page, type Request, type TestInfo } from "@playwright/test";
import { test, loginNativeSession, nativeBrowserInput, submitNativeURL } from "./_intakeScorePg";
import { openOperatorWorkspace } from "./_operatorPersona";
import type { OperatorHeatZone } from "../../apps/web/features/operator/types";

/**
 * Real-CSS geometry guard for the shared Operator header (audit
 * ODP-UI-AUDIT-20261008, F01-F06 / F10). The header must not change with the
 * mounted workspace or data state, must keep the Package 10 sizes, and must
 * not widen the document at any breakpoint edge.
 *
 * ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-2 reconnects here for the parent
 * ODP-P10-REMOTE-VISUAL-APPROVAL-001 remote re-check; these synthetic local
 * browser results are not remote operations evidence or human visual approval.
 *
 * ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-3 also reconnects here for the parent
 * card with offline synthetic verification of /operator?ws=network&tab=radar vs
 * /operator?ws=network&tab=listings at 390/1024/1440px and inbox stage
 * filter/clear/reset URL retention; never remote evidence or visual approval.
 */
const WORKSPACES = ["today", "store", "growth", "network", "govern"] as const;
const WIDTHS = [390, 1024, 1240, 1241, 1279, 1280, 1440, 1920] as const;

type HeaderGeometry = {
  badgeFontSize: string;
  badgeHeight: number;
  buttonFontFamily: string;
  consoleFontFamily: string;
  docScrollWidth: number;
  headerHeight: number;
  innerBoxSizing: string;
  innerWidth: number;
  innerX: number;
  offscreenControls: string[];
  viewport: number;
};

// This function is self-contained because Playwright serializes it into
// the browser. The controlled CSS comparison temporarily swaps child Nodes
// and restores the same Nodes before yielding to React's next task.
function measureHeaderInDocument(compareWithGate: boolean): {
  current: HeaderGeometry; gated?: HeaderGeometry;
} {
  const measure = (): HeaderGeometry => {
    const header = document.querySelector<HTMLElement>('[data-screen-label="Top Navigation"]');
    const inner = document.querySelector<HTMLElement>('[data-testid="operator-topbar-inner"]');
    const badge = document.querySelector<HTMLElement>('[data-testid="operator-environment-badge"]');
    const consoleRoot = document.querySelector<HTMLElement>('[data-testid="operator-console"]');
    if (!header || !inner || !badge || !consoleRoot) throw new Error("operator header not rendered");
    const viewport = document.documentElement.clientWidth;
    const offscreenControls = Array.from(header.querySelectorAll<HTMLElement>("button, a, input"))
      .filter((element) => element.offsetParent !== null && !element.closest("nav"))
      .filter((element) => {
        const rect = element.getBoundingClientRect();
        return rect.left < -0.5 || rect.right > viewport + 0.5;
      })
      .map((element) => element.textContent?.trim() || element.getAttribute("aria-label") || element.tagName);
    const round = (value: number) => Math.round(value * 100) / 100;
    return {
      badgeFontSize: getComputedStyle(badge).fontSize,
      badgeHeight: round(badge.getBoundingClientRect().height),
      buttonFontFamily: getComputedStyle(header.querySelector("button") as HTMLElement).fontFamily,
      consoleFontFamily: getComputedStyle(consoleRoot).fontFamily,
      docScrollWidth: document.documentElement.scrollWidth,
      headerHeight: round(header.getBoundingClientRect().height),
      innerBoxSizing: getComputedStyle(inner).boxSizing,
      innerWidth: round(inner.getBoundingClientRect().width),
      innerX: round(inner.getBoundingClientRect().x),
      offscreenControls,
      viewport,
    };
  };
  const current = measure();
  if (!compareWithGate) return { current };
  const main = document.querySelector('[data-testid="operator-console"] > main');
  if (!main) throw new Error("operator workspace not rendered");
  const originalChildren = Array.from(main.childNodes);
  const gate = document.createElement("section");
  gate.dataset.testid = "operator-data-unavailable";
  gate.dataset.status = "error";
  try {
    main.replaceChildren(gate);
    return { current, gated: measure() };
  } finally {
    main.replaceChildren(...originalChildren);
  }
}

async function measureHeader(page: Page): Promise<HeaderGeometry> {
  return (await page.evaluate(measureHeaderInDocument, false)).current;
}

// Shared measurement for keyboard focus at the page top and after scrolling.
// Self-contained because Playwright serializes it into the browser.
function measureWorkspaceFocusInDocument(element: Element) {
  const box = element.getBoundingClientRect();
  const scroller = element.closest("nav")!;
  const navBox = scroller.getBoundingClientRect();
  const clip = { left: Math.max(0, navBox.left), top: Math.max(0, navBox.top),
    right: Math.min(innerWidth, navBox.right), bottom: Math.min(innerHeight, navBox.bottom) };
  const hit = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
  return {
    text: element.textContent, scrollLeft: scroller.scrollLeft, scrollY: window.scrollY,
    headerTop: element.closest("header")!.getBoundingClientRect().top,
    rootPadding: getComputedStyle(document.documentElement).scrollPaddingTop,
    box: { left: box.left, right: box.right, top: box.top, bottom: box.bottom }, clip,
    fullyVisible: box.width > 0 && box.height > 0 && box.left >= clip.left - 0.5
      && box.right <= clip.right + 0.5 && box.top >= clip.top - 0.5 && box.bottom <= clip.bottom + 0.5,
    centerHit: hit === element || element.contains(hit),
  };
}

// Shared measurement of the keyboard focus ring on the active element. Reads
// the painted ring box, not the control box: a ring outside a scroll container
// is clipped even when the control itself is fully visible.
// Self-contained because Playwright serializes it into the browser.
function measureFocusRingInDocument() {
  const element = document.activeElement as HTMLElement;
  const style = getComputedStyle(element);
  const outlineWidth = parseFloat(style.outlineWidth);
  const reach = outlineWidth + parseFloat(style.outlineOffset);
  const box = element.getBoundingClientRect();
  const ring = { left: box.left - reach, top: box.top - reach, right: box.right + reach, bottom: box.bottom + reach };
  const clippedBy: string[] = [];
  const clip = (name: string, area: { left: number; top: number; right: number; bottom: number }) => {
    if (ring.left < area.left - 0.5 || ring.top < area.top - 0.5
      || ring.right > area.right + 0.5 || ring.bottom > area.bottom + 0.5) clippedBy.push(name);
  };
  clip("viewport", { left: 0, top: 0, right: document.documentElement.clientWidth, bottom: innerHeight });
  const header = document.querySelector('[data-screen-label="Top Navigation"]')!.getBoundingClientRect();
  if (ring.top < header.bottom - 0.5) clippedBy.push("sticky header");
  for (let node = element.parentElement; node && node !== document.body; node = node.parentElement) {
    const overflow = getComputedStyle(node);
    if (overflow.overflowX === "visible" && overflow.overflowY === "visible") continue;
    const outer = node.getBoundingClientRect();
    const left = outer.left + node.clientLeft;
    const top = outer.top + node.clientTop;
    clip(node.getAttribute("aria-label") ?? node.getAttribute("data-testid") ?? node.tagName,
      { left, top, right: left + node.clientWidth, bottom: top + node.clientHeight });
  }
  const parse = (color: string) => {
    const [r, g, b, a = 1] = color.match(/[\d.]+/g)!.map(Number);
    return [r, g, b, a];
  };
  // Composite background colours from the page up; controls here have no
  // background images, so this is the colour painted beside the ring.
  const background = (node: Element | null): number[] => {
    if (!node) return [255, 255, 255];
    const below = background(node.parentElement);
    const [r, g, b, a] = parse(getComputedStyle(node).backgroundColor);
    return [r, g, b].map((channel, index) => channel * a + below[index] * (1 - a));
  };
  const luminance = (rgb: number[]) => {
    const [r, g, b] = rgb.map((channel) => channel / 255)
      .map((channel) => (channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4));
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const contrast = (first: number[], second: number[]) => {
    const [light, dark] = [luminance(first), luminance(second)].sort((a, b) => b - a);
    return (light + 0.05) / (dark + 0.05);
  };
  const outline = parse(style.outlineColor);
  return {
    focusVisible: element.matches(":focus-visible"),
    outlineStyle: style.outlineStyle, outlineWidth, outlineColor: style.outlineColor, outlineAlpha: outline[3],
    outlineOffset: style.outlineOffset,
    box: { left: box.left, top: box.top, right: box.right, bottom: box.bottom }, ring, clippedBy,
    // The ring touches the control on one side and its surroundings on the other.
    minContrast: Math.min(contrast(outline, background(element)), contrast(outline, background(element.parentElement))),
  };
}

async function openWorkspace(page: Page, workspace: string) {
  await openOperatorWorkspace(page, workspace);
  await expect(page.getByTestId("operator-topbar-inner")).toBeVisible();
  await expect(page.locator('[data-testid="operator-console"] > main')).not.toBeEmpty();
}

// ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-7 reconnects here for the parent
// ODP-P10-REMOTE-VISUAL-APPROVAL-001: local synthetic keyboard evidence only,
// never Staging evidence or human visual approval.
type RingWorkspace = "govern" | "growth";
const RING_WIDTHS: readonly number[] = [390, 1440];
const INVITE_MODAL_WIDTHS: readonly number[] = [390, 1024, 1440];
const EVIDENCE_CHIP = 'section[aria-label="隨附證據"] button[aria-pressed]';
const RING_CONTROLS: Record<RingWorkspace, ReadonlyArray<{ kind: string; selector: string }>> = {
  govern: [
    { kind: "tab", selector: '[data-testid^="governance-tab-"]' },
    { kind: "evidenceChip", selector: EVIDENCE_CHIP },
  ],
  growth: [
    { kind: "entryCard", selector: 'a[data-testid^="growth-entry-"]' },
    { kind: "tab", selector: 'a[data-testid^="growth-tab-"]' },
    { kind: "actionCard", selector: "a[data-growth-item-id]" },
  ],
};

// Computed values recorded from the stylesheet before the focus rings were
// split out: separating :focus-visible must not restyle hover or selection.
const HOVER_AND_SELECTED = {
  govern: {
    governTabHover: { color: "rgb(15, 23, 42)", background: "rgba(0, 0, 0, 0)", border: "rgb(15, 23, 42)", borderWidth: "0px",
      underline: "2px rgba(0, 0, 0, 0)", shadow: "none", outline: "none" },
    governTabSelected: { color: "rgb(46, 58, 151)", background: "rgba(0, 0, 0, 0)", border: "rgb(46, 58, 151)", borderWidth: "0px",
      underline: "2px rgb(46, 58, 151)", shadow: "none", outline: "none" },
    chipHover: { color: "rgb(19, 94, 107)", background: "rgb(226, 244, 246)", border: "rgb(19, 94, 107)", borderWidth: "0px",
      underline: "0px rgb(19, 94, 107)", shadow: "none", outline: "solid" },
    chipSelected: { color: "rgb(19, 94, 107)", background: "rgb(226, 244, 246)", border: "rgb(19, 94, 107)", borderWidth: "0px",
      underline: "0px rgb(19, 94, 107)", shadow: "none", outline: "none" },
  },
  growth: {
    entryCardHover: { color: "rgb(28, 35, 51)", background: "rgb(255, 255, 255)", border: "rgb(185, 196, 238)", borderWidth: "1px",
      underline: "1px rgb(185, 196, 238)", shadow: "rgba(18, 24, 58, 0.07) 0px 4px 14px 0px", outline: "none" },
    growthTabHover: { color: "rgb(46, 58, 151)", background: "rgba(0, 0, 0, 0)", border: "rgb(46, 58, 151)", borderWidth: "0px",
      underline: "2px rgba(0, 0, 0, 0)", shadow: "none", outline: "none" },
    growthTabSelected: { color: "rgb(46, 58, 151)", background: "rgba(0, 0, 0, 0)", border: "rgb(46, 58, 151)", borderWidth: "0px",
      underline: "2px rgb(46, 58, 151)", shadow: "none", outline: "none" },
    actionCardHover: { color: "rgb(28, 35, 51)", background: "rgb(255, 255, 255)", border: "rgb(185, 196, 238)", borderWidth: "1px",
      underline: "1px rgb(185, 196, 238)", shadow: "none", outline: "none" },
    actionCardSelected: { color: "rgb(28, 35, 51)", background: "rgb(241, 244, 253)", border: "rgb(185, 196, 238)", borderWidth: "1px",
      underline: "1px rgb(185, 196, 238)", shadow: "none", outline: "none" },
  },
};

async function expectHoverAndSelectedUnchanged(page: Page, workspace: RingWorkspace, width: number, testInfo: TestInfo) {
  // The synthetic data must supply every control: absence is a failure, not a pass.
  for (const { selector } of RING_CONTROLS[workspace]) {
    await expect(page.locator(selector).first()).toBeVisible({ timeout: 30_000 });
  }
  const appearance = (selector: string) => page.locator(selector).first().evaluate((element) => {
    const style = getComputedStyle(element);
    return { color: style.color, background: style.backgroundColor, border: style.borderTopColor,
      borderWidth: style.borderTopWidth, underline: `${style.borderBottomWidth} ${style.borderBottomColor}`,
      shadow: style.boxShadow, outline: style.outlineStyle };
  });
  const hovered = async (selector: string) => {
    await page.locator(selector).first().hover();
    // Entry cards transition over 120ms; finish running transitions first.
    await page.locator(selector).first().evaluate((element) =>
      Promise.all(element.getAnimations().map((animation) => animation.finished)));
    return appearance(selector);
  };
  const observed: Record<string, Awaited<ReturnType<typeof appearance>>> = {};
  if (workspace === "govern") {
    observed.governTabHover = await hovered('[data-testid^="governance-tab-"]:not([aria-current])');
    observed.governTabSelected = await appearance('[data-testid^="governance-tab-"][aria-current="page"]');
    observed.chipHover = await hovered(EVIDENCE_CHIP);
    await page.locator(EVIDENCE_CHIP).first().click();
    await page.mouse.move(0, 0);
    const selected = 'section[aria-label="隨附證據"] button[aria-pressed="true"]';
    await expect(page.locator(selected)).toHaveCount(1);
    observed.chipSelected = await appearance(selected);
  } else {
    observed.entryCardHover = await hovered('a[data-testid^="growth-entry-"]');
    observed.growthTabHover = await hovered('a[data-testid^="growth-tab-"]:not([aria-current])');
    observed.growthTabSelected = await appearance('a[data-testid^="growth-tab-"][aria-current="page"]');
    observed.actionCardHover = await hovered('a[data-growth-item-id]:not([aria-current])');
    await page.mouse.move(0, 0);
    observed.actionCardSelected = await appearance('a[data-growth-item-id][aria-current="true"]');
  }
  await testInfo.attach(`hover-selected-${workspace}-${width}.json`, {
    body: JSON.stringify(observed, null, 2), contentType: "application/json",
  });
  expect(observed, `${workspace} hover and selected appearance at ${width}px`).toEqual(HOVER_AND_SELECTED[workspace]);
}

async function expectKeyboardFocusRings(page: Page, workspace: RingWorkspace, width: number, testInfo: TestInfo) {
  const controls = RING_CONTROLS[workspace];
  await page.evaluate(() => document.fonts.ready);
  const expected: Record<string, number> = {};
  for (const { kind, selector } of controls) expected[kind] = await page.locator(selector).count();
  const total = Object.values(expected).reduce((sum, count) => sum + count, 0);

  // Only the starting point is set by script; every measured control is
  // reached with a real Tab key press.
  await page.getByRole("textbox", { name: "Global search" }).focus();
  const measured: Array<{ kind: string; name: string } & ReturnType<typeof measureFocusRingInDocument>> = [];
  for (let press = 0; press < 120 && measured.length < total; press++) {
    await page.keyboard.press("Tab");
    // Let native focus scrolling and style transitions settle.
    await page.evaluate(() => new Promise<void>((resolve) => {
      requestAnimationFrame(() => requestAnimationFrame(() => resolve()));
    }));
    const reached = await page.evaluate((targets) => {
      const active = document.activeElement;
      const target = targets.find(({ selector }) => active?.matches(selector));
      return target ? { kind: target.kind, name: active!.textContent!.trim().slice(0, 40) } : null;
    }, controls);
    if (!reached) continue;
    measured.push({ ...reached, ...await page.evaluate(measureFocusRingInDocument) });
    if (measured.filter(({ kind }) => kind === reached.kind).length === 1) {
      await testInfo.attach(`focus-ring-${workspace}-${reached.kind}-${width}`, {
        body: await page.screenshot(), contentType: "image/png",
      });
    }
  }
  await testInfo.attach(`focus-ring-${workspace}-${width}.json`, {
    body: JSON.stringify({ expected, measured }, null, 2), contentType: "application/json",
  });
  const reachedCounts = Object.fromEntries(controls.map(({ kind }) =>
    [kind, measured.filter((entry) => entry.kind === kind).length]));
  expect(reachedCounts, "every control must be reachable with Tab").toEqual(expected);
  const defects = measured.filter((entry) => !(entry.focusVisible && entry.outlineStyle === "solid"
    && entry.outlineWidth >= 2 && entry.outlineColor === "rgb(46, 58, 151)"
    && entry.minContrast >= 3 && entry.clippedBy.length === 0))
    .map(({ kind, name, outlineStyle, outlineWidth, outlineColor, minContrast, clippedBy, box }) =>
      ({ kind, name, outlineStyle, outlineWidth, outlineColor, minContrast, clippedBy, box }));
  // Soft: one run reports both workspaces, and any defect still fails the case.
  expect.soft(defects, `${workspace} missing, faint or clipped keyboard focus rings at ${width}px`).toEqual([]);
}

// ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-13 reconnects here for the parent
// ODP-P10-REMOTE-VISUAL-APPROVAL-001: local synthetic GovernanceWorkspace
// invited-credentials modal geometry and controlled-clipboard verification
// only; never remote evidence, F11/VDC/tier2 closure, or visual approval.
async function expectGovernanceInvitedCredentialsModalLayout(page: Page, width: number, testInfo: TestInfo) {
  const syntheticUsername = "synthetic-governance-operator-long-username-20261226";
  const syntheticInvitationId = "inv-71b983f0-236b-441d-a586-bf7c6ea227d3-synthetic-handoff";
  const syntheticExpiresAt = "2026-12-27T16:00:00Z";
  const syntheticToken = "SynTestInvToken_0123456789_ABCDEFGHIJKLMNOP";
  expect(syntheticToken).toMatch(/^[A-Za-z0-9_-]{43}$/);
  const expectedClipboardText = [
    `Invitation ID: ${syntheticInvitationId}`,
    `Username: ${syntheticUsername}`,
    `Token: ${syntheticToken}`,
    `Expires: ${syntheticExpiresAt}`,
  ].join("\n");

  const usersApiPattern = /\/api\/v1\/operator\/users(\/(roles|audit-trail|invite))?(\?.*)?$/;
  let userListReads = 0;
  let invitePosts = 0;

  await page.route(usersApiPattern, async (route) => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    if (pathname === "/api/v1/operator/users/roles") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          roles: [{ role_id: "operations_manager", label: "營運主管", description: "全域監控" }],
          count: 1,
        }),
      });
      return;
    }
    if (pathname === "/api/v1/operator/users/audit-trail") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ events: [], count: 0 }),
      });
      return;
    }
    if (pathname === "/api/v1/operator/users/invite" && request.method() === "POST") {
      const payload = request.postDataJSON() as Record<string, unknown>;
      expect(payload.username).toBe(syntheticUsername);
      expect(payload).not.toHaveProperty("initialPassword");
      expect(payload).not.toHaveProperty("initial_password");
      invitePosts += 1;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          status: "invited",
          token: syntheticToken,
          invitation_id: syntheticInvitationId,
          expires_at: syntheticExpiresAt,
        }),
      });
      return;
    }
    if (pathname === "/api/v1/operator/users" && request.method() === "GET") {
      userListReads += 1;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          users: [
            {
              subject_id: "synthetic-ops-lead",
              name: "營運主管",
              email: "synthetic-ops@example.invalid",
              roles: ["operations_manager"],
              scope: {
                tenant_id: "tenant-default",
                brand_ids: ["brand-a"],
                region_ids: ["region-north"],
                store_ids: [],
                clearance: "CONFIDENTIAL",
              },
              status: "active",
            },
          ],
        }),
      });
      return;
    }
    await route.continue();
  });

  try {
    await page.goto("/operator?ws=govern&tab=userManagement");
    await expect(page.getByTestId("governance-workspace")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("user-role-management-controller")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("user-row-synthetic-ops-lead")).toBeVisible({ timeout: 30_000 });

    await page.getByTestId("add-user-button").click();
    await page.getByTestId("edit-subject-id-input").fill(syntheticUsername);
    await page.getByTestId("edit-name-input").fill("合成治理受邀者");
    await page.getByTestId("edit-email-input").fill("synthetic-invitee@example.invalid");
    await page.locator("#user-role-audit-reason").fill("隔離合成資料重現一次性邀請憑證視窗幾何回歸");
    await page.getByTestId("save-user-roles-submit").click();

    await expect(page.getByTestId("invited-credentials-modal")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByRole("dialog", { name: "邀請已建立（一次性邀請憑證）" })).toBeVisible();
    await page.evaluate(() => document.fonts.ready);

    // Return only numeric geometry and booleans; never echo token contents.
    const geometry = await page.evaluate(
      ({ token, username, invitationId }) => {
        const round = (v: number) => Math.round(v * 100) / 100;
        const modal = document.querySelector<HTMLElement>('[data-testid="invited-credentials-modal"]');
        const dialog = modal?.querySelector<HTMLElement>('[role="dialog"]') ?? null;
        const tokenEl = modal?.querySelector<HTMLElement>('[data-testid="invited-password-display"]') ?? null;
        const copyBtn = modal?.querySelector<HTMLButtonElement>('[data-testid="copy-password-button"]') ?? null;
        const closeBtn = modal?.querySelector<HTMLButtonElement>('[data-testid="close-credentials-modal"]') ?? null;
        const card = copyBtn?.parentElement ?? null;
        const summary = Array.from(dialog?.querySelectorAll("p") ?? []).find((p) => p.querySelector("strong")) ?? null;
        if (!modal || !dialog || !tokenEl || !copyBtn || !closeBtn || !card || !summary) {
          throw new Error("invited credentials modal structure incomplete");
        }

        const vpWidth = document.documentElement.clientWidth;
        const vpHeight = window.innerHeight;
        const dialogRect = dialog.getBoundingClientRect();
        const cardRect = card.getBoundingClientRect();
        const tokenRect = tokenEl.getBoundingClientRect();
        const copyRect = copyBtn.getBoundingClientRect();
        const closeRect = closeBtn.getBoundingClientRect();

        const boxFits = (inner: DOMRect, outer: { left: number; right: number; top: number; bottom: number }) =>
          inner.width > 0 && inner.height > 0 &&
          inner.left >= outer.left - 0.5 && inner.right <= outer.right + 0.5 &&
          inner.top >= outer.top - 0.5 && inner.bottom <= outer.bottom + 0.5;
        const vpBox = { left: 0, right: vpWidth, top: 0, bottom: vpHeight };
        const centerHit = (el: HTMLElement, rect: DOMRect) => {
          const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
          return hit === el || el.contains(hit);
        };
        const nonEmptyTextRects = (el: Element) => {
          const range = document.createRange();
          range.selectNodeContents(el);
          return Array.from(range.getClientRects()).filter((r) => r.width > 0.1 && r.height > 0.1);
        };

        const tokenTextRects = nonEmptyTextRects(tokenEl);
        const tokenLines = new Set(tokenTextRects.map((r) => Math.round(r.top / 2))).size;
        const summaryRects = nonEmptyTextRects(summary);
        const summaryText = summary.textContent ?? "";
        const tokenText = tokenEl.textContent ?? "";
        const overlapsTokenDisplay =
          copyRect.left < tokenRect.right - 0.5 &&
          copyRect.right > tokenRect.left + 0.5 &&
          copyRect.top < tokenRect.bottom - 0.5 &&
          copyRect.bottom > tokenRect.top + 0.5;

        return {
          viewport: { width: vpWidth, height: vpHeight },
          docScrollWidth: document.documentElement.scrollWidth,
          dialog: {
            left: round(dialogRect.left),
            right: round(dialogRect.right),
            top: round(dialogRect.top),
            bottom: round(dialogRect.bottom),
            width: round(dialogRect.width),
            height: round(dialogRect.height),
            clientWidth: dialog.clientWidth,
            scrollWidth: dialog.scrollWidth,
            insideViewport: boxFits(dialogRect, vpBox),
          },
          tokenCard: {
            left: round(cardRect.left),
            right: round(cardRect.right),
            top: round(cardRect.top),
            bottom: round(cardRect.bottom),
            width: round(cardRect.width),
            height: round(cardRect.height),
            insideDialog: boxFits(cardRect, dialogRect),
          },
          tokenDisplay: {
            left: round(tokenRect.left),
            right: round(tokenRect.right),
            top: round(tokenRect.top),
            bottom: round(tokenRect.bottom),
            width: round(tokenRect.width),
            height: round(tokenRect.height),
            lineCount: tokenLines,
            textIntact: tokenText === token,
            tokenLength: tokenText.length,
            allGlyphsInsideCard: tokenTextRects.length > 0 && tokenTextRects.every((r) => boxFits(r, cardRect)),
            allGlyphsInsideDialog: tokenTextRects.length > 0 && tokenTextRects.every((r) => boxFits(r, dialogRect)),
            allGlyphsInsideViewport: tokenTextRects.length > 0 && tokenTextRects.every((r) => boxFits(r, vpBox)),
          },
          summary: {
            usernamePresent: summaryText.includes(username),
            invitationIdPresent: summaryText.includes(invitationId),
            allGlyphsInsideDialog:
              summaryRects.length > 0 &&
              summaryRects.every((r) => r.left >= dialogRect.left - 0.5 && r.right <= dialogRect.right + 0.5),
            allGlyphsInsideViewport:
              summaryRects.length > 0 &&
              summaryRects.every((r) => r.left >= -0.5 && r.right <= vpWidth + 0.5),
          },
          copyButton: {
            left: round(copyRect.left),
            right: round(copyRect.right),
            top: round(copyRect.top),
            bottom: round(copyRect.bottom),
            width: round(copyRect.width),
            height: round(copyRect.height),
            insideCard: boxFits(copyRect, cardRect),
            insideDialog: boxFits(copyRect, dialogRect),
            insideViewport: boxFits(copyRect, vpBox),
            centerHit: centerHit(copyBtn, copyRect),
            overlapsTokenDisplay,
          },
          closeButton: {
            left: round(closeRect.left),
            right: round(closeRect.right),
            top: round(closeRect.top),
            bottom: round(closeRect.bottom),
            width: round(closeRect.width),
            height: round(closeRect.height),
            insideDialog: boxFits(closeRect, dialogRect),
            insideViewport: boxFits(closeRect, vpBox),
            centerHit: centerHit(closeBtn, closeRect),
          },
          layoutMode: copyRect.top >= tokenRect.bottom - 0.5 ? "stacked" : "side-by-side",
        };
      },
      { token: syntheticToken, username: syntheticUsername, invitationId: syntheticInvitationId },
    );

    await testInfo.attach(`governance-invite-modal-${width}.json`, {
      body: JSON.stringify(
        { scope: "offline-synthetic-only", notRemoteVisualApproval: true, invitePosts, geometry },
        null,
        2,
      ),
      contentType: "application/json",
    });

    expect(invitePosts).toBe(1);
    expect(geometry.docScrollWidth, `document horizontal overflow at ${width}px`).toBeLessThanOrEqual(width);
    expect(geometry.dialog.insideViewport, `dialog inside viewport at ${width}px`).toBe(true);
    expect(geometry.dialog.scrollWidth, `dialog horizontal overflow at ${width}px`).toBeLessThanOrEqual(
      geometry.dialog.clientWidth + 1,
    );
    expect(geometry.tokenCard.insideDialog, `token card inside dialog at ${width}px`).toBe(true);
    expect(geometry.tokenDisplay.textIntact, `token text intact at ${width}px`).toBe(true);
    expect(geometry.tokenDisplay.tokenLength).toBe(43);
    expect(geometry.tokenDisplay.allGlyphsInsideCard, `token glyphs inside card at ${width}px`).toBe(true);
    expect(geometry.tokenDisplay.allGlyphsInsideDialog, `token glyphs inside dialog at ${width}px`).toBe(true);
    expect(geometry.tokenDisplay.allGlyphsInsideViewport, `token glyphs inside viewport at ${width}px`).toBe(true);
    expect(geometry.summary.usernamePresent, `username visible at ${width}px`).toBe(true);
    expect(geometry.summary.invitationIdPresent, `invitationId visible at ${width}px`).toBe(true);
    expect(geometry.summary.allGlyphsInsideDialog, `summary glyphs inside dialog at ${width}px`).toBe(true);
    expect(geometry.summary.allGlyphsInsideViewport, `summary glyphs inside viewport at ${width}px`).toBe(true);
    expect(geometry.copyButton.insideCard, `copy button inside card at ${width}px`).toBe(true);
    expect(geometry.copyButton.insideDialog, `copy button inside dialog at ${width}px`).toBe(true);
    expect(geometry.copyButton.insideViewport, `copy button inside viewport at ${width}px`).toBe(true);
    expect(geometry.copyButton.centerHit, `copy button center hit at ${width}px`).toBe(true);
    expect(geometry.copyButton.overlapsTokenDisplay, `copy button overlaps token at ${width}px`).toBe(false);
    expect(geometry.closeButton.insideDialog, `close button inside dialog at ${width}px`).toBe(true);
    expect(geometry.closeButton.insideViewport, `close button inside viewport at ${width}px`).toBe(true);
    expect(geometry.closeButton.centerHit, `close button center hit at ${width}px`).toBe(true);
    if (width <= 390) {
      expect(geometry.layoutMode, "390px token card must stack copy button below token").toBe("stacked");
    }

    const modalAxe = await new AxeBuilder({ page }).include('[data-testid="invited-credentials-modal"]').analyze();
    expect(
      modalAxe.violations.map((rule) => [rule.id, rule.nodes.map((node) => node.target)]),
      `invited credentials modal axe violations at ${width}px`,
    ).toEqual([]);

    const clipboardState = await page.evaluate(() => {
      const ownDesc = Object.getOwnPropertyDescriptor(navigator, "clipboard");
      const key = "__odpInviteClipboardProbe";
      (window as unknown as Record<string, unknown>)[key] = {
        hadOwn: Boolean(ownDesc),
        ownDesc,
        calls: 0,
        matchedExpected: false,
        capturedLength: 0,
      };
      return true;
    });
    expect(clipboardState).toBe(true);

    try {
      // 1. Controlled clipboard rejection path
      await page.evaluate(() => {
        Object.defineProperty(navigator, "clipboard", {
          configurable: true,
          value: {
            writeText: async () => {
              throw new Error("Synthetic clipboard denied");
            },
          },
        });
      });
      await page.getByTestId("copy-password-button").click();
      await expect(page.getByTestId("copy-password-error")).toBeVisible();
      await expect(page.getByTestId("copy-password-error")).toContainText("無法複製邀請");
      await expect(page.getByTestId("copy-password-button")).not.toHaveText("已複製 ✓");
      const afterReject = await page.evaluate((expected) => {
        const text = document.querySelector('[data-testid="invited-password-display"]')?.textContent ?? "";
        const close = document.querySelector<HTMLElement>('[data-testid="close-credentials-modal"]');
        const rect = close?.getBoundingClientRect();
        const hit = rect ? document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2) : null;
        return {
          tokenIntact: text === expected,
          docScrollWidth: document.documentElement.scrollWidth,
          closeCenterHit: Boolean(close && (hit === close || close.contains(hit))),
        };
      }, syntheticToken);
      expect(afterReject.tokenIntact).toBe(true);
      expect(afterReject.docScrollWidth).toBeLessThanOrEqual(width);
      expect(afterReject.closeCenterHit).toBe(true);

      // 2. Controlled clipboard success path (never returns token string to Node)
      await page.evaluate((expected) => {
        const probe = (window as unknown as Record<string, {
          calls: number; matchedExpected: boolean; capturedLength: number;
        }>).__odpInviteClipboardProbe;
        probe.calls = 0;
        probe.matchedExpected = false;
        probe.capturedLength = 0;
        Object.defineProperty(navigator, "clipboard", {
          configurable: true,
          value: {
            writeText: async (text: string) => {
              probe.calls += 1;
              probe.capturedLength = text.length;
              probe.matchedExpected = text === expected;
            },
          },
        });
      }, expectedClipboardText);
      await page.getByTestId("copy-password-button").click();
      await expect(page.getByTestId("copy-password-button")).toHaveText("已複製 ✓");
      await expect(page.getByTestId("copy-password-error")).toHaveCount(0);
      const copyResult = await page.evaluate(() => {
        const probe = (window as unknown as Record<string, {
          calls: number; matchedExpected: boolean; capturedLength: number;
        }>).__odpInviteClipboardProbe;
        return {
          calls: probe.calls,
          matchedExpected: probe.matchedExpected,
          capturedLength: probe.capturedLength,
        };
      });
      expect(copyResult).toEqual({
        calls: 1,
        matchedExpected: true,
        capturedLength: expectedClipboardText.length,
      });

      // 3. Close and one-time clearance path
      const readsBeforeClose = userListReads;
      await page.getByTestId("close-credentials-modal").click();
      await expect(page.getByTestId("invited-credentials-modal")).toHaveCount(0);
      await expect(page.getByTestId("invited-password-display")).toHaveCount(0);
      expect(
        await page.evaluate((token) => document.body.innerText.includes(token), syntheticToken),
        "token must be cleared from DOM after closing modal",
      ).toBe(false);
      await expect(page.getByTestId(`user-row-${syntheticUsername}`)).toHaveCount(0);
      await expect.poll(() => userListReads).toBeGreaterThan(readsBeforeClose);
    } finally {
      await page.evaluate(() => {
        const key = "__odpInviteClipboardProbe";
        const store = window as unknown as Record<string, {
          hadOwn: boolean; ownDesc?: PropertyDescriptor;
        } | undefined>;
        const probe = store[key];
        if (probe) {
          if (probe.hadOwn && probe.ownDesc) {
            Object.defineProperty(navigator, "clipboard", probe.ownDesc);
          } else {
            delete (navigator as unknown as Record<string, unknown>).clipboard;
          }
          delete store[key];
        }
      });
    }
  } finally {
    await page.unroute(usersApiPattern);
  }
}

// ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-15 reconnects here for the parent
// ODP-P10-REMOTE-VISUAL-APPROVAL-001 (PR #2152 section 7): offline synthetic
// layout, heading hierarchy, and Gantt ARIA/contrast regression assertions
// only; never remote evidence, F11/VDC/tier2 closure, or visual approval.
async function expectHeatZoneCompositionLayout(page: Page, width: number, testInfo: TestInfo) {
  const proposalId = "prop-synth-merge-001";
  const syntheticProposal = {
    proposal_id: proposalId,
    zone_id: "HZ-SYNTH-MERGED-01",
    tenant_id: "tenant-a",
    composition_kind: "MERGED",
    member_cell_ids: ["8828308281fffff", "8828308283fffff"],
    member_count: 2,
    parent_zone_id: null,
    ndcg_gain: 0.042,
    cannibalization_variance_reduction: 0.185,
    correlation_rho: 0.87,
    disconnect_index: 0.12,
    confidence: 0.91,
    model_version: "hz-comp-v3.1",
    policy_version_id: "hz-policy-v1",
    status: "PROPOSED",
    reasons: ["合成資料：相鄰單元需求高度相關且具吸收證據"],
    warnings: [],
    created_at: "2026-12-26T00:00:00Z",
  };

  let previewCalls = 0;
  let approveCalls = 0;
  let rejectCalls = 0;
  let lastApproveNotes: string | undefined;
  let lastRejectReason: string | undefined;

  const proposalsPattern = /\/api\/v1\/heatzones\/merge-split\/proposals(\/.*)?(\?.*)?$/;
  await page.route(proposalsPattern, async (route) => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    if (request.method() === "GET" && pathname === "/api/v1/heatzones/merge-split/proposals") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ items: [syntheticProposal] }),
      });
      return;
    }
    if (request.method() === "POST" && pathname === `/api/v1/heatzones/merge-split/proposals/${proposalId}/preview`) {
      previewCalls += 1;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          proposal: syntheticProposal,
          current_active_compositions: [{ zone_id: "HZ-01" }, { zone_id: "HZ-02" }],
          proposed_zone_id: syntheticProposal.zone_id,
          proposed_kind: "MERGED",
          proposed_member_cells: syntheticProposal.member_cell_ids,
          expected_ndcg_gain: syntheticProposal.ndcg_gain,
          expected_cannibalization_variance_reduction: syntheticProposal.cannibalization_variance_reduction,
          correlation_rho: syntheticProposal.correlation_rho,
          disconnect_index: syntheticProposal.disconnect_index,
          confidence: syntheticProposal.confidence,
        }),
      });
      return;
    }
    if (request.method() === "POST" && pathname === `/api/v1/heatzones/merge-split/proposals/${proposalId}/approve`) {
      approveCalls += 1;
      const body = request.postDataJSON() as { notes?: string } | null;
      lastApproveNotes = body?.notes;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ status: "approved" }),
      });
      return;
    }
    if (request.method() === "POST" && pathname === `/api/v1/heatzones/merge-split/proposals/${proposalId}/reject`) {
      rejectCalls += 1;
      const body = request.postDataJSON() as { reason?: string } | null;
      lastRejectReason = body?.reason;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ status: "rejected" }),
      });
      return;
    }
    await route.continue();
  });

  try {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.evaluate(() => sessionStorage.setItem("oday.operator.role", "expansion-manager"));
    await page.goto("/operator?ws=network&tab=composition");
    await expect(page.getByTestId("heatzone-merge-split-panel")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("proposal-detail")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("btn-preview-proposal")).toBeVisible({ timeout: 30_000 });
    await page.evaluate(() => document.fonts.ready);

    const bounds = await page.evaluate(() => {
      const vpWidth = document.documentElement.clientWidth;
      const docScrollWidth = document.documentElement.scrollWidth;
      const buttons = ["btn-preview-proposal", "btn-open-approve", "btn-open-reject"].map((id) => {
        const el = document.querySelector<HTMLElement>(`[data-testid="${id}"]`);
        if (!el) throw new Error(`missing button ${id}`);
        const rect = el.getBoundingClientRect();
        return { id, left: rect.left, right: rect.right, width: rect.width };
      });
      return { vpWidth, docScrollWidth, buttons };
    });

    expect(bounds.docScrollWidth, `HeatZone composition overflow at ${width}px`).toBeLessThanOrEqual(width);
    for (const button of bounds.buttons) {
      expect(button.width, `${button.id} width at ${width}px`).toBeGreaterThan(0);
      expect(button.left, `${button.id} left at ${width}px`).toBeGreaterThanOrEqual(0);
      expect(button.right, `${button.id} right at ${width}px`).toBeLessThanOrEqual(width + 0.5);
    }

    let approveModalBox: { left: number; right: number; width: number } | null = null;
    let rejectModalBox: { left: number; right: number; width: number } | null = null;

    if (width === 390) {
      await page.getByTestId("btn-preview-proposal").click();
      await expect(page.getByTestId("preview-box")).toBeVisible({ timeout: 15_000 });
      expect(previewCalls).toBe(1);

      await page.getByTestId("btn-open-approve").click();
      await expect(page.getByTestId("approve-modal")).toBeVisible();
      approveModalBox = await page
        .locator('[data-testid="approve-modal"] [role="dialog"]')
        .evaluate((el) => {
          const rect = el.getBoundingClientRect();
          return { left: rect.left, right: rect.right, width: rect.width };
        });
      expect(approveModalBox.left).toBeGreaterThanOrEqual(0);
      expect(approveModalBox.right).toBeLessThanOrEqual(width + 0.5);
      await page.locator("#heatzone-approve-notes").fill("390px 本機核准驗證備註");
      await page.getByTestId("btn-confirm-approve").click();
      await expect(page.getByTestId("feedback-message")).toBeVisible({ timeout: 15_000 });
      await expect(page.getByTestId("feedback-message")).toContainText("已成功核准並生效");
      expect(approveCalls).toBe(1);
      expect(lastApproveNotes).toBe("390px 本機核准驗證備註");

      await page.getByTestId("btn-open-reject").click();
      await expect(page.getByTestId("reject-modal")).toBeVisible();
      rejectModalBox = await page
        .locator('[data-testid="reject-modal"] [role="dialog"]')
        .evaluate((el) => {
          const rect = el.getBoundingClientRect();
          return { left: rect.left, right: rect.right, width: rect.width };
        });
      expect(rejectModalBox.left).toBeGreaterThanOrEqual(0);
      expect(rejectModalBox.right).toBeLessThanOrEqual(width + 0.5);
      await page.locator("#heatzone-reject-reason").fill("390px 本機拒絕理由驗證");
      await page.getByTestId("btn-confirm-reject").click();
      await expect(page.getByTestId("feedback-message")).toBeVisible({ timeout: 15_000 });
      await expect(page.getByTestId("feedback-message")).toContainText("已標記為拒絕");
      expect(rejectCalls).toBe(1);
      expect(lastRejectReason).toBe("390px 本機拒絕理由驗證");

      await page.evaluate(() => sessionStorage.setItem("oday.operator.role", "pm-audit"));
      await page.goto("/operator?ws=network&tab=composition");
      await expect(page.getByTestId("proposal-detail")).toBeVisible({ timeout: 30_000 });
      await expect(page.getByTestId("btn-open-approve")).toHaveCount(0);
      await expect(page.getByTestId("btn-open-reject")).toHaveCount(0);
      await expect(page.getByTestId("composition-decision-denied")).toBeVisible();
    }

    await testInfo.attach(`heatzone-composition-layout-${width}.json`, {
      body: JSON.stringify(
        {
          scope: "offline-synthetic-only",
          notRemoteVisualApproval: true,
          bounds,
          previewCalls,
          approveCalls,
          rejectCalls,
          approveModalBox,
          rejectModalBox,
        },
        null,
        2,
      ),
      contentType: "application/json",
    });
  } finally {
    await page.unroute(proposalsPattern);
    await page.evaluate(() => sessionStorage.setItem("oday.operator.role", "expansion-manager"));
    await page.setViewportSize({ width, height: 900 });
  }
}

async function expectFixtureModeHeadingHierarchy(page: Page, testInfo: TestInfo) {
  const results: Array<{ label: string; h1Count: number; headingOrderViolations: number; gateCount?: number }> = [];
  const assertSingleH1AndHeadingOrder = async (label: string, gateCount?: number) => {
    await expect(page.getByRole("heading", { level: 1 }), label).toHaveCount(1);
    const axe = await new AxeBuilder({ page }).withRules(["heading-order"]).analyze();
    expect(
      axe.violations.map((rule) => [rule.id, rule.nodes.map((node) => node.target)]),
      label,
    ).toEqual([]);
    results.push({
      label,
      h1Count: 1,
      headingOrderViolations: axe.violations.length,
      ...(gateCount !== undefined ? { gateCount } : {}),
    });
  };

  await page.setViewportSize({ width: 1440, height: 900 });
  await page.evaluate(() => sessionStorage.setItem("oday.operator.role", "expansion-manager"));

  // 1. Market Intelligence 503 (all 3 sub-panels render operator-data-unavailable even in fixture mode)
  const miPattern = /\/api\/v1\/market-intelligence\//;
  await page.route(miPattern, async (route) => {
    await route.fulfill({
      status: 503,
      contentType: "application/json",
      body: JSON.stringify({ error: { code: "service_unavailable", message: "synthetic mi 503" } }),
    });
  });
  try {
    await page.goto("/operator?ws=network&tab=areas&panel=market-intelligence&site_id=CS-1001&site_ids=CS-1001,CS-1002");
    await expect(page.getByTestId("market-explorer-error")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("site-dossier-error")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("candidate-compare-error")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("operator-data-unavailable")).toHaveCount(3);
    await assertSingleH1AndHeadingOrder("market-intelligence-503", 3);
  } finally {
    await page.unroute(miPattern);
  }

  // 2. Learning Hub 200 + Rollback drawer
  const learningHubPattern = /\/api\/v1\/learninghub\/(models|releases)(\?.*)?$/;
  const syntheticModels = [
    {
      model_name: "forecast_revenue_interval",
      version: "v2.1.0",
      artifact_uri: "gs://synthetic-models/forecast_revenue_interval/v2.1.0.tar.gz",
      dataset_snapshot_id: "ds-synth-2026-w31",
      feature_schema_version: "fs-v1.4",
      label_version: "lbl-v2.0",
      metrics: { mape: 0.082, rmse: 1420.5 },
      stage: "production",
      aliases: ["champion", "production"],
      rollback_target: "v2.0.4",
      release_revision: 2,
      model_card: {
        model_name: "forecast_revenue_interval",
        model_version: "v2.1.0",
        owner: "ForecastOps Owner",
        risk_level: "R3",
        intended_use: "Synthetic forecast validation",
        not_intended_use: "Not for production underwriting",
        dataset_snapshot_id: "ds-synth-2026-w31",
        validation_run_id: "val-run-synth-001",
        feature_set_id: "feat-synth-v2",
        label_set_id: "lbl-synth-v2",
        training_period: "2025-01-01 to 2026-06-30",
        validation_period: "2026-07-01 to 2026-07-25",
        algorithm: "LightGBM",
        baseline: "v2.0.4",
        metrics_summary: { mape: 0.082, rmse: 1420.5 },
        segment_metrics: [],
        calibration_summary: {},
        explainability_method: "SHAP",
        limitations: ["Synthetic test data"],
        known_biases: [],
        privacy_review: "PASSED",
        security_review: "PASSED",
        release_status: "production",
        rollback_conditions: ["MAPE > 0.12"],
        approvals: [{ approver: "ModelReviewBoard", role: "model-review-board", decision: "approved" }],
        is_complete: true,
        is_approved: true,
      },
      validation_run: {
        validation_run_id: "val-run-synth-001",
        dataset_snapshot_id: "ds-synth-2026-w31",
        passed: true,
        metrics: { mape: 0.082, rmse: 1420.5 },
        baseline_metrics: { mape: 0.105, rmse: 1680.0 },
        thresholds: [{ metric_name: "mape", max_value: 0.1 }],
        segment_metrics: [],
      },
    },
    {
      model_name: "forecast_revenue_interval",
      version: "v2.0.4",
      artifact_uri: "gs://synthetic-models/forecast_revenue_interval/v2.0.4.tar.gz",
      dataset_snapshot_id: "ds-synth-2026-w28",
      feature_schema_version: "fs-v1.3",
      label_version: "lbl-v1.9",
      metrics: { mape: 0.105, rmse: 1680.0 },
      stage: "retired",
      aliases: ["previous_production"],
      release_revision: 1,
      model_card: {
        model_name: "forecast_revenue_interval",
        model_version: "v2.0.4",
        owner: "ForecastOps Owner",
        risk_level: "R2",
        intended_use: "Synthetic rollback target",
        not_intended_use: "Not for production underwriting",
        dataset_snapshot_id: "ds-synth-2026-w28",
        validation_run_id: "val-run-synth-000",
        feature_set_id: "feat-synth-v1",
        label_set_id: "lbl-synth-v1",
        training_period: "2024-01-01 to 2026-05-31",
        validation_period: "2026-06-01 to 2026-06-25",
        algorithm: "LightGBM",
        baseline: "v2.0.0",
        metrics_summary: { mape: 0.105, rmse: 1680.0 },
        segment_metrics: [],
        calibration_summary: {},
        explainability_method: "SHAP",
        limitations: ["Synthetic rollback target"],
        known_biases: [],
        privacy_review: "PASSED",
        security_review: "PASSED",
        release_status: "retired",
        rollback_conditions: ["MAPE > 0.14"],
        approvals: [{ approver: "ModelReviewBoard", role: "model-review-board", decision: "approved" }],
        is_complete: true,
        is_approved: true,
      },
      validation_run: {
        validation_run_id: "val-run-synth-000",
        dataset_snapshot_id: "ds-synth-2026-w28",
        passed: true,
        metrics: { mape: 0.105, rmse: 1680.0 },
        baseline_metrics: { mape: 0.115, rmse: 1750.0 },
        thresholds: [{ metric_name: "mape", max_value: 0.12 }],
        segment_metrics: [],
      },
    },
  ];
  await page.route(learningHubPattern, async (route) => {
    const pathname = new URL(route.request().url()).pathname;
    if (pathname.endsWith("/models")) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ items: syntheticModels, count: syntheticModels.length }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ items: [], count: 0 }),
    });
  });
  try {
    await page.evaluate(() => sessionStorage.setItem("oday.operator.role", "ops-lead"));
    await page.goto("/operator?ws=govern&tab=learningHub");
    await expect(page.getByTestId("model-release-controller")).toBeVisible({ timeout: 30_000 });
    await assertSingleH1AndHeadingOrder("learningHub-200");

    await page.getByRole("button", { name: "開啟 Rollback Console" }).click();
    await expect(page.getByRole("heading", { name: /回滾目標版本/ })).toBeVisible({ timeout: 15_000 });
    await assertSingleH1AndHeadingOrder("learningHub-rollback-drawer");
  } finally {
    await page.unroute(learningHubPattern);
  }

  // 3. User Management 200
  const usersPattern = /\/api\/v1\/operator\/users(\/(roles|audit-trail))?(\?.*)?$/;
  await page.route(usersPattern, async (route) => {
    const pathname = new URL(route.request().url()).pathname;
    if (pathname === "/api/v1/operator/users/roles") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          roles: [{ role_id: "operations_manager", label: "營運主管", description: "全域監控" }],
          count: 1,
        }),
      });
      return;
    }
    if (pathname === "/api/v1/operator/users/audit-trail") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ events: [], count: 0 }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        users: [
          {
            subject_id: "synthetic-ops-lead",
            name: "營運主管",
            email: "synthetic-ops@example.invalid",
            roles: ["operations_manager"],
            scope: { tenant_id: "tenant-default", brand_ids: [], region_ids: [], store_ids: [], clearance: "CONFIDENTIAL" },
            status: "active",
          },
        ],
        count: 1,
      }),
    });
  });
  try {
    await page.goto("/operator?ws=govern&tab=userManagement");
    await expect(page.getByTestId("user-role-management-controller")).toBeVisible({ timeout: 30_000 });
    await assertSingleH1AndHeadingOrder("userManagement-200");
  } finally {
    await page.unroute(usersPattern);
  }

  await testInfo.attach("heading-hierarchy-states.json", {
    body: JSON.stringify(
      { scope: "offline-synthetic-fixture-only", notRemoteVisualApproval: true, results },
      null,
      2,
    ),
    contentType: "application/json",
  });
}

async function expectNonFixtureErrorGateHeadings(page: Page, testInfo: TestInfo) {
  const results: Array<{
    label: string;
    gateCount: number;
    gateHeadingLevel: 1 | 2 | 3;
    h1Count: number;
    headingOrderViolations: number;
  }> = [];

  const assertErrorGateHeadingHierarchy = async (
    label: string,
    expectedGateHeadingLevel: 1 | 2 | 3,
    gateContainer: string,
  ) => {
    const gate = page.locator(gateContainer).getByTestId("operator-data-unavailable");
    await expect(gate, `${label}: operator-data-unavailable must be visible`).toBeVisible({ timeout: 30_000 });
    await expect(gate, `${label}: gate data-status must be error`).toHaveAttribute("data-status", "error");
    await expect(
      gate.getByRole("heading", { level: expectedGateHeadingLevel }),
      `${label}: gate must render h${expectedGateHeadingLevel}`,
    ).toHaveCount(1);
    await expect(page.getByRole("heading", { level: 1 }), `${label}: page must have exactly one h1`).toHaveCount(1);
    const axe = await new AxeBuilder({ page }).withRules(["heading-order"]).analyze();
    expect(
      axe.violations.map((rule) => [rule.id, rule.nodes.map((node) => node.target)]),
      `${label}: heading-order violations`,
    ).toEqual([]);
    results.push({
      label,
      gateCount: await page.getByTestId("operator-data-unavailable").count(),
      gateHeadingLevel: expectedGateHeadingLevel,
      h1Count: await page.getByRole("heading", { level: 1 }).count(),
      headingOrderViolations: axe.violations.length,
    });
  };

  await page.setViewportSize({ width: 1440, height: 900 });

  // 1. Radar 503 (non-fixture mode renders ListingRadarPanel gate at h3)
  const radarPattern = /\/api\/v1\/operator\/network-listings(\?.*)?$/;
  let radar503Hits = 0;
  await page.route(radarPattern, async (route) => {
    if (route.request().method() === "GET") {
      radar503Hits += 1;
      await route.fulfill({
        status: 503,
        contentType: "application/json",
        body: JSON.stringify({ error: { code: "service_unavailable", message: "synthetic 503" } }),
      });
      return;
    }
    await route.continue();
  });
  try {
    await page.goto("/operator?ws=network&tab=radar");
    await expect(page.getByTestId("network-panel-listings")).toBeVisible({ timeout: 30_000 });
    await assertErrorGateHeadingHierarchy("radar-503", 3, '[data-testid="network-panel-listings"]');
    expect(radar503Hits).toBeGreaterThanOrEqual(1);
  } finally {
    await page.unroute(radarPattern);
  }

  // 2. Learning Hub 503 (non-fixture mode renders ModelReleaseController gate at h2)
  const learningHubPattern = /\/api\/v1\/learninghub\/(models|releases)(\?.*)?$/;
  let learningHub503Hits = 0;
  await page.route(learningHubPattern, async (route) => {
    learningHub503Hits += 1;
    await route.fulfill({
      status: 503,
      contentType: "application/json",
      body: JSON.stringify({ detail: "synthetic learninghub 503" }),
    });
  });
  try {
    await page.goto("/operator?ws=govern&tab=learningHub");
    await expect(page.getByTestId("governance-workspace")).toBeVisible({ timeout: 30_000 });
    await assertErrorGateHeadingHierarchy("learningHub-503", 2, '[data-testid="governance-workspace"]');
    expect(learningHub503Hits).toBeGreaterThanOrEqual(1);
  } finally {
    await page.unroute(learningHubPattern);
  }

  // 3. User Management 503 (h2) and 4. Admin Console probe 200 -> controller 503 (h1)
  const usersPattern = /\/api\/v1\/operator\/users(\/(roles|audit-trail))?(\?.*)?$/;
  let usersMode: "govern-503" | "admin-probe-200-then-503" = "govern-503";
  let governUsers503Hits = 0;
  let adminProbe200Hits = 0;
  let adminController503Hits = 0;
  await page.route(usersPattern, async (route) => {
    const pathname = new URL(route.request().url()).pathname;
    if (pathname === "/api/v1/operator/users/roles") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          roles: [{ role_id: "operations_manager", label: "營運主管", description: "全域監控" }],
          count: 1,
        }),
      });
      return;
    }
    if (pathname === "/api/v1/operator/users/audit-trail") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ events: [], count: 0 }),
      });
      return;
    }
    if (pathname === "/api/v1/operator/users") {
      if (usersMode === "govern-503") {
        governUsers503Hits += 1;
        await route.fulfill({
          status: 503,
          contentType: "application/json",
          body: JSON.stringify({ detail: "synthetic users 503" }),
        });
        return;
      }
      if (!route.request().headers()["x-operator-role"]) {
        adminProbe200Hits += 1;
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({ users: [], count: 0 }),
        });
        return;
      }
      adminController503Hits += 1;
      await route.fulfill({
        status: 503,
        contentType: "application/json",
        body: JSON.stringify({ detail: "synthetic admin controller 503" }),
      });
      return;
    }
    await route.continue();
  });
  try {
    await page.goto("/operator?ws=govern&tab=userManagement");
    await expect(page.getByTestId("governance-workspace")).toBeVisible({ timeout: 30_000 });
    await assertErrorGateHeadingHierarchy("userManagement-503", 2, '[data-testid="governance-workspace"]');
    expect(governUsers503Hits).toBeGreaterThanOrEqual(1);

    usersMode = "admin-probe-200-then-503";
    await page.goto("/operator?view=admin");
    await expect(page.getByTestId("operator-admin-console")).toBeVisible({ timeout: 30_000 });
    await assertErrorGateHeadingHierarchy("admin-console-503", 1, '[data-testid="operator-admin-console"]');
    expect(adminProbe200Hits).toBeGreaterThanOrEqual(1);
    expect(adminController503Hits).toBeGreaterThanOrEqual(1);
  } finally {
    await page.unroute(usersPattern);
  }

  await testInfo.attach("non-fixture-error-gate-headings.json", {
    body: JSON.stringify(
      { scope: "non-fixture-production-mode-synthetic-503", notRemoteVisualApproval: true, results },
      null,
      2,
    ),
    contentType: "application/json",
  });
}

type GanttToggleView = "gantt" | "table";

type GanttToggleReading = {
  ariaPressed: string | null;
  color: string;
  background: string;
  contrast: number;
};

/** Consecutive painted frames whose readings were identical. */
type GanttToggleFrameRun = {
  fromMs: number;
  toMs: number;
  frames: number;
  gantt: GanttToggleReading;
  table: GanttToggleReading;
  animations: string[];
};

type GanttToggleWatch = {
  frameRuns: GanttToggleFrameRun[];
  transitionRuns: string[];
  restart: () => void;
  stop: () => void;
};

type WindowWithGanttToggleWatch = typeof window & { __ganttToggleWatch?: GanttToggleWatch };

/**
 * Reads both Gantt view-toggle buttons on every painted frame. Install it with
 * page.addInitScript so observation starts before the buttons mount: reading
 * only after an action has finished misses the frames in which text and
 * background can cross. Self-contained because Playwright serializes it.
 */
function installGanttToggleWatch() {
  type Rgb = [number, number, number];
  const groupSelector = '[data-testid="netplan-gantt-chart"] [role="group"][aria-label="檢視模式切換"]';
  const parse = (raw: string): { rgb: Rgb; alpha: number } => {
    const nums = raw.match(/[\d.]+/g)?.map(Number) ?? [];
    if (!raw.startsWith("rgb") || nums.length < 3) throw new Error(`unexpected color ${raw}`);
    return { rgb: [nums[0], nums[1], nums[2]], alpha: nums[3] ?? 1 };
  };
  const over = (top: { rgb: Rgb; alpha: number }, below: Rgb): Rgb =>
    top.rgb.map((ch, i) => ch * top.alpha + below[i] * (1 - top.alpha)) as Rgb;
  const backgroundOf = (element: Element | null): Rgb => {
    if (!element) return [255, 255, 255];
    const layer = parse(getComputedStyle(element).backgroundColor);
    return layer.alpha >= 1 ? layer.rgb : over(layer, backgroundOf(element.parentElement));
  };
  const luminance = (rgb: Rgb) => {
    const [r, g, b] = rgb.map((ch) => {
      const v = ch / 255;
      return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const read = (button: HTMLElement): GanttToggleReading => {
    const style = getComputedStyle(button);
    const background = backgroundOf(button);
    const [light, dark] = [luminance(over(parse(style.color), background)), luminance(background)]
      .sort((a, b) => b - a);
    return {
      ariaPressed: button.getAttribute("aria-pressed"),
      color: style.color,
      background: style.backgroundColor,
      // Floor, so that a value just under 4.5 is never rounded up to a pass.
      contrast: Math.floor(((light + 0.05) / (dark + 0.05)) * 100) / 100,
    };
  };

  let frameRequest = 0;
  const watch: GanttToggleWatch = {
    frameRuns: [],
    transitionRuns: [],
    restart: () => {
      watch.stop();
      watch.frameRuns = [];
      watch.transitionRuns = [];
      frameRequest = requestAnimationFrame(onFrame);
    },
    stop: () => cancelAnimationFrame(frameRequest),
  };
  (window as WindowWithGanttToggleWatch).__ganttToggleWatch = watch;

  document.addEventListener("transitionrun", (event) => {
    if (event.target instanceof Element && event.target.closest(groupSelector)) {
      watch.transitionRuns.push(event.propertyName);
    }
  }, true);

  const onFrame = (now: number) => {
    frameRequest = requestAnimationFrame(onFrame);
    const group = document.querySelector(groupSelector);
    const gantt = group?.querySelector<HTMLElement>('[data-testid="view-toggle-gantt"]');
    const table = group?.querySelector<HTMLElement>('[data-testid="view-toggle-table"]');
    if (!group || !gantt || !table) return;
    const reading = {
      gantt: read(gantt),
      table: read(table),
      animations: group.getAnimations({ subtree: true }).map((animation) =>
        animation instanceof CSSTransition ? animation.transitionProperty : animation.id || "animation"),
    };
    const last = watch.frameRuns.at(-1);
    if (last && JSON.stringify([last.gantt, last.table, last.animations])
      === JSON.stringify([reading.gantt, reading.table, reading.animations])) {
      last.toMs = Math.round(now);
      last.frames += 1;
    } else {
      watch.frameRuns.push({ fromMs: Math.round(now), toMs: Math.round(now), frames: 1, ...reading });
    }
  };
  watch.restart();
}

/**
 * Asserts every frame painted since the buttons mounted (or since the watch was
 * restarted) through 200ms after `active` became the pressed view, which covers
 * the whole of the 150ms colour transition this guards against.
 */
async function expectGanttToggleFrames(page: Page, active: GanttToggleView, label: string) {
  await page.waitForFunction((view) => {
    const runs = (window as WindowWithGanttToggleWatch).__ganttToggleWatch?.frameRuns ?? [];
    const pressed = runs.filter((run) => run[view].ariaPressed === "true");
    return pressed.length > 0 && pressed.at(-1)!.toMs - pressed[0].fromMs >= 200;
  }, active, { timeout: 30_000 });
  const { frameRuns, transitionRuns } = await page.evaluate(() => {
    const watch = (window as WindowWithGanttToggleWatch).__ganttToggleWatch!;
    watch.stop();
    return { frameRuns: watch.frameRuns, transitionRuns: watch.transitionRuns };
  });

  expect(
    frameRuns.filter((run) => run.gantt.contrast < 4.5 || run.table.contrast < 4.5 || run.animations.length > 0),
    `${label}: frames with a toggle button under 4.5:1 or mid-animation`,
  ).toEqual([]);
  expect(transitionRuns, `${label}: toggle button transitions`).toEqual([]);
  for (const run of frameRuns) {
    expect([run.gantt.ariaPressed, run.table.ariaPressed].sort(), `${label}: one pressed view`)
      .toEqual(["false", "true"]);
  }
  expect(frameRuns.at(-1)![active].ariaPressed, `${label}: ${active} stays pressed`).toBe("true");
  return { label, frameRuns };
}

async function expectGanttChartAxeClean(page: Page, label: string) {
  const audit = await new AxeBuilder({ page }).include('[data-testid="netplan-gantt-chart"]').analyze();
  expect(audit.violations.map((rule) => [rule.id, rule.nodes.map((node) => node.target)]), label).toEqual([]);
}

/** Switches the view with observation already running before the action. */
async function switchGanttView(page: Page, target: GanttToggleView, trigger: "click" | "Enter" | "Space", width: number) {
  const label = `${width}px to ${target} (${trigger})`;
  const button = page.getByTestId(`view-toggle-${target}`);
  if (trigger !== "click") await button.focus();
  // The watch reads each frame before this later callback, so the first
  // recorded run is the state before the action.
  await page.evaluate(() => new Promise<void>((resolve) => {
    (window as WindowWithGanttToggleWatch).__ganttToggleWatch!.restart();
    requestAnimationFrame(() => resolve());
  }));
  if (trigger === "click") await button.click({ timeout: 10_000 });
  else await page.keyboard.press(trigger);

  const observed = await expectGanttToggleFrames(page, target, label);
  expect(observed.frameRuns[0][target].ariaPressed, `${label}: observed before the action`).toBe("false");
  await expect(button, `${label}: focus stays on the pressed button`).toBeFocused();
  if (trigger !== "click") {
    expect(await button.evaluate((element) => getComputedStyle(element).outlineStyle), `${label}: focus ring`)
      .toBe("solid");
  }
  await expect(page.getByTestId(target === "table" ? "gantt-equivalent-table" : "gantt-view-container")).toBeVisible();
  // Wide content scrolls inside the chart; it must not carry the toggle away.
  for (const view of ["gantt", "table"]) {
    await expect(page.getByTestId(`view-toggle-${view}`), `${label}: ${view} button on screen`)
      .toBeInViewport({ ratio: 1 });
  }
  // Entry already ran axe on the Gantt view; the first pointer switch adds the
  // table. Repeats of either view are covered frame by frame above.
  if (target === "table" && trigger === "click") await expectGanttChartAxeClean(page, `${label}: axe`);
  return observed;
}

async function switchGanttViewBothWays(page: Page, width: number) {
  return [
    await switchGanttView(page, "table", "click", width),
    await switchGanttView(page, "gantt", "Enter", width),
    await switchGanttView(page, "table", "Space", width),
    await switchGanttView(page, "gantt", "click", width),
  ];
}

/**
 * The seeded chart mounts only once the first store has a selected scenario.
 * operator-network-rebalance.spec.ts leaves one behind in the full packet; when
 * it did not, reach the same state through the same API steps, so that a failure
 * there is not reported a second time as a layout failure here.
 */
async function ensureSelectedRebalanceScenario(page: Page) {
  const base = `${process.env.ODP_API_BASE_URL ?? "http://127.0.0.1:8099"}/api/v1/operator/network-rebalance`;
  const headers = {
    "x-subject-id": "operator-expansion-manager",
    "x-roles": "expansion_user",
    "x-operator-role": "expansion-staff",
    "x-tenant-id": "tenant-a",
  };
  const firstStore = async () => {
    const response = await page.request.get(base, { headers });
    expect(response.status(), await response.text()).toBe(200);
    return (await response.json()).stores[0] as { id: string; selectedScenarioId?: string | null };
  };
  const { id, selectedScenarioId } = await firstStore();
  if (selectedScenarioId) return;
  for (const step of [
    "reset", `stores/${id}/avm/request`, `stores/${id}/avm/complete`, `stores/${id}/netplan/solve`,
    `stores/${id}/scenarios/move/select`,
  ]) {
    const response = await page.request.post(`${base}/${step}`, { headers, data: { actorRoleId: "expansionManager" } });
    expect(response.status(), `${step}: ${await response.text()}`).toBe(200);
  }
  expect((await firstStore()).selectedScenarioId).toBe("move");
}

async function expectGanttContrastAndAriaStructure(page: Page, testInfo: TestInfo) {
  const allConstraintClasses = [
    "CAPITAL",
    "LEASE",
    "CONSTRUCTION",
    "EQUIPMENT",
    "LABOUR",
    "COVERAGE",
    "DILUTION",
    "SEQUENCING",
  ];
  const storeId = "RB-SYNTH-GANTT";
  let selectedScenarioId = "SCENARIO-EMPTY-DISCLOSED";

  const rebalanceStore = () => ({
    id: storeId,
    storeId: "ST-SYNTH-01",
    storeName: "合成甘特驗證店",
    status: "netplanreview",
    selectedScenarioId,
    summary: "本機合成甘特圖無障礙與對比驗證資料",
    netPlanScenarios: [
      {
        id: "SCENARIO-EMPTY-DISCLOSED",
        name: "合成方案 A：空行動全揭露",
        roi: "10%",
        inv: "NT$0",
        payback: "—",
        risk: "低",
        time: "—",
        modelledConstraintClasses: [...allConstraintClasses],
        modelled_constraint_classes: [...allConstraintClasses],
        unmodelledConstraintClasses: [],
        unmodelled_constraint_classes: [],
        blockedConstraintClasses: [],
        acknowledgeableConstraintClasses: [],
        selected: selectedScenarioId === "SCENARIO-EMPTY-DISCLOSED",
        actions: [],
      },
      {
        id: "SCENARIO-FULL-ACTIONS",
        name: "合成方案 B：六類行動完整甘特圖",
        roi: "18%",
        inv: "NT$1.9M",
        payback: "24 個月",
        risk: "中",
        time: "2026Q1-Q4",
        policy_id: "pol-synth-gantt",
        policy_version: "v1.0",
        score: 91.5,
        modelledConstraintClasses: [...allConstraintClasses],
        modelled_constraint_classes: [...allConstraintClasses],
        unmodelledConstraintClasses: [],
        unmodelled_constraint_classes: [],
        blockedConstraintClasses: [],
        acknowledgeableConstraintClasses: [],
        selected: selectedScenarioId === "SCENARIO-FULL-ACTIONS",
        actions: [
          {
            entity_id: "STORE-101",
            entity_name: "台北信義店",
            quarter: "2026Q1",
            action: "KEEP",
            budget_cost: 0,
            expected_gross_margin: 850000,
          },
          {
            entity_id: "STORE-101",
            entity_name: "台北信義店",
            quarter: "2026Q2",
            action: "IMPROVE",
            budget_cost: 450000,
            expected_gross_margin: 980000,
            is_binding: true,
            binding_reasons: ["max_budget"],
          },
          {
            entity_id: "STORE-202",
            entity_name: "新北板橋店",
            quarter: "2026Q1",
            action: "EXIT",
            budget_cost: 180000,
            expected_gross_margin: -50000,
          },
          {
            entity_id: "STORE-202",
            entity_name: "新北板橋店",
            quarter: "2026Q2",
            action: "TRANSFER",
            budget_cost: 250000,
            expected_gross_margin: 400000,
            depends_on: ["STORE-202"],
          },
          {
            entity_id: "SITE-C01",
            entity_name: "台中逢甲新址",
            quarter: "2026Q3",
            action: "MOVE",
            budget_cost: 1900000,
            expected_gross_margin: 1200000,
            depends_on: ["STORE-202"],
          },
          {
            entity_id: "SITE-C02",
            entity_name: "高雄巨蛋新址",
            quarter: "2026Q4",
            action: "OPEN",
            budget_cost: 3200000,
            expected_gross_margin: 1650000,
          },
        ],
      },
    ],
  });

  const activeToggleBackground = "rgb(37, 99, 235)";
  const stylesheetPattern = /\/_next\/static\/css\/.+\.css(\?.*)?$/;
  const rebalancePattern = /\/api\/v1\/operator\/network-rebalance(\/.*)?(\?.*)?$/;
  await page.route(rebalancePattern, async (route) => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    if (request.method() === "GET" && pathname === "/api/v1/operator/network-rebalance") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ stores: [rebalanceStore()] }),
      });
      return;
    }
    const selectMatch = pathname.match(
      new RegExp(`^/api/v1/operator/network-rebalance/stores/${storeId}/scenarios/([^/]+)/select$`),
    );
    if (request.method() === "POST" && selectMatch) {
      selectedScenarioId = decodeURIComponent(selectMatch[1]);
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ ok: true, selectedScenarioId }),
      });
      return;
    }
    await route.continue();
  });

  const measureContrastHelper = () => {
    const parseRgb = (raw: string): [number, number, number] => {
      const nums = raw.match(/[\d.]+/g);
      if (!nums || nums.length < 3) throw new Error(`unexpected color ${raw}`);
      return [Number(nums[0]), Number(nums[1]), Number(nums[2])];
    };
    const lum = (rgb: [number, number, number]) => {
      const [r, g, b] = rgb.map((ch) => {
        const v = ch / 255;
        return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
      });
      return 0.2126 * r + 0.7152 * g + 0.0722 * b;
    };
    const cr = (c1: [number, number, number], c2: [number, number, number]) => {
      const [light, dark] = [lum(c1), lum(c2)].sort((a, b) => b - a);
      return Math.round(((light + 0.05) / (dark + 0.05)) * 100) / 100;
    };
    const emptyEl = document.querySelector<HTMLElement>('[data-testid="gantt-unmodelled-classes"] span');
    if (!emptyEl) throw new Error("missing .emptyClassText element");
    return {
      color: getComputedStyle(emptyEl).color,
      text: emptyEl.textContent?.trim() ?? "",
      contrastOnWhite: cr(parseRgb(getComputedStyle(emptyEl).color), [255, 255, 255]),
    };
  };

  try {
    await page.addInitScript(installGanttToggleWatch);
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.evaluate(() => sessionStorage.setItem("oday.operator.role", "expansion-manager"));
    await page.goto("/operator?ws=network&tab=rebalance");
    await expect(page.getByTestId("netplan-gantt-chart")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("gantt-unmodelled-classes")).toContainText("無未建模限制 (全部已建模)");
    await page.mouse.move(0, 0);

    // 1. Empty-actions .emptyClassText contrast, and both toggle buttons since mount
    const emptyContrastAxe = await new AxeBuilder({ page })
      .include('[data-testid="netplan-gantt-chart"]')
      .withRules(["color-contrast"])
      .analyze();
    expect(
      emptyContrastAxe.violations.map((rule) => [rule.id, rule.nodes.map((node) => node.target)]),
      "gantt emptyClassText color-contrast",
    ).toEqual([]);
    const emptyMetric = await page.evaluate(measureContrastHelper);
    expect(emptyMetric.contrastOnWhite, "gantt .emptyClassText contrast on #ffffff").toBeGreaterThanOrEqual(4.5);

    const toggleFrames = [await expectGanttToggleFrames(page, "gantt", "1440px initial entry")];

    // 2. Switch to non-empty 6-action scenario
    await page.getByTestId("rebalance-scenario-SCENARIO-FULL-ACTIONS").click();
    await expect(page.locator('[data-testid^="gantt-bar-"]')).toHaveCount(6, { timeout: 15_000 });
    await page.mouse.move(0, 0);

    const ariaStructure = await page.evaluate(() => {
      const root = document.querySelector('[data-testid="netplan-gantt-chart"]')!;
      const grids = root.querySelectorAll('[role="grid"]');
      const rowsOutsideGrid = Array.from(root.querySelectorAll('[role="row"]')).filter(
        (row) => !row.closest('[role="grid"]'),
      ).length;
      return {
        gridCount: grids.length,
        rowsOutsideGrid,
        columnHeaderCount: root.querySelectorAll('[role="columnheader"]').length,
        rowHeaderCount: root.querySelectorAll('[role="rowheader"]').length,
        gridCellCount: root.querySelectorAll('[role="gridcell"]').length,
      };
    });
    expect(ariaStructure.gridCount).toBe(1);
    expect(ariaStructure.rowsOutsideGrid).toBe(0);
    expect(ariaStructure.columnHeaderCount).toBeGreaterThanOrEqual(5);
    expect(ariaStructure.rowHeaderCount).toBeGreaterThanOrEqual(1);
    expect(ariaStructure.gridCellCount).toBeGreaterThanOrEqual(6);

    const barContrasts = await page.evaluate(() => {
      const parseRgb = (raw: string): [number, number, number] => {
        const nums = raw.match(/[\d.]+/g);
        if (!nums || nums.length < 3) throw new Error(`unexpected color ${raw}`);
        return [Number(nums[0]), Number(nums[1]), Number(nums[2])];
      };
      const lum = (rgb: [number, number, number]) => {
        const [r, g, b] = rgb.map((ch) => {
          const v = ch / 255;
          return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
        });
        return 0.2126 * r + 0.7152 * g + 0.0722 * b;
      };
      const cr = (c1: [number, number, number], c2: [number, number, number]) => {
        const [light, dark] = [lum(c1), lum(c2)].sort((a, b) => b - a);
        return Math.round(((light + 0.05) / (dark + 0.05)) * 100) / 100;
      };
      const blend = (fg: [number, number, number], bg: [number, number, number], alpha: number): [number, number, number] => [
        Math.round(fg[0] * alpha + bg[0] * (1 - alpha)),
        Math.round(fg[1] * alpha + bg[1] * (1 - alpha)),
        Math.round(fg[2] * alpha + bg[2] * (1 - alpha)),
      ];
      return Array.from(document.querySelectorAll<HTMLElement>('[data-testid^="gantt-bar-"]')).map((bar) => {
        const bg = parseRgb(getComputedStyle(bar).backgroundColor);
        const badge = bar.querySelector("span") as HTMLElement;
        const meta = bar.children[1] as HTMLElement;
        const badgeColor = parseRgb(getComputedStyle(badge).color);
        const metaStyle = getComputedStyle(meta);
        const metaAlpha = parseFloat(metaStyle.opacity || "1");
        const metaColor = blend(parseRgb(metaStyle.color), bg, metaAlpha);
        return {
          action: bar.getAttribute("data-action") ?? "",
          background: getComputedStyle(bar).backgroundColor,
          badgeContrast: cr(badgeColor, bg),
          metaOpacity: metaAlpha,
          metaContrast: cr(metaColor, bg),
        };
      });
    });

    expect(barContrasts.map((b) => b.action).sort()).toEqual(
      ["EXIT", "IMPROVE", "KEEP", "MOVE", "OPEN", "TRANSFER"],
    );
    for (const bar of barContrasts) {
      expect(bar.badgeContrast, `${bar.action} badge contrast`).toBeGreaterThanOrEqual(4.5);
      expect(bar.metaContrast, `${bar.action} meta contrast`).toBeGreaterThanOrEqual(4.5);
    }

    await expectGanttChartAxeClean(page, "gantt full axe 1440px");
    toggleFrames.push(...await switchGanttViewBothWays(page, 1440));

    // 3. Re-entry at 1440px, then first entry and re-entry at 390px: a new
    // document each time. The route above also keeps Playwright's HTTP cache
    // off, so each entry downloads the lazy panel chunk and its stylesheet again.
    for (const [width, height, visit] of [
      [1440, 900, "re-entry"], [390, 844, "initial entry"], [390, 844, "re-entry"],
    ] as const) {
      const entry = `${width}px ${visit}`;
      await page.setViewportSize({ width, height });
      if (visit === "re-entry") {
        await page.goto("/operator?ws=network&tab=composition");
        await expect(page.getByTestId("heatzone-merge-split-panel")).toBeVisible({ timeout: 30_000 });
        // The lazy stylesheet can land after the buttons mount; transitions then
        // start from the browser's own button colours. Make that order certain:
        // release the stylesheet only once an unstyled frame has been recorded.
        await page.route(stylesheetPattern, async (route) => {
          const response = await route.fetch();
          const body = await response.text();
          if (body.includes("viewToggleButton")) {
            await page.waitForFunction(() =>
              ((window as WindowWithGanttToggleWatch).__ganttToggleWatch?.frameRuns.length ?? 0) > 0,
            undefined, { timeout: 30_000 });
          }
          await route.fulfill({ response, body });
        });
      }
      await page.goto("/operator?ws=network&tab=rebalance");
      await expect(page.getByTestId("netplan-gantt-chart")).toBeVisible({ timeout: 30_000 });
      await expect(page.getByTestId("view-toggle-gantt"), `${entry}: stylesheet applied`)
        .toHaveCSS("background-color", activeToggleBackground, { timeout: 30_000 });
      expect(await page.evaluate(() => document.documentElement.scrollWidth), entry).toBeLessThanOrEqual(width);
      await expectGanttChartAxeClean(page, `${entry}: axe`);
      // Read after axe, so a stylesheet that lands during the audit is seen too.
      toggleFrames.push(await expectGanttToggleFrames(page, "gantt", entry));
      if (visit === "initial entry") {
        toggleFrames.push(...await switchGanttViewBothWays(page, width));
      } else {
        expect(toggleFrames.at(-1)!.frameRuns[0].gantt.background, `${entry}: mounted before its stylesheet`)
          .not.toBe(activeToggleBackground);
        await page.unroute(stylesheetPattern);
      }
    }

    await testInfo.attach("gantt-aria-and-contrast.json", {
      body: JSON.stringify(
        {
          scope: "offline-synthetic-only",
          notRemoteVisualApproval: true,
          emptyMetric,
          ariaStructure,
          barContrasts,
          toggleFrames,
        },
        null,
        2,
      ),
      contentType: "application/json",
    });
  } finally {
    await page.unroute(stylesheetPattern);
    await page.unroute(rebalancePattern);
    await page.setViewportSize({ width: 1440, height: 900 });
  }
}

// Each width loads five workspaces; a cold dev-server compile needs headroom.
test.describe.configure({ timeout: 120_000 });

test.describe("Operator shared header layout", () => {
  for (const width of [390, 1024, 1440]) {
    // Keep the canonical case name/count: keyboard and search assertions extend
    // these existing three-width cases rather than adding a second inventory.
    test(`Today long ingestion identifiers and human titles remain readable at ${width}px`, async ({ page }, testInfo) => {
      await page.setViewportSize({ width, height: 900 });
      // Match the retained shell-today synthetic operations principal instead
      // of the default multi-role QA principal, which legitimately grants all tabs.
      await page.setExtraHTTPHeaders({ "x-subject-id": "operator-ops-lead", "x-roles": "operations_manager",
        "x-operator-role": "ops-lead", "x-tenant-id": "tenant-a" });
      await openWorkspace(page, "today");
      await expect(page.getByTestId("operator-envelope-source")).toHaveText("operator-shell-api-envelope", { timeout: 30_000 });
      const nav = page.getByRole("navigation", { name: "Operator workspaces" });
      const buttons = nav.getByRole("button");
      // The existing synthetic ops-lead entry has both allowed and locked tabs.
      // Do not derive expected grants from aria-disabled (the value under test).
      const expected = [
        { id: "today", name: "今日工作 Today", locked: false },
        { id: "store", name: "門市營運 Store Ops", locked: false },
        { id: "growth", name: "營收成長 Growth", locked: false },
        { id: "network", name: "展店與店網 Network", locked: true },
        { id: "govern", name: "治理稽核 Govern", locked: false },
      ];
      await expect(buttons).toHaveCount(expected.length);
      for (const [index, workspace] of expected.entries()) {
        await expect(buttons.nth(index)).toHaveAccessibleName(workspace.name);
        await expect(buttons.nth(index)).toHaveAttribute("aria-disabled", String(workspace.locked));
        await expect(buttons.nth(index).getByText("限", { exact: true })).toHaveCount(workspace.locked ? 1 : 0);
      }
      // Real content supplies vertical scroll space; focus in the sticky nav
      // must reveal each tab without moving the document at all three widths.
      await page.setViewportSize({ width, height: 360 });
      await page.evaluate(() => document.fonts.ready);
      await page.getByRole("textbox", { name: "Global search" }).evaluate((input) => {
        (input as HTMLInputElement).focus({ preventScroll: true });
        window.scrollTo({ top: 200, behavior: "instant" });
      });
      const scrollY = await page.evaluate(() => window.scrollY);
      await testInfo.attach(`sticky-workspace-start-${width}.json`, {
        body: JSON.stringify(await nav.evaluate((element) => ({ scrollY: window.scrollY,
          navTop: element.getBoundingClientRect().top,
          headerTop: element.closest("header")!.getBoundingClientRect().top }))), contentType: "application/json",
      });
      expect(scrollY, "test requires a genuinely scrolled document").toBeGreaterThan(0);
      const entryURL = page.url();
      const scrollPositions = [];
      // Reverse through every tab, then forward to search, without activation.
      for (const [key, indices] of [
        ["Shift+Tab", [4, 3, 2, 1, 0]], ["Tab", [1, 2, 3, 4]],
      ] as const) {
        for (const index of indices) {
          await page.keyboard.press(key);
          await expect(buttons.nth(index)).toBeFocused();
          // Wait for browser rendering/native scrolling, not a fixed sleep.
          const position = await page.evaluate(() => new Promise<number>((resolve) => {
            requestAnimationFrame(() => requestAnimationFrame(() => resolve(window.scrollY)));
          }));
          const geometry = await buttons.nth(index).evaluate(measureWorkspaceFocusInDocument);
          scrollPositions.push({ key, index, scrollY: position, geometry });
          await testInfo.attach(`sticky-workspace-focus-${width}.json`, {
            body: JSON.stringify({ start: scrollY, scrollPositions }, null, 2), contentType: "application/json",
          });
          expect(position, `${key} to ${expected[index].id} must preserve document scroll`).toBe(scrollY);
          expect(geometry, "scrolled sticky focus must remain visible and hit-testable")
            .toMatchObject({ fullyVisible: true, centerHit: true, headerTop: 0 });
          expect(page.url()).toBe(entryURL);
          await expect(nav.locator('[aria-current="page"]')).toHaveAccessibleName(expected[0].name);
        }
      }
      await page.setViewportSize({ width, height: 900 });
      await page.evaluate(() => window.scrollTo({ top: 0, behavior: "instant" }));
      const initial = await nav.evaluate((element) => ({
        clientWidth: element.clientWidth, scrollWidth: element.scrollWidth,
        scrollLeft: element.scrollLeft, overflowX: getComputedStyle(element).overflowX,
      }));
      // Enter through the real tab order, not locator.focus(), click() or
      // scrollIntoView() on a nav button: those can conceal broken keyboard reachability.
      await page.getByRole("textbox", { name: "Global search" }).focus();
      for (let index = 0; index < expected.length; index++) await page.keyboard.press("Shift+Tab");
      expect(page.url(), "focus alone must not select a workspace").toBe(entryURL);
      await expect(nav.locator('[aria-current="page"]')).toHaveAccessibleName(expected[0].name);
      const focused = [];
      for (const [index, workspace] of expected.entries()) {
        const button = buttons.nth(index);
        await expect(button).toBeFocused();
        const measure = () => button.evaluate(measureWorkspaceFocusInDocument);
        // Native focus scrolling can settle after the key event. Poll geometry,
        // never scroll it ourselves or classify intentional initial clipping as a defect.
        try {
          await expect.poll(measure, { message: `${workspace.id} focused box inside nav/viewport and centre hit` })
            .toMatchObject({ fullyVisible: true, centerHit: true });
        } finally {
          focused.push(await measure());
          await testInfo.attach(`workspace-focus-${workspace.id}-${width}.json`, {
            body: JSON.stringify({ initial, focused }, null, 2), contentType: "application/json",
          });
          if (index === expected.length - 1) await testInfo.attach(`workspace-focused-last-tab-${width}`, {
            body: await page.screenshot(), contentType: "image/png",
          });
        }
        const before = page.url();
        const current = await nav.locator('[aria-current="page"]').textContent();
        for (const key of ["Enter", "Space"]) {
          await page.keyboard.press(key);
          if (workspace.locked) {
            await expect(page.getByText(`營運主管 暫無 ${workspace.name.split(" ")[0]} 權限`, { exact: true })).toBeVisible();
            expect(page.url()).toBe(before);
            await expect(nav.locator('[aria-current="page"]')).toHaveText(current!);
            expect(await page.evaluate(() => sessionStorage.getItem("oday.operator.workspace")))
              .toBe(new URL(before).searchParams.get("ws"));
          } else {
            await expect(button).toHaveAttribute("aria-current", "page");
            await expect(page).toHaveURL(new RegExp(`[?&]ws=${workspace.id}(?:&|$)`));
          }
          await expect(button).toBeFocused();
        }
        if (index < expected.length - 1) {
          const selectedURL = page.url();
          const selectedName = await nav.locator('[aria-current="page"]').textContent();
          await page.keyboard.press("Tab");
          expect(page.url(), "Tab must move focus without opening a workspace").toBe(selectedURL);
          await expect(nav.locator('[aria-current="page"]')).toHaveText(selectedName!);
        }
      }
      // Initial clipping on a phone is intentional; the last tab must become
      // visible and hit-testable after native focus scrolling, and must open.
      await expect(buttons.last()).toBeFocused();
      await expect(page.getByTestId("governance-workspace")).toBeVisible();
      expect((await measureHeader(page)).docScrollWidth).toBeLessThanOrEqual(width);
      await testInfo.attach(`workspace-keyboard-${width}.json`, {
        body: JSON.stringify({ initial, focused }, null, 2), contentType: "application/json",
      });
      await testInfo.attach(`workspace-last-tab-${width}`, {
        body: await page.screenshot(), contentType: "image/png",
      });

      // Search focus and accessible header names use the same real shell.
      await page.setViewportSize({ width, height: 900 });
      await openWorkspace(page, "today");
      await expect(page.getByTestId("operator-envelope-source")).toHaveText("operator-shell-api-envelope", { timeout: 30_000 });
      const search = page.getByRole("textbox", { name: "Global search" });
      const frameStyle = () => search.evaluate((input) => {
        const frame = input.parentElement!;
        const style = getComputedStyle(frame);
        return { focusWithin: frame.matches(":focus-within"), borderColor: style.borderTopColor,
          borderStyle: style.borderTopStyle, borderWidth: style.borderTopWidth, boxShadow: style.boxShadow };
      });
      const before = await frameStyle();
      await search.focus();
      await expect(search).toBeFocused();
      const during = await frameStyle();
      expect(before.focusWithin).toBe(false);
      expect(during.focusWithin).toBe(true);
      expect(during.borderStyle).toBe("solid");
      expect(parseFloat(during.borderWidth)).toBeGreaterThan(0);
      expect(during.borderColor).not.toBe(before.borderColor);
      expect(during.boxShadow).not.toBe(before.boxShadow);
      expect(during.boxShadow).not.toBe("none");
      await testInfo.attach(`global-search-focused-${width}`, {
        body: await page.screenshot(), contentType: "image/png",
      });
      // Tab enters the shortcut inside the same frame; only leaving the whole
      // frame should remove focus-within, not merely blurring the input.
      await page.keyboard.press("Tab");
      await expect(page.getByTestId("operator-command-trigger")).toBeFocused();
      expect(await frameStyle()).toEqual(during);
      await page.keyboard.press("Tab");
      await expect(page.getByTestId("operator-notification-button")).toBeFocused();
      expect(await frameStyle()).toEqual(before);
      const header = page.locator('[data-screen-label="Top Navigation"]');
      for (const button of await header.getByRole("button").all()) {
        if (await button.isVisible()) await expect(button).toHaveAccessibleName(/\S/);
      }
      // Keep document-wide button-name diagnostics so any out-of-header
      // finding retains an exact DOM target instead of being attributed to the shell.
      const names = await new AxeBuilder({ page }).withRules(["button-name"]).analyze();
      await testInfo.attach(`header-focus-and-button-names-${width}.json`, {
        body: JSON.stringify({ before, during, after: await frameStyle(), violations: names.violations }, null, 2),
        contentType: "application/json",
      });
      const headerNames = await new AxeBuilder({ page }).include('[data-screen-label="Top Navigation"]')
        .withRules(["button-name"]).analyze();
      expect(headerNames.violations).toEqual([]);

      // Retain the original long-identifier/readability assertions.
      // Sanitized identifiers from the predecessor authenticated Today readback.
      // Offline response substitution exercises the actual React/CSS, not live
      // acceptance, business data mutation or a DOM/prototype layout surrogate.
      const timestamps = [
        "20261005234153", "20261006111822", "20261007061834", "20261007115623",
        "20261008040013", "20261008190312", "20261009010154",
      ];
      const ids = timestamps.map(
        (time) => `external-fetch:listing.partner_feed:blocked:${time}:e34f2117-de4b-478c-82fd-13c4ef428d42`,
      );
      const title = "External ingestion requires review";
      const auditActor = "17e9cb99-db46-4a07-8e61-6bf9b22cf5d2";
      const auditTime = "2026-10-11T15:53:07.811458+00:00";
      await page.route(/\/api\/v1\/operator\/(bootstrap|today)(\?.*)?$/, async (route) => {
        const response = await route.fetch();
        expect(response.status()).toBe(200);
        const envelope = await response.json();
        expect(envelope.today.queue.length).toBeGreaterThan(0);
        envelope.today.queue = ids.map((id) => ({
          ...envelope.today.queue[0], id, title,
          description: "External provider fetch is disabled for this deployment.",
          meta: "listing.partner_feed", status: "failed", owner: "Data Operations",
        }));
        envelope.today.auditFeed = [{
          actor: auditActor, time: auditTime,
          detail: "view operator_console: allow", category: "security.authorization",
        }];
        await route.fulfill({ response, json: envelope });
      });
      await page.setViewportSize({ width, height: 900 });
      await openWorkspace(page, "today");
      const rows = page.getByTestId("operator-today-queue").getByRole("button");
      await expect(rows).toHaveCount(ids.length, { timeout: 45_000 });
      for (const [index, id] of ids.entries()) {
        // The raw ingestion id is a machine reference: it stays on the row as
        // title/data attribute, never as visible text or in the accessible name.
        await expect(rows.nth(index)).toHaveAttribute("data-today-item-id", id);
        await expect(rows.nth(index)).toHaveAttribute("title", id);
        await expect(rows.nth(index)).not.toContainText(id);
        await expect(rows.nth(index).locator("strong").first()).toHaveText(title);
        await expect(rows.nth(index)).toHaveAccessibleName(new RegExp(title));
      }
      const geometry = await rows.evaluateAll((buttons) => buttons.map((button) => {
        const row = button.getBoundingClientRect();
        const viewport = document.documentElement.clientWidth;
        const labels = Array.from(button.querySelectorAll("strong")).slice(0, 1);
        return labels.map((label) => {
          const box = label.getBoundingClientRect();
          const range = document.createRange();
          range.selectNodeContents(label);
          // Check painted text, not only document/header width: console overflow
          // can conceal offscreen labels while those coarse checks still pass.
          const textRects = Array.from(range.getClientRects());
          return {
            text: label.textContent,
            readable: box.width > 0 && box.height > 0 && textRects.length > 0 &&
              textRects.every((rect) => rect.left >= Math.max(0, row.left, box.left) - 0.5 &&
                rect.right <= Math.min(viewport, row.right, box.right) + 0.5 &&
                rect.top >= box.top - 0.5 && rect.bottom <= box.bottom + 0.5),
          };
        });
      }));
      expect(geometry.flat().filter((label) => !label.readable), "clipped title text").toEqual([]);
      const audit = page.getByTestId("operator-audit-feed").locator("article").first();
      await expect(audit.locator("time")).toHaveText("23:53");
      await expect(audit.locator("time")).toHaveAttribute("datetime", auditTime);
      await expect(audit.locator("time")).toHaveAttribute("title", auditTime);
      await expect(audit.locator("p strong")).toHaveText("帳號 17e9…f5d2");
      await expect(audit.locator("p strong")).toHaveAttribute("title", auditActor);
      const auditGeometry = await audit.evaluate((row) => ({
        rowWidth: row.getBoundingClientRect().width,
        textWidth: row.querySelector("p")!.getBoundingClientRect().width,
      }));
      expect(auditGeometry.textWidth, "audit text squeezed by the timestamp column")
        .toBeGreaterThan(auditGeometry.rowWidth * 0.65);
      expect((await measureHeader(page)).docScrollWidth).toBeLessThanOrEqual(width);
      await testInfo.attach(`today-long-identifiers-${width}`, {
        body: await page.screenshot({ fullPage: true }), contentType: "image/png",
      });
    });
  }

  for (const width of WIDTHS) {
    test(`header geometry is identical across workspaces at ${width}px`, async ({ page }, testInfo) => {
      await page.setViewportSize({ width, height: 900 });
      const measured: Record<string, HeaderGeometry> = {};

      for (const workspace of WORKSPACES) {
        await openWorkspace(page, workspace);
        const geometry = await measureHeader(page);
        measured[workspace] = geometry;

        expect(geometry.docScrollWidth, `${workspace} document width`).toBeLessThanOrEqual(width);
        expect(geometry.offscreenControls, `${workspace} unreachable header controls`).toEqual([]);
        expect(geometry.consoleFontFamily).toMatch(/^"Noto Sans TC"/);
        expect(geometry.buttonFontFamily).toBe(geometry.consoleFontFamily);
        expect(geometry.innerBoxSizing).toBe("border-box");
        expect(geometry.badgeFontSize).toBe("9.5px");
        expect(geometry.badgeHeight).toBeLessThanOrEqual(22);
        // Extends this width case instead of adding to the pinned case inventory.
        if (RING_WIDTHS.includes(width) && (workspace === "govern" || workspace === "growth")) {
          await expectHoverAndSelectedUnchanged(page, workspace, width, testInfo);
          await expectKeyboardFocusRings(page, workspace, width, testInfo);
        }
        if (INVITE_MODAL_WIDTHS.includes(width) && workspace === "network") {
          await expectHeatZoneCompositionLayout(page, width, testInfo);
        }
        if (INVITE_MODAL_WIDTHS.includes(width) && workspace === "govern") {
          await expectGovernanceInvitedCredentialsModalLayout(page, width, testInfo);
        }
      }

      const reference = measured.today;
      for (const workspace of WORKSPACES) {
        expect(measured[workspace].headerHeight, `${workspace} header height`).toBe(reference.headerHeight);
        expect(measured[workspace].innerWidth, `${workspace} header row width`).toBe(reference.innerWidth);
        expect(measured[workspace].badgeHeight, `${workspace} badge height`).toBe(reference.badgeHeight);
      }

      if (width > 1240) {
        // One 52px row plus the 1px bottom border (Package 10 S02:33-34): every
        // desktop width keeps brand, nav and actions on a single row.
        expect(reference.headerHeight).toBe(53);
      }
      if (width >= 1920) {
        expect(reference.innerWidth).toBe(1720);
        expect(reference.innerX).toBe((width - 1720) / 2);
      }

      // Native focus/anchor scrolling must leave controls below the sticky
      // header, including its taller wrapped mobile/tablet form. A low-height
      // viewport supplies genuine scrolling space without modifying the DOM.
      await page.setViewportSize({ width, height: 360 });
      await openWorkspace(page, "network");
      await page.evaluate(() => document.fonts.ready);
      const radarTab = page.getByTestId("network-tab-1");
      // The deferred Network owner may still show its loading status after
      // the shared header is ready. Keep every geometry/click assertion below.
      await expect(radarTab).toBeVisible({ timeout: 30_000 });
      // Leaving sticky-header focus must restore the content inset. Keep both
      // native content focus and anchor scrolling clear of the responsive bar.
      await page.getByRole("textbox", { name: "Global search" }).focus();
      expect(await page.evaluate(() => getComputedStyle(document.documentElement).scrollPaddingTop)).toBe("0px");
      await radarTab.focus();
      expect(await page.evaluate(() => parseFloat(getComputedStyle(document.documentElement).scrollPaddingTop)))
        .toBeGreaterThan(0);
      await radarTab.evaluate((element) => element.scrollIntoView({ block: "start", behavior: "instant" }));
      const scrolled = await radarTab.evaluate((element) => ({
        controlTop: element.getBoundingClientRect().top,
        headerBottom: document.querySelector('[data-screen-label="Top Navigation"]')!.getBoundingClientRect().bottom,
      }));
      expect(scrolled.controlTop, "native scrolling placed the tab under the sticky header")
        .toBeGreaterThanOrEqual(scrolled.headerBottom);
      await radarTab.click();
      await expect(radarTab).toHaveAttribute("aria-selected", "true");
    });
  }

  test("header popovers and account actions stay inside a 390px viewport", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await openWorkspace(page, "today");

    const insideViewport = async (selector: string) =>
      page.locator(selector).first().evaluate((element) => {
        const rect = element.getBoundingClientRect();
        return rect.left >= -0.5 && rect.right <= document.documentElement.clientWidth + 0.5;
      });

    await page.getByRole("button", { name: /通知/ }).click();
    expect(await insideViewport('[data-screen-label="Notifications"]')).toBe(true);
    await page.keyboard.press("Escape");

    await page.getByTestId("operator-task-center-button").click();
    expect(await insideViewport('[data-testid="operator-task-center"]')).toBe(true);
    await page.keyboard.press("Escape");

    await page.getByRole("button", { name: /營運主管/, expanded: false }).click();
    expect(await insideViewport('[data-screen-label="Role Switch Menu"]')).toBe(true);
    const adminLink = page.getByTestId("operator-admin-link");
    const logout = page.getByRole("button", { name: "登出" });
    await adminLink.scrollIntoViewIfNeeded();
    await expect(adminLink).toBeInViewport();
    expect(await insideViewport('[data-testid="operator-admin-link"]')).toBe(true);
    await logout.scrollIntoViewIfNeeded();
    await expect(logout).toBeInViewport();
    await expect(logout).toBeEnabled();
  });

  test("account menu is not clipped in the desktop intake-detail context", async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/operator?ws=network&tab=radar&selected=layout-probe&dialog=detail");
    await expect(page.getByTestId("operator-console")).toHaveAttribute("data-intake-detail-open", "true");

    await page.getByRole("button", { name: /營運主管/, expanded: false }).click();
    const adminLink = page.getByTestId("operator-admin-link");
    const logout = page.getByRole("button", { name: "登出" });
    await expect(adminLink).toBeInViewport();
    await expect(logout).toBeInViewport();

    const hitTest = await page.evaluate(() => {
      const header = document.querySelector<HTMLElement>('[data-screen-label="Top Navigation"]');
      const hits = (element: Element | null) => {
        if (!element) return false;
        const rect = element.getBoundingClientRect();
        const top = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
        return top === element || element.contains(top);
      };
      const logoutButton = Array.from(document.querySelectorAll("button")).find(
        (button) => button.textContent?.trim() === "登出",
      );
      return {
        admin: hits(document.querySelector('[data-testid="operator-admin-link"]')),
        logout: hits(logoutButton ?? null),
        headerOverflowY: header ? getComputedStyle(header).overflowY : "missing",
      };
    });
    // Each account action is the topmost element at its own centre, and the
    // header did not turn into a scroll container that clips its popovers.
    expect(hitTest).toEqual({ admin: true, logout: true, headerOverflowY: "visible" });
  });

  test("workspace content sits on the shared page container without a second chrome", async ({ page }) => {
    for (const width of [1440, 1024, 768, 390]) {
      await page.setViewportSize({ width, height: 900 });
      for (const [workspace, titleSelector] of [
        ["store", '[data-screen-label="Store Ops 門市營運"] :is(h1, h2)'],
        ["growth", '[data-screen-label="Growth 營收成長"] [class*="headerTitle"]'],
      ] as const) {
        await openWorkspace(page, workspace);
        // Measure the row holding the workspace title, not the workspace box: a
        // second padding layer keeps the box in place but moves its content.
        const title = page.locator(titleSelector).first();
        // Bootstrap can replace the fixture workspace between the locator's
        // visibility check and evaluation. Measure the current connected row
        // within the existing assertion window, retaining both exact bounds.
        await expect(async () => {
          await expect(title).toBeVisible();
          const { rowX, shellContentX, rowWidth, shellContentWidth } = await title.evaluate((element) => {
            if (!element.isConnected) throw new Error("workspace title was replaced during bootstrap");
            const shell = document.querySelector('[data-testid="operator-console"] > main') as HTMLElement;
            const style = getComputedStyle(shell);
            const shellBox = shell.getBoundingClientRect();
            const row = element.parentElement!.getBoundingClientRect();
            const left = parseFloat(style.paddingLeft);
            return {
              rowX: row.x,
              rowWidth: row.width,
              shellContentX: shellBox.x + left,
              shellContentWidth: shellBox.width - left - parseFloat(style.paddingRight),
            };
          });
          // The shell already applies the Package 10 container padding at every
          // breakpoint; workspaces must not pad again.
          expect(Math.round(rowX), `${workspace} title row x at ${width}px`).toBe(Math.round(shellContentX));
          expect(Math.round(rowWidth), `${workspace} title row width at ${width}px`).toBeGreaterThanOrEqual(
            Math.round(shellContentWidth) - 4,
          );
        }).toPass({ timeout: 10_000 });
      }
    }

    await page.setViewportSize({ width: 1440, height: 900 });
    await openWorkspace(page, "govern");
    await expect(page.getByTestId("governance-workspace")).toBeVisible();
    await expect(page.getByRole("heading", { name: "治理稽核" })).toHaveCount(1);
    await expect(page.getByRole("heading", { level: 1, name: "治理稽核" })).toBeVisible();
    await expect(page.locator("main")).toHaveCount(1);
  });

  test("Store Ops detail fits a 390px viewport except for its scrollable strips", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await openWorkspace(page, "store");
    const detail = page.locator('[data-screen-label="Store Ops 門市營運"] section[aria-label$=" detail"]');
    await expect(detail).toBeVisible();
    await expect(page.locator("main")).toHaveCount(1);
    const clipped = await detail.evaluate((root) => {
      const limit = root.getBoundingClientRect().right + 1;
      const insideScroller = (element: Element) => {
        for (let node = element.parentElement; node && node !== root; node = node.parentElement) {
          if (["auto", "scroll"].includes(getComputedStyle(node).overflowX)) return true;
        }
        return false;
      };
      return Array.from(root.querySelectorAll("*"))
        .filter((element) => element.getBoundingClientRect().width > 0)
        .filter((element) => element.getBoundingClientRect().right > limit && !insideScroller(element))
        .map((element) => element.tagName + "." + String(element.className).slice(0, 40));
    });
    expect(clipped).toEqual([]);

    // The stage strip scrolls sideways here, so the keyboard must reach and move it.
    const stages = detail.getByRole("list", { name: "處置階段" });
    await stages.focus();
    await expect(stages).toBeFocused();
    expect(await stages.evaluate((element) => element.scrollWidth > element.clientWidth && element.scrollLeft === 0)).toBe(true);
    await page.keyboard.press("ArrowRight");
    await expect.poll(() => stages.evaluate((element) => element.scrollLeft)).toBeGreaterThan(0);
  });

  test("Listing inbox filters stay on one compact row", async ({ page }, testInfo) => {
    // Radar, its listings alias and intake detail defer scoring until a
    // candidate is opened, so the recorder starts before the first navigation.
    const scoringReads: string[] = [];
    page.on("request", (request: Request) => {
      if (new URL(request.url()).pathname.startsWith("/api/v1/operator/network-scoring")) scoringReads.push(request.url());
    });
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.addInitScript(() => window.sessionStorage.setItem("oday.operator.role", "expansion-manager"));
    await page.goto("/operator?ws=network&tab=radar");
    const search = page.getByTestId("intake-search-input");
    await expect(search).toBeVisible({ timeout: 30_000 });
    // Measure in one browser JavaScript turn to exclude mixed render samples.
    const boxes = await page.evaluate(() =>
      ["intake-search-input", "intake-filter-method", "intake-filter-stage", "intake-filter-outcome"].map(
        (id) => {
          const matches = document.querySelectorAll(`[data-testid="${id}"]`);
          if (matches.length !== 1) throw new Error(`expected exactly one ${id}, found ${matches.length}`);
          const element = matches[0];
          if (!(element instanceof HTMLElement)) throw new Error(`expected HTMLElement for ${id}`);
          const rect = element.getBoundingClientRect();
          if (getComputedStyle(element).visibility !== "visible" || !(rect.width > 0 && rect.height > 0)) {
            throw new Error(`expected visible, non-empty box for ${id}`);
          }
          return { x: rect.x, y: rect.y, width: rect.width, height: rect.height };
        },
      ),
    );
    const [searchBox, ...selects] = boxes.map((box) => box!);
    expect(searchBox.height).toBeLessThan(48);
    for (const box of selects) {
      expect(box.width).toBeLessThanOrEqual(230);
      expect(Math.abs(box.y - selects[0].y)).toBeLessThan(2);
    }

    // ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-3: offline synthetic comparison
    // of /operator?ws=network&tab=radar and /operator?ws=network&tab=listings
    // across 390/1024/1440px plus inbox stage filter/clear/reset URL checks.
    const offlineIntakes = [
      {
        id: "IN-OFFLINE-REVIEW-1",
        sourceId: "src-591",
        canonicalUrl: "https://www.591.com.tw/rent-offline-review-1.html",
        originalUrl: "https://www.591.com.tw/rent-offline-review-1.html",
        stage: "NEEDS_REVIEW",
        policy: "ASSISTED_ENTRY_ONLY",
        policyLabel: "網址單頁送件",
        policyReason: "離線覆核測試列",
        submitter: "離線測試送件人A",
        submittedBy: "offline-submitter-a",
        owner: "離線測試負責人",
        ownerSubjectId: "offline-owner-1",
        heatZoneId: "HZ-01",
        intakeMethod: "URL",
        assignmentStatus: "ASSIGNED",
        slaState: "ON_TRACK",
        submittedAt: "2026-12-20T01:00:00.000Z",
        lastObservedAt: "2026-12-20T02:00:00.000Z",
        updatedAt: "2026-12-20T03:00:00.000Z",
        dueAt: "2026-12-21T03:00:00.000Z",
        masked: false,
        restricted: false,
        rawSnapshot: null,
        snapshotId: null,
        capturedAt: null,
        parserVersion: "parser-v1",
        correlationId: "corr-offline-review-1",
        parsedFields: {},
        matchResult: {
          outcome: "POSSIBLE_MATCH",
          outcomeLabel: "疑似重複",
          targetListingId: "L-201",
          confidence: 0.85,
          agreeingSignals: [],
          contradictingSignals: [],
          summary: "離線覆核測試列",
        },
        auditEvents: [],
        version: 1,
      },
      {
        id: "IN-OFFLINE-READY-2",
        sourceId: "src-sinyi",
        canonicalUrl: "https://www.sinyi.com.tw/buy/offline-ready-2",
        originalUrl: "https://www.sinyi.com.tw/buy/offline-ready-2",
        stage: "READY",
        policy: "APPROVED_RETRIEVAL",
        policyLabel: "核准推送來源",
        policyReason: "離線就緒測試列",
        submitter: "離線測試送件人B",
        submittedBy: "offline-submitter-b",
        owner: "離線測試負責人",
        ownerSubjectId: "offline-owner-1",
        heatZoneId: "HZ-01",
        intakeMethod: "URL",
        assignmentStatus: "ASSIGNED",
        slaState: "ON_TRACK",
        submittedAt: "2026-12-20T01:10:00.000Z",
        lastObservedAt: "2026-12-20T02:10:00.000Z",
        updatedAt: "2026-12-20T03:10:00.000Z",
        dueAt: "2026-12-21T03:10:00.000Z",
        masked: false,
        restricted: false,
        rawSnapshot: null,
        snapshotId: null,
        capturedAt: null,
        parserVersion: "parser-v1",
        correlationId: "corr-offline-ready-2",
        parsedFields: {},
        matchResult: {
          outcome: "NEW",
          outcomeLabel: "新物件",
          targetListingId: null,
          confidence: 0.98,
          agreeingSignals: [],
          contradictingSignals: [],
          summary: "離線就緒測試列",
        },
        auditEvents: [],
        version: 1,
      },
      {
        id: "IN-OFFLINE-QUARANTINED-3",
        sourceId: "src-rakuya",
        canonicalUrl: "https://www.rakuya.com.tw/item/offline-quarantined-3",
        originalUrl: "https://www.rakuya.com.tw/item/offline-quarantined-3",
        stage: "QUARANTINED",
        policy: "SOURCE_BLOCKED",
        policyLabel: "網址單頁送件",
        policyReason: "離線隔離測試列",
        submitter: "離線測試送件人C",
        submittedBy: "offline-submitter-c",
        owner: "離線測試負責人",
        ownerSubjectId: "offline-owner-1",
        heatZoneId: "HZ-01",
        intakeMethod: "URL",
        assignmentStatus: "ASSIGNED",
        slaState: "ON_TRACK",
        submittedAt: "2026-12-20T01:20:00.000Z",
        lastObservedAt: "2026-12-20T02:20:00.000Z",
        updatedAt: "2026-12-20T03:20:00.000Z",
        dueAt: "2026-12-21T03:20:00.000Z",
        masked: false,
        restricted: false,
        rawSnapshot: null,
        snapshotId: null,
        capturedAt: null,
        parserVersion: "parser-v1",
        correlationId: "corr-offline-quarantined-3",
        parsedFields: {},
        matchResult: {
          outcome: "QUARANTINED",
          outcomeLabel: "隔離",
          targetListingId: null,
          confidence: 0,
          agreeingSignals: [],
          contradictingSignals: [],
          summary: "離線隔離測試列",
        },
        auditEvents: [],
        version: 1,
      },
    ];
    const allRowTestIds = offlineIntakes.map((row) => `intake-inbox-row-${row.id}`);
    const observedQueries: Array<{ intakeStage: string | null; selectedHeatZoneId: string | null }> = [];
    let delayedEmptyStage: string | null = null;
    const delayedEmptyMs = 150;
    await page.route(/\/api\/v1\/operator\/network-listings\/intake(\?.*)?$/, async (route) => {
      if (route.request().method() !== "GET") {
        await route.continue();
        return;
      }
      const params = new URL(route.request().url()).searchParams;
      const intakeStage = params.get("intakeStage");
      const savedView = params.get("savedView");
      const intakeMethod = params.get("intakeMethod");
      const matchOutcome = params.get("matchOutcome");
      const searchText = params.get("search")?.trim().toLowerCase() ?? "";
      observedQueries.push({
        intakeStage,
        selectedHeatZoneId: params.get("selectedHeatZoneId"),
      });
      if (delayedEmptyStage !== null && intakeStage === delayedEmptyStage) {
        await new Promise((resolve) => setTimeout(resolve, delayedEmptyMs));
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            items: [],
            total: 0,
            page: 1,
            pageSize: 10,
            counts: {
              needsReview: offlineIntakes.filter((item) => item.stage === "NEEDS_REVIEW").length,
              awaitingEntry: 0,
              processing: 0,
              blocked: offlineIntakes.filter((item) => item.stage === "QUARANTINED").length,
              ready: offlineIntakes.filter((item) => item.stage === "READY").length,
            },
            evidenceState: "complete",
          }),
        });
        return;
      }
      const items = offlineIntakes.filter((item) => {
        if (intakeStage && item.stage !== intakeStage) return false;
        if (intakeMethod && item.intakeMethod !== intakeMethod) return false;
        if (matchOutcome && item.matchResult.outcome !== matchOutcome) return false;
        if (savedView === "needsReview" && item.stage !== "NEEDS_REVIEW") return false;
        if (savedView === "blocked" && item.stage !== "QUARANTINED") return false;
        if (savedView === "ready" && item.stage !== "READY") return false;
        if (searchText && !`${item.id} ${item.sourceId} ${item.canonicalUrl} ${item.submitter}`.toLowerCase().includes(searchText)) return false;
        return true;
      });
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          items,
          total: items.length,
          page: 1,
          pageSize: 10,
          counts: {
            needsReview: offlineIntakes.filter((item) => item.stage === "NEEDS_REVIEW").length,
            awaitingEntry: 0,
            processing: 0,
            blocked: offlineIntakes.filter((item) => item.stage === "QUARANTINED").length,
            ready: offlineIntakes.filter((item) => item.stage === "READY").length,
          },
          evidenceState: "complete",
        }),
      });
    });

    type AliasSnapshot = {
      selectedTabTestId: string | null;
      panelScreenLabel: string | null;
      inboxRowIds: string[];
      radarListingIds: string[];
      docScrollWidth: number;
      workspaceText: string;
      screenshotSha256: string;
      urls: {
        initial: string;
        filteredNeedsReview: string;
        clearedStage: string;
        filteredReady: string;
        resetButton: string;
      };
    };
    const report: Record<string, {
      radar: Omit<AliasSnapshot, "workspaceText">;
      listings: Omit<AliasSnapshot, "workspaceText">;
      workspaceTextIdentical: boolean;
      screenshotsByteIdentical: boolean;
    }> = {};

    const waitForIntakeGet = (expectedStage: string) =>
      page.waitForResponse((response) => {
        if (response.request().method() !== "GET") return false;
        const url = new URL(response.url());
        if (url.pathname !== "/api/v1/operator/network-listings/intake") return false;
        return (url.searchParams.get("intakeStage") ?? "") === expectedStage;
      });

    const readIntakeTableRowIds = () =>
      page.evaluate(() => {
        const table = document.querySelector('[data-testid="intake-table"]');
        if (!table) return null;
        return Array.from(
          table.querySelectorAll('[data-testid^="intake-inbox-row-"]'),
        ).map((el) => el.getAttribute("data-testid") ?? "");
      });

    const assertStageFilterRow = async (
      rowId: string,
      expectedStageLabel: string,
      timeout?: number,
    ) => {
      const rowTestId = `intake-inbox-row-${rowId}`;
      await expect
        .poll(readIntakeTableRowIds, timeout ? { timeout } : undefined)
        .toEqual([rowTestId]);
      await expect(page.getByTestId(rowTestId)).toBeVisible(timeout ? { timeout } : undefined);
      await expect(page.getByTestId(`intake-row-stage-${rowId}`)).toHaveText(
        expectedStageLabel,
        timeout ? { timeout } : undefined,
      );
    };

    for (const width of [390, 1024, 1440] as const) {
      await page.setViewportSize({ width, height: 900 });
      const snapshots: Partial<Record<"radar" | "listings", AliasSnapshot>> = {};
      for (const routeTab of ["radar", "listings"] as const) {
        const intakeResponse = waitForIntakeGet("");
        const networkResponse = page.waitForResponse((response) =>
          response.request().method() === "GET"
          && new URL(response.url()).pathname === "/api/v1/operator/network-listings");
        await page.goto(`/operator?ws=network&tab=${routeTab}`);
        const [initialIntakeResp] = await Promise.all([intakeResponse, networkResponse]);
        expect(initialIntakeResp.status()).toBe(200);
        const tab = page.getByTestId("network-tab-1");
        const panel = page.getByTestId("network-panel-listings");
        const inbox = page.getByTestId("intake-inbox-view");
        await expect(tab).toBeVisible({ timeout: 30_000 });
        await expect(tab).toHaveAttribute("aria-selected", "true");
        await expect(tab).toHaveAttribute("aria-current", "page");
        await expect(tab).toContainText("物件雷達");
        await expect(tab).toContainText("Listing Radar");
        await expect(panel).toHaveAttribute("data-screen-label", "Network 物件雷達");
        await expect(inbox).toHaveAttribute("data-screen-label", "Listing Inbox 收件匣");
        await expect.poll(readIntakeTableRowIds, { timeout: 30_000 }).toEqual(allRowTestIds);
        for (const testId of allRowTestIds) {
          await expect(page.getByTestId(testId)).toBeVisible({ timeout: 30_000 });
        }
        // The workspace text also comes from two reads that settle on their own:
        // the selected listing's history and reviews. Each element below renders
        // only after its read succeeds, never while loading or on failure.
        for (const testId of ["listing-value-history", "network-tab-count-5"]) {
          await expect(page.getByTestId(testId)).toBeVisible({ timeout: 30_000 });
        }
        await page.evaluate(() => document.fonts.ready);

        const initialUrl = new URL(page.url());
        expect(initialUrl.searchParams.get("ws")).toBe("network");
        expect(initialUrl.searchParams.get("tab")).toBe(routeTab);
        const inboxRowIds = await page
          .locator('[data-testid="intake-table"] [data-testid^="intake-inbox-row-"]')
          .evaluateAll((elements) => elements.map((el) => el.getAttribute("data-testid") ?? ""));
        expect(inboxRowIds).toEqual(allRowTestIds);
        const radarListingIds = await page
          .locator('[data-testid^="listing-row-"]')
          .evaluateAll((elements) => elements.map((el) => el.getAttribute("data-listing-id") ?? ""));
        expect(radarListingIds.length).toBeGreaterThan(0);
        const docScrollWidth = await page.evaluate(() => document.documentElement.scrollWidth);
        expect(docScrollWidth, `${routeTab} overflow at ${width}px`).toBeLessThanOrEqual(width);
        const badgeLines = await page.locator('[aria-label="Listing sources"] article strong + span')
          .evaluateAll((badges) => badges.map((badge) => {
            const range = document.createRange();
            range.selectNodeContents(badge);
            return new Set(Array.from(range.getClientRects(), (rect) => Math.round(rect.top))).size;
          }));
        expect(badgeLines.length).toBeGreaterThan(0);
        expect(new Set(badgeLines), `${routeTab} source badges stay on one line at ${width}px`).toEqual(new Set([1]));
        const workspaceText = await page.getByTestId("network-find-areas-workspace").innerText();
        const screenshot = await page.screenshot();
        const screenshotSha256 = createHash("sha256").update(screenshot).digest("hex");

        const stageSelect = page.getByTestId("intake-filter-stage");
        const needsReviewResponse = waitForIntakeGet("NEEDS_REVIEW");
        await stageSelect.selectOption("NEEDS_REVIEW");
        expect((await needsReviewResponse).status()).toBe(200);
        await assertStageFilterRow("IN-OFFLINE-REVIEW-1", "待人工覆核");
        const filteredNeedsReviewUrl = new URL(page.url());
        expect(filteredNeedsReviewUrl.searchParams.get("ws")).toBe("network");
        expect(filteredNeedsReviewUrl.searchParams.get("tab")).toBe(routeTab);
        expect(filteredNeedsReviewUrl.searchParams.get("intakeStage")).toBe("NEEDS_REVIEW");
        await expect(tab).toHaveAttribute("aria-selected", "true");

        const clearResponse = waitForIntakeGet("");
        await stageSelect.selectOption("");
        expect((await clearResponse).status()).toBe(200);
        await expect.poll(readIntakeTableRowIds).toEqual(allRowTestIds);
        for (const testId of allRowTestIds) {
          await expect(page.getByTestId(testId)).toBeVisible();
        }
        const clearedStageUrl = new URL(page.url());
        expect(clearedStageUrl.searchParams.get("ws")).toBe("network");
        expect(clearedStageUrl.searchParams.get("tab")).toBe(routeTab);
        expect(clearedStageUrl.searchParams.has("intakeStage")).toBe(false);

        const readyResponse = waitForIntakeGet("READY");
        await stageSelect.selectOption("READY");
        expect((await readyResponse).status()).toBe(200);
        await assertStageFilterRow("IN-OFFLINE-READY-2", "可決策");
        const filteredReadyUrl = new URL(page.url());
        expect(filteredReadyUrl.searchParams.get("ws")).toBe("network");
        expect(filteredReadyUrl.searchParams.get("tab")).toBe(routeTab);
        expect(filteredReadyUrl.searchParams.get("intakeStage")).toBe("READY");
        await expect(tab).toHaveAttribute("aria-selected", "true");

        const resetResponse = waitForIntakeGet("");
        await page.getByTestId("intake-filter-reset").click();
        expect((await resetResponse).status()).toBe(200);
        await expect(stageSelect).toHaveValue("");
        await expect.poll(readIntakeTableRowIds).toEqual(allRowTestIds);
        for (const testId of allRowTestIds) {
          await expect(page.getByTestId(testId)).toBeVisible();
        }
        const resetButtonUrl = new URL(page.url());
        expect(resetButtonUrl.searchParams.get("ws")).toBe("network");
        expect(resetButtonUrl.searchParams.get("tab")).toBe(routeTab);
        expect(resetButtonUrl.searchParams.has("intakeStage")).toBe(false);
        expect(resetButtonUrl.searchParams.get("heatZoneId")).toBe("");

        snapshots[routeTab] = {
          selectedTabTestId: "network-tab-1",
          panelScreenLabel: await panel.getAttribute("data-screen-label"),
          inboxRowIds,
          radarListingIds,
          docScrollWidth,
          workspaceText,
          screenshotSha256,
          urls: {
            initial: initialUrl.pathname + initialUrl.search,
            filteredNeedsReview: filteredNeedsReviewUrl.pathname + filteredNeedsReviewUrl.search,
            clearedStage: clearedStageUrl.pathname + clearedStageUrl.search,
            filteredReady: filteredReadyUrl.pathname + filteredReadyUrl.search,
            resetButton: resetButtonUrl.pathname + resetButtonUrl.search,
          },
        };
        expect(scoringReads, `${routeTab} must not preload scoring at ${width}px`).toEqual([]);

        await page.getByTestId("intake-row-open-IN-OFFLINE-REVIEW-1").click();
        await expect(page.getByTestId("intake-detail-id")).toHaveText("IN-OFFLINE-REVIEW-1");
        await expect(page.getByTestId("network-find-areas-workspace")).toHaveAttribute("data-intake-detail-open", "true");
        await page.goBack();
        await expect.poll(readIntakeTableRowIds).toEqual(allRowTestIds);
        expect(scoringReads, `${routeTab} intake detail must not preload scoring at ${width}px`).toEqual([]);
      }

      const radar = snapshots.radar!;
      const listings = snapshots.listings!;
      expect(listings.selectedTabTestId).toBe(radar.selectedTabTestId);
      expect(listings.panelScreenLabel).toBe(radar.panelScreenLabel);
      expect(listings.inboxRowIds).toEqual(radar.inboxRowIds);
      expect(listings.radarListingIds).toEqual(radar.radarListingIds);
      expect(listings.workspaceText).toBe(radar.workspaceText);
      const { workspaceText: _radarText, ...radarReport } = radar;
      const { workspaceText: _listingsText, ...listingsReport } = listings;
      report[String(width)] = {
        radar: radarReport,
        listings: listingsReport,
        workspaceTextIdentical: _listingsText === _radarText,
        screenshotsByteIdentical: listings.screenshotSha256 === radar.screenshotSha256,
      };
    }

    // Negative check: a delayed empty filtered response must not false-pass
    // via stale 3-row DOM, loading unmount, or empty-state unmount.
    const guardStageSelect = page.getByTestId("intake-filter-stage");
    await expect.poll(readIntakeTableRowIds).toEqual(allRowTestIds);
    delayedEmptyStage = "NEEDS_REVIEW";
    try {
      const delayedEmptyResponse = waitForIntakeGet("NEEDS_REVIEW");
      await guardStageSelect.selectOption("NEEDS_REVIEW");
      const [emptyResponse] = await Promise.all([
        delayedEmptyResponse,
        expect(assertStageFilterRow("IN-OFFLINE-REVIEW-1", "待人工覆核", 600)).rejects.toThrow(),
      ]);
      expect(emptyResponse.status()).toBe(200);
      await expect(page.getByTestId("intake-inbox-empty")).toBeVisible();
      await expect(assertStageFilterRow("IN-OFFLINE-REVIEW-1", "待人工覆核", 300)).rejects.toThrow();
    } finally {
      delayedEmptyStage = null;
    }
    const restoreAfterEmptyGuard = waitForIntakeGet("");
    await guardStageSelect.selectOption("");
    expect((await restoreAfterEmptyGuard).status()).toBe(200);
    await expect.poll(readIntakeTableRowIds).toEqual(allRowTestIds);

    // A direct detail link mounts without the inbox, so check it separately.
    await page.goto("/intake/IN-OFFLINE-REVIEW-1?ws=network&tab=radar");
    await expect(page.getByTestId("intake-detail-id")).toHaveText("IN-OFFLINE-REVIEW-1", { timeout: 30_000 });
    expect(scoringReads, "direct intake detail must not preload scoring").toEqual([]);

    // Opening a candidate is what reads scoring. Only the listing relation is
    // synthetic here; the accepted score comes from the real endpoint.
    let relationCurrent = true;
    await page.route(/\/api\/v1\/operator\/network-listings(\?.*)?$/, async (route) => {
      const response = await route.fetch();
      const body = await response.json();
      const candidate = { id: "CS-1001", listingId: "L-2024", heatZoneId: "HZ-01", title: "合成候選點", address: null,
        status: "new", score: null, recommendation: null, modelVersion: null, datasetSnapshotId: null, missingData: [] };
      await route.fulfill({ response, json: { ...body,
        listings: body.listings.map((row: { id: string }) =>
          row.id === "L-2024" ? { ...row, candidateId: relationCurrent ? candidate.id : null } : row),
        candidates: [...body.candidates.filter((row: { id: string }) => row.id !== candidate.id),
          ...(relationCurrent ? [candidate] : [])],
      } });
    });
    const openCandidate = page.getByTestId("listing-navigate-L-2024");
    const openRadar = async () => {
      scoringReads.length = 0;
      await page.goto("/operator?ws=network&tab=radar");
      await expect(openCandidate).toHaveText("前往候選點", { timeout: 30_000 });
      await expect(openCandidate).toBeEnabled();
      await expect(page.getByTestId("network-tab-count-5")).toBeVisible({ timeout: 30_000 });
      expect(scoringReads, "a listed candidate must not preload scoring").toEqual([]);
    };
    const expectRefused = async (message: string) => {
      const reads = scoringReads.length;
      await openCandidate.click();
      await expect.poll(() => scoringReads.length).toBe(reads + 1);
      await expect(openCandidate).not.toHaveText("處理中…");
      await expect(page.getByRole("alert").filter({ hasText: message })).toBeVisible();
      expect(new URL(page.url()).searchParams.get("tab")).toBe("radar");
      await expect(page.getByTestId("network-tab-1")).toHaveAttribute("aria-selected", "true");
    };
    const scoringPath = /\/api\/v1\/operator\/network-scoring(\?.*)?$/;
    type ScoringRow = { id: string; listingId: string };
    await openRadar();
    await page.route(scoringPath, (route) => route.fulfill({ status: 403, json: { detail: "synthetic scoring denial" } }));
    await expectRefused("指定候選點目前無法讀取");
    await page.unroute(scoringPath);
    for (const rewrite of [
      (rows: ScoringRow[]) => rows.map((row) => row.id === "CS-1001" ? { ...row, listingId: "L-2025" } : row),
      (rows: ScoringRow[]) => rows.filter((row) => row.id !== "CS-1001"),
    ]) {
      await page.route(scoringPath, async (route) => {
        const response = await route.fetch();
        const body = await response.json();
        await route.fulfill({ response, json: { ...body, candidates: rewrite(body.candidates) } });
      });
      await expectRefused("指定候選點目前無法讀取");
      await page.unroute(scoringPath);
    }
    relationCurrent = false;
    await expectRefused("關聯已變更或目前不可存取");

    relationCurrent = true;
    await openRadar();
    const scoreResponse = page.waitForResponse((response) => scoringPath.test(response.url()));
    await openCandidate.click();
    const score = await scoreResponse;
    expect(score.status()).toBe(200);
    expect((await score.json()).candidates.map((row: ScoringRow) => [row.id, row.listingId])).toContainEqual(["CS-1001", "L-2024"]);
    await expect(page).toHaveURL((url) => url.searchParams.get("tab") === "candidates"
      && url.searchParams.get("candidate") === "CS-1001");
    await expect(page.getByTestId("candidate-row-CS-1001")).toHaveAttribute("data-active", "true");
    // The candidate page re-reads the relation. Let that read finish here, or
    // its failure at teardown is reported against the next test.
    await page.unrouteAll({ behavior: "wait" });

    await testInfo.attach("radar-vs-listings-alias-3widths.json", {
      body: JSON.stringify({
        scope: "offline-synthetic-only",
        notRemoteVisualApproval: true,
        delayedEmptyFilterRejected: true,
        observedQueries,
        byWidth: report,
      }, null, 2),
      contentType: "application/json",
    });
  });

  test("header does not change when workspace content is replaced by a data gate", async ({ page }, testInfo) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await openWorkspace(page, "today");
    // Isolate the audit's CSS question in one browser JavaScript turn.
    // Preserve the original Node objects and restore them in finally before
    // React can commit another bootstrap render. This controlled comparison
    // does not claim a real API failure or authenticated data-gate transition.
    const { current: withContent, gated: withoutContent } = await page.evaluate(
      measureHeaderInDocument, true,
    );

    expect(withoutContent).toEqual(withContent);
    await expect(page.getByTestId("operator-topbar-inner")).toBeVisible();
    await expect(page.locator('[data-testid="operator-console"] > main')).not.toBeEmpty();

    await expectFixtureModeHeadingHierarchy(page, testInfo);
  });
});

/**
 * Network 找區域 against Package 10 S05 (audit content-parity-20261009 and
 * ODP-UI-NETWORK-FIND-AREAS-PARITY-001). Design reference at 1440: one header
 * row, tabs 212px below the header, a 206 / 836 / 330 grid, a 426px map with
 * the tray directly under it, nine single-line lenses, and a zone detail with
 * a big score, a fact table, why/risk lists, a next-step box and 1 + 5 actions.
 */
test.describe("Network Find Areas Package 10 layout", () => {
  async function openFindAreas(page: Page, width: number) {
    await page.setViewportSize({ width, height: 900 });
    await page.addInitScript(() => window.sessionStorage.setItem("oday.operator.role", "expansion-manager"));
    await page.goto("/operator?ws=network");
    await expect(page.getByTestId("find-areas-zone-detail")).toBeVisible({ timeout: 30_000 });
  }

  test("1440px geometry matches the design grid", async ({ page }, testInfo) => {
    // Bind the geometry to the owning scoped API read, not the transient
    // direct HeatZone binding or the client fixture shown before it settles.
    const networkRead = page.waitForResponse((response) =>
      response.request().method() === "GET"
      && new URL(response.url()).pathname === "/api/v1/operator/network-listings");
    await openFindAreas(page, 1440);
    const response = await networkRead;
    expect(response.status()).toBe(200);
    const snapshot = await response.json() as {
      source?: string;
      selectedHeatZoneId?: string;
      heatZones?: OperatorHeatZone[];
      heatZoneAvailability?: { state?: string; source?: string };
    };
    expect(snapshot.source).toBe("api");
    expect(Array.isArray(snapshot.heatZones)).toBe(true);
    expect(snapshot.heatZones!.length).toBeGreaterThan(0);
    expect(snapshot.heatZoneAvailability?.state).not.toBe("unavailable");
    const selectedZones = snapshot.heatZones!.filter((zone) => zone.id === snapshot.selectedHeatZoneId);
    expect(selectedZones).toHaveLength(1);
    const selectedZone = selectedZones[0]!;
    const recorded = selectedZone.recordedMap;
    // An explicit null projection is malformed, not an absent legacy field.
    if (recorded !== undefined) {
      expect(recorded).toMatchObject({ id: selectedZone.id });
      expect(snapshot.heatZoneAvailability).toMatchObject({ state: "available", source: "canonical-heatzone" });
    }
    const factLabels = recorded ? [
      "未滿足需求", "店型適配", "競爭壓力", "自家稀釋風險", "租金可行性", "物件供給", "資料信心", "評估模式",
    ] : [
      "需求缺口", "競店壓力", "自家稀釋", "租金帶", "租金可行性", "可用物件", "資料信心",
    ];
    await expect(page.getByTestId("find-areas-tray").locator('button[aria-current="true"]'))
      .toHaveAttribute("data-zone-id", selectedZone.id);
    await expect(page.getByTestId("find-areas-zone-detail").getByRole("heading", { level: 3 }))
      .toHaveText(selectedZone.label);
    const facts = page.getByTestId("find-areas-zone-facts");
    await expect(facts.locator("dt")).toHaveText(factLabels);
    const confidence = recorded ? recorded.confidence : selectedZone.confidence;
    const confidenceValue = facts.locator("div")
      .filter({ has: page.getByText("資料信心", { exact: true }) }).locator("dd");
    if (recorded || confidence === null) {
      await expect(confidenceValue).toHaveText(confidence === null ? "未評估" : `${Math.round(confidence * 100)}%`);
    } else {
      await expect(confidenceValue).toHaveText(new RegExp(`^[^0-9]*${Math.round(confidence * 100)}%[^0-9]*$`));
    }
    const g = await page.evaluate(() => {
      const box = (selector: string) => {
        const element = document.querySelector<HTMLElement>(selector);
        if (!element) throw new Error(`missing ${selector}`);
        const rect = element.getBoundingClientRect();
        return { x: rect.x, y: rect.y + window.scrollY, w: rect.width, h: rect.height, bottom: rect.bottom + window.scrollY };
      };
      const header = box('[data-testid="network-header"]');
      const headerParts = Array.from(
        document.querySelectorAll<HTMLElement>('[data-testid="network-header"] > h1, [data-testid="network-header"] > p, [data-testid="network-header-stats"] > li'),
      ).map((element) => {
        const rect = element.getBoundingClientRect();
        return rect.y + rect.height / 2;
      });
      const panel = document.querySelector<HTMLElement>('[data-testid="network-panel-find-areas"]')!;
      const lensButtons = Array.from(document.querySelectorAll<HTMLElement>('[data-testid="find-areas-lens-list"] button'));
      const actions = Array.from(document.querySelectorAll<HTMLElement>('[data-testid="find-areas-zone-actions"] button'));
      const tray = box('[data-testid="find-areas-tray"]');
      return {
        actions: actions.map((button) => ({ text: button.textContent, bg: getComputedStyle(button).backgroundColor })),
        bigScoreFont: getComputedStyle(document.querySelector('[data-testid="find-areas-zone-score"]')!).fontSize,
        columns: Array.from(panel.children).map((child) => Math.round(child.getBoundingClientRect().width)),
        docScrollWidth: document.documentElement.scrollWidth,
        facts: Array.from(document.querySelectorAll('[data-testid="find-areas-zone-facts"] > div'), (row) => ({
          label: row.querySelector("dt")?.textContent,
          value: row.querySelector("dd")?.textContent,
        })),
        header,
        headerCenters: headerParts,
        headerText: document.querySelector('[data-testid="network-header"]')!.textContent,
        lensHeights: lensButtons.map((button) => Math.round(button.getBoundingClientRect().height)),
        lensTexts: lensButtons.map((button) => button.textContent),
        legend: document.querySelector('[aria-labelledby="find-areas-legend-title"]')!.textContent,
        map: box('[data-testid="find-areas-map-frame"]'),
        panelX: panel.getBoundingClientRect().x,
        tabBadge: document.querySelector('[data-testid^="network-tab-count-"]')?.textContent ?? null,
        tabs: box('[aria-label="Network tabs"]'),
        trayHeadingY: box("#find-areas-tray-title").y,
        trayY: tray.y,
      };
    });

    expect(g.docScrollWidth).toBeLessThanOrEqual(1440);
    // One header row: title, summary and four chips share a centre line.
    expect(g.header.h).toBeLessThanOrEqual(44);
    expect(g.headerCenters).toHaveLength(6);
    for (const center of g.headerCenters) expect(Math.abs(center - g.headerCenters[0])).toBeLessThanOrEqual(4);
    expect(g.headerText).not.toMatch(/HeatZones|listings|avg confidence|NETWORK/);
    // Tabs sit right under header + stepper (design: 212px below the header top).
    expect(g.tabs.y - g.header.y).toBeLessThanOrEqual(215);
    expect(g.tabBadge).toMatch(/^[1-9]\d*$/);
    // 206 / 836 / 330 with 14px gaps from the 20px content edge.
    expect(Math.round(g.panelX)).toBe(20);
    expect(g.columns).toEqual([206, 836, 330]);
    // 426px map, tray heading right under it — no dead band.
    expect(Math.round(g.map.h)).toBe(426);
    expect(g.trayHeadingY - g.map.bottom).toBeLessThanOrEqual(12);
    expect(g.trayY).toBeGreaterThan(g.map.bottom);
    // Nine single-line Chinese lenses.
    expect(g.lensTexts).toEqual([
      "需求熱度", "Oday G2 適配", "競店壓力", "自家稀釋", "租金可行性", "住宅／學區／商圈", "交通／人流", "未滿足需求", "資料信心",
    ]);
    for (const height of g.lensHeights) expect(height).toBeLessThanOrEqual(34);
    expect(g.legend).toContain("HeatZone ≥ 80");
    expect(g.legend).not.toMatch(/High lens fit|Watch tradeoff|Risk pressure/);
    // Package 10 has one primary, URL intake and four secondary actions.
    expect(g.bigScoreFont).toBe("22px");
    expect(g.facts.map((row) => row.label)).toEqual(factLabels);
    if (recorded) {
      // Missing source facts stay unknown; counts and a score do not supply them.
      expect(g.facts.find((row) => row.label === "競爭壓力")?.value).toBe(
        recorded.competitorPressureScore == null ? "未評估" : `${Math.round(recorded.competitorPressureScore * 100)}%`,
      );
      expect(g.facts.find((row) => row.label === "評估模式")?.value).toBe(
        recorded.executionMode === "SHADOW" ? "影子評估" : recorded.executionMode || "未知",
      );
    }
    expect(g.actions.map((action) => action.text)).toContain("＋ 從網址新增物件（帶入本區）");
    expect(g.actions).toHaveLength(6);
    expect(g.actions.slice(3).map((action) => action.text)).toEqual([
      "指派找點任務", "建立物件搜尋條件", "加入季度展店計畫",
    ]);
    expect(g.actions[0].bg).toBe("rgb(46, 58, 151)");
    for (const action of g.actions.slice(1)) expect(action.bg).not.toBe("rgb(46, 58, 151)");
    await testInfo.attach("find-areas-owning-api-projection.json", {
      body: JSON.stringify({ source: snapshot.source, selectedHeatZoneId: snapshot.selectedHeatZoneId,
        requestSelectedHeatZoneId: new URL(response.url()).searchParams.get("selectedHeatZoneId"),
        rowContract: recorded ? "recorded-map" : "operator-zone", factLabels, confidence,
        availability: snapshot.heatZoneAvailability,
        modelVersion: recorded?.modelVersion, featureVersion: recorded?.featureVersion,
        sourceSnapshotIds: recorded?.sourceSnapshotIds }, null, 2),
      contentType: "application/json",
    });
  });

  test("map draws the offline basemap under a lens caption without developer strings", async ({ page }, testInfo) => {
    await openFindAreas(page, 1440);
    const status = page.getByTestId("heat-zone-map-status");
    await expect(status).toHaveText(/^HeatZone Lens：需求熱度 · /, { timeout: 30_000 });
    await expect(status).not.toHaveText(/snap-|network-ops-local|MapLibre|layers/);
    await expect
      .poll(
        () =>
          page.evaluate(() => {
            const map = window.__odpMaplibreMap;
            return map?.isStyleLoaded() ? map.getStyle().layers.map((layer: { id: string }) => layer.id) : [];
          }),
        { timeout: 30_000 },
      )
      .toEqual(expect.arrayContaining(["odp-schematic-river", "odp-schematic-road", "odp-local-heatzone-fill"]));

    await page.getByRole("button", { name: "資料信心" }).click();
    await expect(status).toHaveText(/^HeatZone Lens：資料信心 · /);
    await expect(page.getByText("依「資料信心」排序")).toBeVisible();

    await expectGanttContrastAndAriaStructure(page, testInfo);
  });

  test("390px stacks lens, map and zone detail inside the viewport", async ({ page }, testInfo) => {
    test.setTimeout(120_000);
    await ensureSelectedRebalanceScenario(page);
    await openFindAreas(page, 390);
    const g = await page.evaluate(() => {
      const rect = (selector: string) => document.querySelector<HTMLElement>(selector)!.getBoundingClientRect();
      const panel = document.querySelector<HTMLElement>('[data-testid="network-panel-find-areas"]')!;
      const limit = document.documentElement.clientWidth + 0.5;
      const insideScroller = (element: Element) => {
        for (let node = element.parentElement; node && node !== panel; node = node.parentElement) {
          if (["auto", "scroll"].includes(getComputedStyle(node).overflowX)) return true;
        }
        return false;
      };
      return {
        detailTop: rect('[data-testid="find-areas-zone-detail"]').top,
        docScrollWidth: document.documentElement.scrollWidth,
        lensBottom: rect('[data-testid="find-areas-lens-list"]').bottom,
        lensScrolls: getComputedStyle(document.querySelector('[data-testid="find-areas-lens-list"]')!).overflowX,
        mapBottom: rect('[data-testid="find-areas-map-frame"]').bottom,
        mapTop: rect('[data-testid="find-areas-map-frame"]').top,
        offscreen: Array.from(panel.querySelectorAll("*"))
          .filter((element) => element.getBoundingClientRect().width > 0)
          .filter((element) => element.getBoundingClientRect().right > limit && !insideScroller(element))
          .map((element) => element.tagName + "." + String(element.className).slice(0, 40)),
        trayTop: rect('[data-testid="find-areas-tray"]').top,
      };
    });
    expect(g.docScrollWidth).toBeLessThanOrEqual(390);
    expect(g.offscreen).toEqual([]);
    expect(g.lensScrolls).toBe("auto");
    expect(g.mapTop).toBeGreaterThan(g.lensBottom);
    expect(g.detailTop).toBeGreaterThan(g.mapBottom);
    expect(g.trayTop).toBeGreaterThan(g.detailTop);

    // The other Network tabs keep one page h1, no axe violation and no page
    // overflow at the same width; the comparison table scrolls by keyboard.
    for (const [tab, panelId] of [
      ["score", "network-panel-sitescore"], ["compare", "network-panel-compare"], ["review", "network-panel-review"],
      ["rebalance", "network-panel-rebalance"], ["composition", "heatzone-merge-split-panel"],
    ] as const) {
      // Observe only the tab with the chart: its frame callback must not add
      // work to the map and comparison pages before it.
      if (tab === "rebalance") await page.addInitScript(installGanttToggleWatch);
      await page.goto(`/operator?ws=network&tab=${tab}`);
      await expect(page.getByTestId(panelId)).toBeVisible({ timeout: 30_000 });
      await expect(page.getByRole("heading", { level: 1 })).toHaveCount(1);
      // Before axe, so the full-page audit always includes the chart.
      if (tab === "rebalance") await expect(page.getByTestId("netplan-gantt-chart")).toBeVisible({ timeout: 30_000 });
      const audit = await new AxeBuilder({ page }).analyze();
      expect(audit.violations.map((rule) => [rule.id, rule.nodes.map((node) => node.target)]), tab).toEqual([]);
      expect(await page.evaluate(() => document.documentElement.scrollWidth), tab).toBeLessThanOrEqual(390);
      if (tab === "rebalance") {
        // Seeded data; re-entry and every trigger run on the synthetic plan in
        // expectGanttContrastAndAriaStructure, whose chart is always mounted.
        await testInfo.attach("gantt-toggle-frames.json", {
          body: JSON.stringify([
            await expectGanttToggleFrames(page, "gantt", "390px seeded entry"),
            await switchGanttView(page, "table", "click", 390),
            await switchGanttView(page, "gantt", "Enter", 390),
          ], null, 2),
          contentType: "application/json",
        });
      }
      if (tab === "compare") {
        const table = page.getByRole("region", { name: /比較表/ });
        await table.focus();
        await page.keyboard.press("ArrowRight");
        await expect.poll(() => table.evaluate((element) => element.scrollLeft)).toBeGreaterThan(0);
      }
    }
  });

  test("canonical native: 從網址新增物件 preserves the selected zone context and opens the formal URL form", async ({ page }, testInfo) => {
    const input = nativeBrowserInput();
    expect(input.find_areas_zone_ids).toHaveLength(2);
    expect(input.fresh_urls.find_areas).toBeTruthy();
    await page.setViewportSize({ width: 1440, height: 900 });
    await loginNativeSession(page, input);
    const reading = page.waitForResponse((response) => response.request().method() === "GET"
      && new URL(response.url()).pathname === "/api/v1/operator/network-listings");
    await page.goto("/operator?ws=network");
    const response = await reading;
    expect(response.status(), await response.text()).toBe(200);
    const snapshot = await response.json();
    expect(snapshot).toMatchObject({ source: "api",
      selectedHeatZoneId: input.find_areas_zone_ids[0],
      heatZoneAvailability: { state: "available", source: "canonical-heatzone" } });
    expect(snapshot.heatZones.map((zone: OperatorHeatZone) => zone.id)).toEqual(input.find_areas_zone_ids);
    // Select a different actual scoped row. Neither the default HZ-01 label nor
    // a display name can be treated as an authenticated native scope UUID.
    const selected = input.find_areas_zone_ids[1];
    const zone = snapshot.heatZones.find((row: OperatorHeatZone) => row.id === selected)!;
    const tray = page.getByTestId("find-areas-tray");
    await tray.locator(`button[data-zone-id="${selected}"]`).click();
    await expect(tray.locator('button[aria-current="true"]')).toHaveAttribute("data-zone-id", selected);
    await expect(page.getByTestId("find-areas-zone-detail").getByRole("heading", { level: 3 })).toHaveText(zone.label);
    const add = page.getByRole("button", { name: "＋ 從網址新增物件（帶入本區）" });
    await expect(add).toBeEnabled();
    await add.click();
    await expect(page.getByTestId("intake-url-input")).toBeVisible({ timeout: 30_000 });
    const opened = new URL(page.url());
    expect(opened.searchParams.get("tab")).toBe("radar");
    expect(opened.searchParams.get("dialog")).toBe("add");
    expect(opened.searchParams.get("heatZoneId")).toBe(selected);
    expect(opened.searchParams.get("intakeKind")).toBe("canonical");
    await expect(page.getByTestId("intake-area-select")).toHaveCount(0);
    // The existing form requires a genuinely explicit scope and reason. The
    // carried navigation context must not silently become command authority.
    const { receipt, body } = await submitNativeURL(page, input, input.fresh_urls.find_areas!,
      "從實際選取的合成區域送件，明確選擇正式範圍；區域導航不代替送件授權。");
    expect(body.scope).toEqual(input.fresh_scope);
    expect(body.scope.heat_zone_id).toBeNull();
    expect(new URL(page.url()).searchParams.get("heatZoneId")).toBe(selected);
    const read = await page.request.get(`/api/v1/canonical-intakes/${receipt.intake_id}`);
    expect(read.status(), await read.text()).toBe(200);
    expect(await read.json()).toMatchObject({ intake_id: receipt.intake_id,
      processing_state: "SUBMITTED", version: 1, scope: input.fresh_scope, resolution: null });
    await page.reload();
    await expect(page.getByTestId("intake-detail-id")).toHaveText(receipt.intake_id);
    await expect(page.getByTestId("intake-detail-stage")).toHaveText("已送出");
    expect(new URL(page.url()).searchParams.get("heatZoneId")).toBe(selected);

    await expectNonFixtureErrorGateHeadings(page, testInfo);
  });
});
