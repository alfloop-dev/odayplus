import { expect, request as playwrightRequest, test } from "@playwright/test";
import { randomUUID } from "node:crypto";
import { primeOperatorPersona } from "./_operatorPersona";
import {
  acquireOperatorBackendLock,
  releaseOperatorBackendLock,
} from "./_operatorBackendLock";

const API_BASE_URL = process.env.ODP_API_BASE_URL ?? "http://127.0.0.1:8099";
// Manager identity: the staff role's record-owner filter would blank the
// listings array and turn every durable API assertion below into a vacuous
// pass against an empty payload.
const NETWORK_HEADERS = {
  "x-subject-id": "operator-expansion-manager",
  "x-roles": "expansion_user,site_reviewer",
  "x-operator-role": "expansion-manager",
  "x-tenant-id": "tenant-a",
};

test.describe.configure({ mode: "serial" });

// This file's reset wipes the shared operator backend, which other spec files
// also reset; hold the lock for its whole run. See ./_operatorBackendLock.ts.
test.beforeAll(async () => {
  await acquireOperatorBackendLock();
});

test.afterAll(() => {
  releaseOperatorBackendLock();
});

test.describe("ODP-OC-R4-005 Network Listing Radar", () => {
  test.beforeEach(async ({ page }) => {
    await primeOperatorPersona(page, "expansion-manager");
    const api = await apiContext();
    const reset = await api.post("/api/v1/operator/network-listings/reset");
    expect(reset.status()).toBe(200);
    await api.dispose();
  });

  test("HZ-01 fixture candidate CS-1001 is selected by read-only L-2024 navigation", async ({
    page,
  }) => {
    // This journey now includes fixture API setup and two durable reloads.
    // Keep the existing per-assertion deadlines within a whole-case budget.
    test.setTimeout(60_000);
    test.info().annotations.push({
      type: "scope",
      description:
        "Local fixture compatibility and existing-record navigation; canonical PostgreSQL promotion approval is covered by the assisted-intake journey.",
    });
    await page.goto("/operator?ws=network");
    await expect(
      page.getByTestId("network-find-areas-workspace"),
    ).toBeVisible({ timeout: 15_000 });
    await expect(page.getByTestId("network-expansion-stepper")).toBeVisible();
    // The fixture workflow needs both current API snapshots before its steps settle.
    await expect(page.getByTestId("network-workflow-context-notice")).toHaveCount(
      0, { timeout: 15_000 },
    );
    await expect(page.getByTestId("network-step-find")).toContainText(
      "completed",
    );
    await expect(page.getByTestId("network-step-radar")).toContainText(
      "current",
    );
    await expect(page.getByTestId("network-step-sitescore")).toContainText(
      "blocked",
    );

    await expect(async () => {
      await page.getByTestId("network-tab-1").click();
      await expect(page.getByTestId("listing-zone-filter-chip")).toContainText(
        "HZ-01",
      );
    }).toPass({ timeout: 15_000 });
    // The tab renders optimistically; wait for its durable URL before reloading.
    await expect(page).toHaveURL(
      (url) => url.searchParams.get("tab") === "radar",
      { timeout: 15_000 },
    );
    await expect(
      page.getByTestId("network-listing-table").locator('[data-listing-id="L-2024"]'),
    ).toBeVisible({ timeout: 15_000 });
    await expect(page.getByTestId("listing-row-L-2024")).toContainText("檢核通過");

    // Prepare the existing candidate through the local fixture API. This is
    // setup for navigation, not evidence of production promotion approval.
    const fixtureApi = await apiContext();
    const converted = await fixtureApi.post(
      "/api/v1/operator/network-listings/listings/L-2024/convert",
      {
        headers: {
          "X-Correlation-Id": randomUUID(),
          "Idempotency-Key": `fixture-navigation-${randomUUID()}`,
        },
        data: {
          actorRoleId: "expansion-manager",
          reason: "Prepare the local synthetic Candidate navigation fixture.",
          riskAcknowledged: true,
          riskSummary: "Explicit local fixture setup for existing-record navigation.",
        },
      },
    );
    expect(converted.status(), await converted.text()).toBe(200);
    expect(await converted.json()).toMatchObject({
      listing: { id: "L-2024", status: "candidate", candidateId: "CS-1001" },
      candidate: { id: "CS-1001", listingId: "L-2024" },
      candidateCount: 1,
    });
    await fixtureApi.dispose();
    await page.reload();
    await expect(page.getByTestId("network-panel-listings")).toBeVisible({
      timeout: 15_000,
    });

    const navigationConversionPosts: string[] = [];
    page.on("request", (request) => {
      if (
        request.method() === "POST" &&
        /\/network-listings\/listings\/[^/]+\/convert$/.test(new URL(request.url()).pathname)
      ) {
        navigationConversionPosts.push(request.url());
      }
    });
    await page.getByTestId("listing-navigate-L-2024").click();
    await expect(page).toHaveURL((url) => url.searchParams.get("candidate") === "CS-1001");
    await expect(page.getByTestId("network-panel-candidates")).toBeVisible();
    await expect(page.getByTestId("candidate-row-CS-1001")).toHaveAttribute("data-active", "true");
    await expect(
      page.getByTestId("network-candidate-table").locator('[data-candidate-id="CS-1001"]'),
    ).toBeVisible();
    await expect(page.getByTestId("network-candidate-table")).toContainText(
      "SiteScore v2.3",
    );
    await expect(page.getByTestId("network-step-candidate")).toContainText(
      "current",
    );
    await expect(page.getByTestId("network-step-sitescore")).toContainText(
      "next",
    );
    await page.reload();
    await expect(page).toHaveURL((url) => url.searchParams.get("candidate") === "CS-1001");
    await expect(page.getByTestId("candidate-row-CS-1001")).toHaveAttribute(
      "data-active", "true", { timeout: 15_000 },
    );
    expect(navigationConversionPosts).toEqual([]);

    const api = await apiContext();
    const snapshot = await api.get("/api/v1/operator/network-listings");
    expect(snapshot.status()).toBe(200);
    const body = await snapshot.json();
    const cs1001 = body.candidates.filter(
      (candidate: { id: string }) => candidate.id === "CS-1001",
    );
    expect(cs1001).toHaveLength(1);
    const listing = body.listings.find(
      (item: { id: string }) => item.id === "L-2024",
    );
    expect(listing).toMatchObject({
      status: "candidate",
      candidateId: "CS-1001",
    });
    await api.dispose();
  });

  test("L-2029 merge retains evidence and L-2030 archives with reason", async ({
    page,
  }) => {
    await openRadarAsExpansionManager(page);
    await expect(page.getByTestId("listing-row-L-2029")).toContainText(
      "EV-L-2029-RAW-591",
    );

    // ODP-OC-R5-011: merge is a high-impact write committed through a real
    // confirmation surface — the operator writes their own reason and must
    // acknowledge the exact risk summary the dialog rendered.
    await page.getByTestId("merge-L-2029").click();
    await expect(page.getByTestId("listing-merge-dialog")).toBeVisible();
    await expect(page.getByTestId("listing-merge-risk-summary")).toContainText(
      "將把 L-2029 標記為 L-2025 的重複",
    );

    await page.getByTestId("listing-merge-reason").fill(OPERATOR_REASON);
    await page.getByTestId("listing-merge-risk-ack").click();
    await page.getByTestId("listing-merge-submit").click();

    await expect(page.getByTestId("listing-merge-dialog")).toBeHidden();
    await expect(page.getByTestId("listing-row-L-2029")).toContainText(
      "已併入 L-2025",
    );
    await expect(page.getByTestId("listing-row-L-2025")).toContainText(
      "EV-L-2029-RAW-591",
    );

    await page.getByTestId("archive-L-2030").click();
    await expect(page.getByTestId("listing-archive-dialog")).toBeVisible();
    await expect(page.getByTestId("listing-archive-reason")).toHaveValue("");
    await page.getByTestId("listing-archive-reason").fill("Hard-rule archive");
    await page.getByTestId("listing-archive-submit").click();
    await expect(page.getByTestId("listing-archive-dialog")).toBeHidden();
    await expect(page.getByTestId("listing-row-L-2030")).toContainText("封存");
    await expect(page.getByTestId("listing-row-L-2030")).toContainText(
      "Hard-rule archive",
    );

    const api = await apiContext();
    const snapshot = await api.get("/api/v1/operator/network-listings");
    const body = await snapshot.json();
    const source = body.listings.find(
      (item: { id: string }) => item.id === "L-2029",
    );
    const target = body.listings.find(
      (item: { id: string }) => item.id === "L-2025",
    );
    const archived = body.listings.find(
      (item: { id: string }) => item.id === "L-2030",
    );
    expect(source.sourceEvidence).toContain("EV-L-2029-RAW-591");
    expect(source.mergedIntoId).toBe("L-2025");
    expect(target.sourceEvidence).toContain("EV-L-2029-RAW-591");
    expect(archived.status).toBe("archived");
    expect(archived.archivedReason).toContain("Hard-rule archive");

    // The reason the operator typed and the risk summary they acknowledged both
    // reach the audit event — not a default invented by the UI.
    const mergeAudit = body.auditEvents.find(
      (event: { action: string; targetId: string }) =>
        event.action === "listing.merge" && event.targetId === "L-2025",
    );
    expect(mergeAudit).toBeTruthy();
    expect(mergeAudit.metadata.reason).toBe(OPERATOR_REASON);
    expect(mergeAudit.metadata.riskSummary).toContain(
      "將把 L-2029 標記為 L-2025 的重複",
    );
    expect(mergeAudit.metadata.riskAcknowledged).toBe(true);
    expect(mergeAudit.correlationId).toBeTruthy();
    expect(source.mergeReason).toBe(OPERATOR_REASON);
    await api.dispose();
  });

  test("merge writes nothing when cancelled, unacknowledged, or missing a reason", async ({
    page,
  }) => {
    await openRadarAsExpansionManager(page);

    // 1. Cancel — the dialog closes and nothing is written.
    await page.getByTestId("merge-L-2029").click();
    await page.getByTestId("listing-merge-reason").fill(OPERATOR_REASON);
    await page.getByTestId("listing-merge-risk-ack").click();
    await page.getByTestId("listing-merge-cancel").click();
    await expect(page.getByTestId("listing-merge-dialog")).toBeHidden();
    await expect(page.getByTestId("listing-row-L-2029")).not.toContainText(
      "已併入",
    );

    // 2. Reason supplied but risk NOT acknowledged — submit is refused locally.
    await page.getByTestId("merge-L-2029").click();
    await page.getByTestId("listing-merge-reason").fill(OPERATOR_REASON);
    await page.getByTestId("listing-merge-submit").click();
    await expect(page.getByTestId("listing-merge-error")).toContainText(
      "請先勾選確認",
    );
    await expect(page.getByTestId("listing-merge-dialog")).toBeVisible();

    // 3. Acknowledged but no reason — still refused.
    await page.getByTestId("listing-merge-reason").fill("");
    await page.getByTestId("listing-merge-risk-ack").click();
    await page.getByTestId("listing-merge-submit").click();
    await expect(page.getByTestId("listing-merge-error")).toContainText(
      "標記重複原因必填",
    );
    await expect(page.getByTestId("listing-merge-dialog")).toBeVisible();

    await page.getByTestId("listing-merge-close").click();
    await expect(page.getByTestId("listing-merge-dialog")).toBeHidden();

    // The durable state never moved: no merge, no audit event, no reason.
    await expectNoMergeWritten();
  });

  test("a merged listing retires both merge entry points", async ({ page }) => {
    // A merged source keeps isDuplicate and status "duplicate", so nothing but
    // mergedIntoId distinguishes it from a merge-eligible row. Leaving either
    // entry point live lets a second click mint a new idempotency key, which
    // bypasses the replay cache — the server now refuses it, and the console
    // must not offer it in the first place.
    await openRadarAsExpansionManager(page);

    await page.getByTestId("merge-L-2029").click();
    await page.getByTestId("listing-merge-reason").fill(OPERATOR_REASON);
    await page.getByTestId("listing-merge-risk-ack").click();
    await page.getByTestId("listing-merge-submit").click();
    await expect(page.getByTestId("listing-merge-dialog")).toBeHidden();
    await expect(page.getByTestId("listing-row-L-2029")).toContainText(
      "已併入 L-2025",
    );

    // Entry point 1: the row action is gone.
    await expect(page.getByTestId("merge-L-2029")).toHaveCount(0);

    // Entry point 2: the detail primary reads as terminal, not as an offer.
    await page.getByTestId("listing-row-L-2029").click();
    const detailPrimary = page.getByTestId("listing-detail-primary");
    await expect(detailPrimary).toContainText("已標記重複至 L-2025");
    await expect(detailPrimary).not.toContainText("標記重複（保留目標物件）");
    await expect(detailPrimary).toBeDisabled();
    // Terminal is not a permission problem, so the denial note must not appear.
    await expect(page.getByTestId("listing-detail-merge-denied")).toHaveCount(
      0,
    );

    // Activating the disabled button still offers and writes nothing.
    await activateDisabledButton(detailPrimary);
    await expect(page.getByTestId("listing-merge-dialog")).toHaveCount(0);

    // Exactly one merge landed, and it kept the first reason.
    const { source, target, mergeEvents } = await readMergeState();
    expect(mergeEvents).toHaveLength(1);
    expect(mergeEvents[0].metadata.reason).toBe(OPERATOR_REASON);
    expect(source.mergedIntoId).toBe("L-2025");
    expect(source.mergeReason).toBe(OPERATOR_REASON);
    expect(target.sourceEvidence).toContain("EV-L-2029-RAW-591");
  });

  test("a role without listing:UPDATE is offered no merge entry point at all", async ({
    page,
  }) => {
    // The R7 audit persona can enter Network and holds listing:VIEW while
    // lacking listing:UPDATE. Both merge entry points must stay unavailable.
    const mergePosts: string[] = [];
    page.on("request", (request) => {
      if (
        request.method() === "POST" &&
        /\/network-listings\/listings\/[^/]+\/merge$/.test(new URL(request.url()).pathname)
      ) {
        mergePosts.push(request.url());
      }
    });
    await page.setExtraHTTPHeaders({ "x-subject-id": "operator-pm-audit", "x-roles": "auditor", "x-operator-role": "pm-audit", "x-tenant-id": "tenant-a" });
    await page.addInitScript(() => {
      window.sessionStorage.setItem("oday.operator.role", "pm-audit");
    });
    await page.goto("/operator?ws=network");
    await page.getByTestId("network-tab-1").click();
    await expect(
      page.getByTestId("network-listing-table").locator('[data-listing-id="L-2024"]'),
    ).toBeVisible({
      timeout: 15_000,
    });
    await page.getByTestId("listing-filter-all").click();
    await expect(page.getByTestId("listing-row-L-2029")).toBeVisible();

    // Entry point 1: the row action.
    await expect(page.getByTestId("merge-L-2029")).toHaveCount(0);

    // Entry point 2: the detail pane's primary action.
    await page.getByTestId("listing-row-L-2029").click();
    const detailPrimary = page.getByTestId("listing-detail-primary");
    await expect(detailPrimary).not.toContainText("標記重複（保留目標物件）");
    await expect(detailPrimary).toBeDisabled();
    // The denial note renders only for a selected, still-mergeable duplicate, so
    // it also proves the detail pane is showing L-2029.
    const mergeDenied = page.getByTestId("listing-detail-merge-denied");
    await expect(mergeDenied).toBeVisible();
    await expect(mergeDenied).toContainText("你的角色不可標記重複");

    // And activating it offers nothing and writes nothing.
    await expectNoMergeWritten();
    await activateDisabledButton(detailPrimary);
    await expect(page.getByTestId("listing-merge-dialog")).toHaveCount(0);
    await expectNoMergeWritten();
    expect(mergePosts).toEqual([]);
  });

  test("the merge dialog is keyboard operable and restores focus", async ({
    page,
  }) => {
    await openRadarAsExpansionManager(page);

    await page.getByTestId("merge-L-2029").click();
    await expect(page.getByTestId("listing-merge-dialog")).toBeVisible();

    // Initial focus lands on the declared entry control, not the close button.
    await expect(page.getByTestId("listing-merge-reason")).toBeFocused();

    // Focus is trapped inside the dialog.
    for (let i = 0; i < 12; i += 1) {
      await page.keyboard.press("Tab");
      await expect(
        page.locator('[data-testid="listing-merge-dialog"] :focus'),
      ).toHaveCount(1);
    }

    // Escape closes it and focus returns to the invoking control.
    await page.keyboard.press("Escape");
    await expect(page.getByTestId("listing-merge-dialog")).toBeHidden();
    await expect(page.getByTestId("merge-L-2029")).toBeFocused();
  });

  test("an in-flight merge cannot be dismissed and retries reuse one idempotency key", async ({
    page,
  }) => {
    // Both attempts revalidate the actor and current records before dispatch.
    test.setTimeout(60_000);
    await openRadarAsExpansionManager(page);

    // Hold the merge response open so the in-flight state is observable, and
    // record what each attempt actually sent.
    const sentKeys: string[] = [];
    let release: (() => void) | undefined;
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    let failFirst = true;
    await page.route(
      "**/network-listings/listings/L-2029/merge",
      async (route) => {
        sentKeys.push(route.request().headers()["idempotency-key"] ?? "<none>");
        if (failFirst) {
          failFirst = false;
          await held;
          // Simulate a lost response: the operator retries the SAME merge.
          await route.fulfill({
            status: 503,
            contentType: "application/json",
            body: "{}",
          });
          return;
        }
        await route.continue();
      },
    );

    await page.getByTestId("merge-L-2029").click();
    await page.getByTestId("listing-merge-reason").fill(OPERATOR_REASON);
    await page.getByTestId("listing-merge-risk-ack").click();
    await page.getByTestId("listing-merge-submit").click();

    // Busy starts before the actor/current-state checks finish. Wait for the
    // actual held POST before asserting behavior while its response is pending.
    await expect.poll(() => sentKeys.length, { timeout: 15_000 }).toBe(1);

    // In flight: the write cannot be dismissed by button, Escape, or backdrop.
    await expect(page.getByTestId("listing-merge-submit")).toBeDisabled();
    await expect(page.getByTestId("listing-merge-cancel")).toBeDisabled();
    await expect(page.getByTestId("listing-merge-close")).toBeDisabled();
    await page.keyboard.press("Escape");
    await expect(page.getByTestId("listing-merge-dialog")).toBeVisible();

    // Click the backdrop overlay at a coordinate outside the dialog panel to test it cannot be dismissed by backdrop click
    await page
      .getByTestId("listing-merge-dialog")
      .click({ position: { x: 10, y: 10 } });
    await expect(page.getByTestId("listing-merge-dialog")).toBeVisible();

    // Verify no optimistic UI updates occurred and only the single in-flight request was sent
    await expect(page.getByTestId("listing-row-L-2029")).not.toContainText(
      "已併入",
    );
    expect(sentKeys).toHaveLength(1);

    release?.();
    await expect(page.getByTestId("listing-merge-error")).toBeVisible({
      timeout: 15_000,
    });
    // The dialog stayed open and kept the operator's reason.
    await expect(page.getByTestId("listing-merge-reason")).toHaveValue(
      OPERATOR_REASON,
    );

    // Retry the same logical merge; it must carry the SAME idempotency key.
    await page.getByTestId("listing-merge-submit").click();
    await expect(page.getByTestId("listing-merge-dialog")).toBeHidden({
      timeout: 15_000,
    });
    await expect(page.getByTestId("listing-row-L-2029")).toContainText(
      "已併入 L-2025",
      { timeout: 15_000 },
    );

    expect(sentKeys).toHaveLength(2);
    expect(sentKeys[0]).toBe(sentKeys[1]);
    expect(sentKeys[0]).toContain("merge-L-2029-L-2025");
  });

  test("real HeatZone map stays nonblank and synchronized to selected zone and lens", async ({
    page,
  }) => {
    // The map boots again for the marker click, then two full page loads follow.
    test.setTimeout(180_000);
    test.info().annotations.push({
      type: "scope",
      description: "MapLibre rendering of the explicit HZ-01 operator fixture; synthetic scoring rows belong to a separate dataset.",
    });
    // The gate also seeds a different synthetic H3 scoring dataset. Mark that
    // API response truthfully so it cannot replace this test's operator fixture.
    await page.route("**/api/v1/heatzones**", async (route) => {
      const response = await route.fetch();
      if (response.ok()) {
        await route.fulfill({ response, json: { ...await response.json(), source: "fixture" } });
      } else {
        await route.fulfill({ response });
      }
    });
    const workerResponses: { url: string; status: number }[] = [];
    const pageErrors: string[] = [];

    page.on("response", (res) => {
      if (res.url().includes("maplibre-gl-worker") || res.url().includes("maplibre-gl-shared")) {
        workerResponses.push({ url: res.url(), status: res.status() });
      }
    });
    page.on("pageerror", (err) => pageErrors.push(err.message));

    await page.goto("/operator?ws=network");
    await expect(page.getByTestId("network-panel-find-areas")).toBeVisible();
    await expect(page.getByTestId("heat-zone-map")).toHaveAttribute(
      "data-selected-zone",
      "HZ-01",
      { timeout: 15_000 },
    );
    // MapLibre boots on software WebGL in CI and behind a cold dev-server
    // compile; give the canvas the same order of patience as the other
    // first-paint waits instead of expect.poll's 5s default.
    await expect
      .poll(async () => page.locator(".maplibregl-canvas").count(), {
        timeout: 30_000,
      })
      .toBeGreaterThan(0);
    await expect
      .poll(async () => canvasHasVisiblePixels(page, ".maplibregl-canvas"), {
        timeout: 30_000,
      })
      .toBe(true);

    // Verify MapLibre v6 worker script delivery and GeoJSON source/layer processing
    await expect
      .poll(
        async () => {
          return page.evaluate(() => {
            const map = window.__odpMaplibreMap;
            if (!map) return null;
            const sourceLoaded = map.isSourceLoaded("odp-local-heatzones");
            const sourceFeatures = map.querySourceFeatures("odp-local-heatzones");
            const renderedFeatures = map.queryRenderedFeatures(undefined, {
              layers: ["odp-local-heatzone-fill"],
            });
            return {
              isStyleLoaded: map.isStyleLoaded(),
              sourceLoaded,
              sourceFeaturesCount: sourceFeatures.length,
              sourceFeatureIds: sourceFeatures.map((f: any) => f.properties?.id).filter(Boolean),
              renderedFeaturesCount: renderedFeatures.length,
            };
          });
        },
        { timeout: 30_000 },
      )
      .toMatchObject({
        isStyleLoaded: true,
        sourceLoaded: true,
        sourceFeatureIds: expect.arrayContaining(["HZ-01"]),
      });

    const finalMapState = await page.evaluate(() => {
      const map = window.__odpMaplibreMap;
      if (!map) return null;
      const features = map.querySourceFeatures("odp-local-heatzones");
      return {
        featuresCount: features.length,
        featureIds: Array.from(new Set(features.map((f: any) => f.properties?.id))),
      };
    });

    expect(finalMapState?.featuresCount).toBeGreaterThan(0);
    expect(finalMapState?.featureIds).toContain("HZ-01");
    expect(pageErrors.filter((msg) => msg.includes("Worker") || msg.includes("maplibre"))).toEqual([]);

    await page.getByRole("button", { name: "Oday G2 適配" }).click();
    await page.locator('[data-testid="find-areas-tray"] [data-zone-id="HZ-02"]').click();
    await expect(page.getByTestId("heat-zone-map")).toHaveAttribute(
      "data-selected-zone",
      "HZ-02",
    );
    await page.getByTestId("network-tab-1").click();
    await expect(page.getByTestId("listing-zone-filter-chip")).toContainText(
      "HZ-02",
    );

    // The original fixture candidate has no recorded point, so the served map
    // draws no marker for it and nothing may present one as recorded. The
    // marker click below therefore uses a separately declared synthetic
    // browser point; this check fails once a recorded point exists so the
    // journey can use that point instead.
    test.info().annotations.push({
      type: "unverified",
      description: "Candidate marker from a recorded (native/geocoded) point: fixture CS-1001 has no recorded coordinates; the browser marker click uses an explicit synthetic point.",
    });
    const fixtureApi = await apiContext();
    const converted = await fixtureApi.post(
      "/api/v1/operator/network-listings/listings/L-2024/convert",
      {
        headers: {
          "X-Correlation-Id": randomUUID(),
          "Idempotency-Key": `fixture-map-marker-${randomUUID()}`,
        },
        data: {
          actorRoleId: "expansion-manager",
          reason: "Prepare the local synthetic Candidate map marker fixture.",
          riskAcknowledged: true,
          riskSummary: "Explicit local fixture setup for map marker read navigation.",
        },
      },
    );
    expect(converted.status(), await converted.text()).toBe(200);
    const snapshot = await fixtureApi.get("/api/v1/operator/network-listings");
    expect(snapshot.status()).toBe(200);
    const markerCandidates = (await snapshot.json()).candidates.filter(
      (candidate: { id: string }) => candidate.id === "CS-1001",
    );
    await fixtureApi.dispose();
    expect(markerCandidates).toHaveLength(1);
    // Absent and null both mean no recorded point; the map adapter draws none.
    expect(
      [markerCandidates[0].latitude ?? null, markerCandidates[0].longitude ?? null],
      "CS-1001 now has a recorded point: extend this case through its map marker click and reload.",
    ).toEqual([null, null]);

    // Synthetic browser point: marker click -> native Candidates tab -> reload.
    test.info().annotations.push({
      type: "scope",
      description: "Explicit synthetic browser point added to fixture CS-1001 for the marker click, carrying its parent listing L-2024's recorded geocode confidence; not a persisted, geocoded or approved Geo location. Native PostgreSQL candidate identity is evidenced separately.",
    });
    // Only a successful scoped read is changed, and only by adding the declared
    // point to the candidate that read returned without one, with the geocode
    // confidence its parent listing records in that same read. Failed reads,
    // other candidates, score, review and authorization fields pass through.
    const servedMarkerRecords: Record<string, unknown>[] = [];
    const servedParentListings: Record<string, unknown>[] = [];
    await page.route(
      (url) => url.pathname === "/api/v1/operator/network-listings",
      async (route) => {
        const response = await route.fetch();
        if (!response.ok()) {
          await route.fulfill({ response });
          return;
        }
        const body = await response.json();
        const candidates: Record<string, unknown>[] = Array.isArray(body.candidates) ? body.candidates : [];
        const target = candidates.find((candidate) => candidate.id === SYNTHETIC_MARKER.candidateId);
        const listings: Record<string, unknown>[] = Array.isArray(body.listings) ? body.listings : [];
        const parent = target && listings.find((listing) => listing.id === target.listingId);
        if (target) servedMarkerRecords.push({ ...target });
        if (parent) servedParentListings.push({ ...parent });
        const parentConfidence = parent?.geocodeConfidence;
        if (
          !target || (target.latitude ?? null) !== null || (target.longitude ?? null) !== null
          || typeof parentConfidence !== "number" || !(parentConfidence > 0)
        ) {
          await route.fulfill({ response });
          return;
        }
        await route.fulfill({
          response,
          json: {
            ...body,
            candidates: candidates.map((candidate) => candidate === target
              ? {
                ...candidate,
                latitude: SYNTHETIC_MARKER.latitude,
                longitude: SYNTHETIC_MARKER.longitude,
                geocodeConfidence: candidate.geocodeConfidence ?? parentConfidence,
              }
              : candidate),
          },
        });
      },
    );
    const conversionPosts: string[] = [];
    page.on("request", (request) => {
      if (
        request.method() === "POST" &&
        /\/network-listings\/listings\/[^/]+\/convert$/.test(new URL(request.url()).pathname)
      ) {
        conversionPosts.push(request.url());
      }
    });
    await page.goto("/operator?ws=network");
    await expect(page.getByTestId("heat-zone-map")).toHaveAttribute(
      "data-selected-zone",
      "HZ-01",
      { timeout: 15_000 },
    );
    await expect(page.getByTestId("network-workflow-context-notice")).toHaveCount(
      0, { timeout: 15_000 },
    );
    await expect.poll(() => servedMarkerRecords.length, { timeout: 15_000 }).toBeGreaterThan(0);
    // The served record has no point of its own; its identity and parent
    // listing pass through, and the parent's recorded confidence is reused.
    expect(servedMarkerRecords[0]).toMatchObject({ id: "CS-1001", listingId: "L-2024" });
    expect(
      [servedMarkerRecords[0].latitude ?? null, servedMarkerRecords[0].longitude ?? null],
    ).toEqual([null, null]);
    expect(servedParentListings[0]).toMatchObject({ id: "L-2024", candidateId: "CS-1001" });
    expect(servedParentListings[0].geocodeConfidence).toEqual(expect.any(Number));
    expect(servedParentListings[0].geocodeConfidence as number).toBeGreaterThan(0);
    await expect(page.getByTestId("map-unlocated-candidates")).toHaveCount(0);
    await expect
      .poll(() => page.evaluate(() => typeof window.__odpHeatZoneMapProject === "function"), {
        timeout: 30_000,
      })
      .toBe(true);
    await expect
      .poll(async () => canvasHasVisiblePixels(page, ".maplibregl-canvas"), {
        timeout: 30_000,
      })
      .toBe(true);

    const mapCanvas = page.getByTestId("heat-zone-map-canvas");
    const box = await mapCanvas.boundingBox();
    const markerPoint = await page.evaluate(
      (coordinates) => window.__odpHeatZoneMapProject!(coordinates),
      [SYNTHETIC_MARKER.longitude, SYNTHETIC_MARKER.latitude] as [number, number],
    );
    expect(box).not.toBeNull();
    expect(markerPoint.x).toBeGreaterThan(0);
    expect(markerPoint.y).toBeGreaterThan(0);
    expect(markerPoint.x).toBeLessThan(box!.width);
    expect(markerPoint.y).toBeLessThan(box!.height);

    await mapCanvas.click({ position: markerPoint });
    await expect(page).toHaveURL(
      (url) => url.searchParams.get("tab") === "candidates",
      { timeout: 15_000 },
    );
    const expectNativeCandidateUrl = (href: string) => {
      const url = new URL(href);
      expect(url.pathname).toBe("/operator");
      expect(url.searchParams.get("ws")).toBe("network");
      expect(url.searchParams.get("tab")).toBe("candidates");
      expect(url.searchParams.getAll("candidate")).toEqual(["CS-1001"]);
      for (const stale of ["selected", "drawer", "dialog", "intakeKind", "section", "review"]) {
        expect(url.searchParams.has(stale), stale).toBe(false);
      }
    };
    expectNativeCandidateUrl(page.url());
    await expect(page.getByTestId("network-panel-candidates")).toBeVisible({
      timeout: 15_000,
    });
    await expect(page.getByTestId("candidate-row-CS-1001")).toHaveAttribute(
      "data-active", "true", { timeout: 15_000 },
    );
    await page.reload();
    expectNativeCandidateUrl(page.url());
    await expect(page.getByTestId("candidate-row-CS-1001")).toHaveAttribute(
      "data-active", "true", { timeout: 15_000 },
    );
    await expect(
      page.getByTestId("network-candidate-table").locator('[data-candidate-id="CS-1001"]'),
    ).toBeVisible();
    // Selection is read-only: the click and reload never convert again.
    expect(conversionPosts).toEqual([]);
  });
});

/**
 * Declared synthetic browser point for the fixture marker click. It is set
 * here, not derived from any HeatZone, and is never persisted or approved.
 */
const SYNTHETIC_MARKER = {
  candidateId: "CS-1001",
  longitude: 121.5652,
  latitude: 25.0341,
} as const;

/** The operator's own words — never a UI default. Asserted verbatim in audit. */
const OPERATOR_REASON =
  "同地址同租金，現場確認 L-2029 與 L-2025 為同一物件的重複刊登。";

/**
 * Open Listing Radar as 展店經理 — the only console role mapping to an API role
 * (expansion_user) that holds listing:UPDATE, which merge requires.
 */
async function openRadarAsExpansionManager(
  page: import("@playwright/test").Page,
) {
  await page.addInitScript(() => {
    window.sessionStorage.setItem("oday.operator.role", "expansion-manager");
  });
  await page.goto("/operator?ws=network");
  await page.getByTestId("network-tab-1").click();
  await expect(
    page.getByTestId("network-listing-table").locator('[data-listing-id="L-2024"]'),
  ).toBeVisible({
    timeout: 15_000,
  });
  await page.getByTestId("listing-filter-all").click();
}

async function apiContext() {
  return playwrightRequest.newContext({
    baseURL: API_BASE_URL,
    extraHTTPHeaders: NETWORK_HEADERS,
  });
}

/**
 * Attempt to activate a natively disabled button through its own click().
 *
 * A forced pointer click still needs an in-viewport coordinate. The detail pane
 * resizes when the listing history finishes loading, which can move the button
 * after the scroll and fail the click before anything was attempted. This keeps
 * the attempt without depending on layout. The disabled state is read in the
 * same turn as the click and is never altered.
 */
async function activateDisabledButton(button: import("@playwright/test").Locator) {
  await expect(button).toBeVisible();
  const attempt = await button.evaluate(async (element) => {
    const native = element instanceof HTMLButtonElement;
    const disabled = native && element.disabled;
    if (disabled) element.click();
    // Let any state change caused by the attempt render before callers assert.
    await new Promise<void>((resolve) =>
      requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
    );
    return { native, disabled };
  });
  expect(attempt).toEqual({ native: true, disabled: true });
  await expect(button).toBeDisabled();
}

/** Durable L-2029 → L-2025 merge state, read back as the manager identity. */
async function readMergeState() {
  const api = await apiContext();
  try {
    const snapshot = await api.get("/api/v1/operator/network-listings");
    expect(snapshot.status()).toBe(200);
    const body = await snapshot.json();
    const source = body.listings.find(
      (item: { id: string }) => item.id === "L-2029",
    );
    const target = body.listings.find(
      (item: { id: string }) => item.id === "L-2025",
    );
    expect(source, "source listing L-2029").toBeTruthy();
    expect(target, "target listing L-2025").toBeTruthy();
    const mergeEvents = body.auditEvents.filter(
      (event: { action: string }) => event.action === "listing.merge",
    );
    return { source, target, mergeEvents };
  } finally {
    await api.dispose();
  }
}

async function expectNoMergeWritten() {
  const { source, target, mergeEvents } = await readMergeState();
  expect(source.mergedIntoId).toBeFalsy();
  expect(source.mergeReason).toBeFalsy();
  // L-2029 is SEEDED as a duplicate candidate, so its status proves nothing.
  // The merge's actual effect is moving source evidence onto the target and
  // writing an audit event — neither may have happened.
  expect(target.sourceEvidence).not.toContain("EV-L-2029-RAW-591");
  expect(mergeEvents).toHaveLength(0);
}

async function canvasHasVisiblePixels(
  page: import("@playwright/test").Page,
  selector: string,
) {
  return page
    .locator(selector)
    .first()
    .evaluate((canvas) => {
      const source = canvas as HTMLCanvasElement;
      const context = source.getContext("webgl2") ?? source.getContext("webgl");
      if (!context || source.width === 0 || source.height === 0) return false;

      const width = Math.min(source.width, 120);
      const height = Math.min(source.height, 80);
      const image = new Uint8Array(width * height * 4);
      context.readPixels(
        0,
        0,
        width,
        height,
        context.RGBA,
        context.UNSIGNED_BYTE,
        image,
      );
      for (let index = 0; index < image.length; index += 4) {
        const alpha = image[index + 3];
        const red = image[index];
        const green = image[index + 1];
        const blue = image[index + 2];
        if (alpha > 0 && (red !== 255 || green !== 255 || blue !== 255)) {
          return true;
        }
      }
      return false;
    });
}
