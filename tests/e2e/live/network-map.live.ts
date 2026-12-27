import { expect, test } from "@playwright/test";

const GEOCODE_SEARCH_PATH = "/api/v1/operator/network-listings/geocode/search";
const MUTATING_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);
const UNAVAILABLE_GEOCODER_CODE_RE =
  /ODP-GEOCODER-(?:UNAVAILABLE|UNCONFIGURED|UPSTREAM|UPSTREAM-TIMEOUT|NETWORK|TIMEOUT)/;
const COORDS_RE = /^-?\d+\.\d{6},\s*-?\d+\.\d{6}$/;

function sanitizeUrlForError(rawUrl: string): string {
  try {
    const parsed = new URL(rawUrl);
    return `${parsed.origin}${parsed.pathname}`;
  } catch {
    return "<unparseable-url>";
  }
}

test("explicit read-only Find Areas map and address search smoke", async ({ page }) => {
  const suite = (process.env.ODP_LIVE_UI_SUITE ?? "").trim();
  if (suite !== "network-map") {
    throw new Error('Explicit selection required: set ODP_LIVE_UI_SUITE="network-map".');
  }

  const origin = (process.env.ODP_LIVE_UI_BASE_URL ?? "").trim();
  const path = (process.env.ODP_LIVE_UI_PATH ?? "/operator?ws=network").trim();
  const username = process.env.ODP_LIVE_UI_USERNAME ?? "";
  const password = process.env.ODP_LIVE_UI_PASSWORD ?? "";
  if (!origin || !username || !password) {
    throw new Error("Live map smoke admission missing");
  }

  const base = new URL(origin);
  const target = new URL(path, base);
  if (target.origin !== base.origin || !path.startsWith("/operator")) {
    throw new Error("Live map smoke target must be the admitted operator origin");
  }

  const expectState = (process.env.ODP_LIVE_MAP_EXPECT_STATE ?? "ready").trim();
  if (expectState !== "ready" && expectState !== "unavailable") {
    throw new Error(
      `Unsupported ODP_LIVE_MAP_EXPECT_STATE "${expectState}"; expected "ready" or "unavailable".`,
    );
  }

  const defaultGeocoderExpect = expectState === "ready" ? "results" : "unavailable";
  const geocoderExpect = (
    process.env.ODP_LIVE_MAP_GEOCODER_EXPECT ?? defaultGeocoderExpect
  ).trim();
  if (
    geocoderExpect !== "results" &&
    geocoderExpect !== "unavailable" &&
    geocoderExpect !== "skip"
  ) {
    throw new Error(
      `Unsupported ODP_LIVE_MAP_GEOCODER_EXPECT "${geocoderExpect}"; expected "results", "unavailable", or "skip".`,
    );
  }

  const expectedTileOrigin = (process.env.ODP_LIVE_MAP_EXPECTED_TILE_ORIGIN ?? "").trim();
  const expectedAttribution = (process.env.ODP_LIVE_MAP_EXPECTED_ATTRIBUTION ?? "").trim();
  const expectedTermsUrl = (process.env.ODP_LIVE_MAP_EXPECTED_TERMS_URL ?? "").trim();
  const unavailableSubstring = (process.env.ODP_LIVE_MAP_UNAVAILABLE_SUBSTRING ?? "").trim();
  const searchQuery = (process.env.ODP_LIVE_MAP_SEARCH_QUERY ?? "").trim();
  const expectedAddressSubstring = (
    process.env.ODP_LIVE_MAP_EXPECTED_ADDRESS_SUBSTRING ?? ""
  ).trim();

  if (expectState === "ready") {
    if (!expectedTileOrigin || !expectedAttribution || !expectedTermsUrl) {
      throw new Error(
        "Ready map smoke requires ODP_LIVE_MAP_EXPECTED_TILE_ORIGIN, ODP_LIVE_MAP_EXPECTED_ATTRIBUTION, and ODP_LIVE_MAP_EXPECTED_TERMS_URL.",
      );
    }
    // Validate URL syntax fail-closed without logging any query parameters.
    new URL(expectedTileOrigin);
    new URL(expectedTermsUrl);
  }
  if (geocoderExpect !== "skip" && !searchQuery) {
    throw new Error(
      "Geocoder smoke requires non-empty ODP_LIVE_MAP_SEARCH_QUERY when ODP_LIVE_MAP_GEOCODER_EXPECT is not 'skip'.",
    );
  }

  await page.goto(new URL("/login", base).href);
  await page.locator('input[name="username"]').fill(username);
  await page.locator('input[name="password"]').fill(password);
  await page.locator('button[type="submit"]').click();
  // Do not proceed on a refused/failed login. No role switch or admin fallback.
  await expect(page).not.toHaveURL(/\/login(?:\?|$)/);

  // Passive listeners only: never intercept, mock, abort, or modify traffic.
  const unexpectedMutations: string[] = [];
  const okTiles: string[] = [];
  const badTiles: string[] = [];

  page.on("request", (request) => {
    const method = request.method().toUpperCase();
    if (!MUTATING_METHODS.has(method)) return;
    let pathname = "";
    try {
      pathname = new URL(request.url()).pathname;
    } catch {
      unexpectedMutations.push(`${method} <unparseable-url>`);
      return;
    }
    if (pathname !== GEOCODE_SEARCH_PATH) {
      unexpectedMutations.push(`${method} ${sanitizeUrlForError(request.url())}`);
    }
  });

  page.on("response", (response) => {
    if (!expectedTileOrigin || !response.url().startsWith(expectedTileOrigin)) return;
    const status = response.status();
    const contentType = (response.headers()["content-type"] ?? "").toLowerCase();
    const safeUrl = sanitizeUrlForError(response.url());
    if (
      status === 200 &&
      (contentType.startsWith("image/") || contentType.startsWith("application/octet-stream"))
    ) {
      okTiles.push(safeUrl);
    } else {
      badTiles.push(`${status} ${contentType || "unknown"} ${safeUrl}`);
    }
  });

  page.on("requestfailed", (request) => {
    if (!expectedTileOrigin || !request.url().startsWith(expectedTileOrigin)) return;
    badTiles.push(`FAILED ${sanitizeUrlForError(request.url())}`);
  });

  await page.goto(target.href);

  const workspace = page.getByTestId("network-find-areas-workspace");
  const findAreasPanel = page.getByTestId("network-panel-find-areas");
  const tray = page.getByTestId("find-areas-tray");
  const detail = page.getByTestId("find-areas-zone-detail");

  await expect(workspace).toBeVisible({ timeout: 30_000 });
  await expect(findAreasPanel).toBeVisible({ timeout: 30_000 });
  await expect(tray).toBeVisible({ timeout: 30_000 });
  await expect(detail).toBeVisible({ timeout: 30_000 });
  await expect(workspace.getByText("示範資料", { exact: true })).toHaveCount(0);

  if (expectState === "ready") {
    const map = page.getByTestId("heat-zone-map");
    await expect(map).toBeVisible({ timeout: 45_000 });
    await expect(map).toHaveAttribute("data-map-ready", "true", { timeout: 45_000 });
    await expect(page.getByTestId("heat-zone-map-unavailable")).toHaveCount(0);

    const status = page.getByTestId("heat-zone-map-status");
    await expect(status).toBeVisible();
    await expect(status).toHaveAttribute("data-tile-source", "live");
    await expect(status).toContainText(expectedAttribution);

    const visibleTermsLink = page.getByTestId("heat-zone-map-terms-link");
    await expect(visibleTermsLink).toBeVisible();
    await expect(visibleTermsLink).toHaveAttribute("href", expectedTermsUrl);

    const boundaryBar = page.getByTestId("map-boundary-config");
    await expect(boundaryBar).toBeAttached();
    await expect(boundaryBar).toContainText("Tiles: configured");
    await expect(boundaryBar).toContainText("Geocoder: configured");
    await expect(boundaryBar).toContainText(`Attribution: ${expectedAttribution}`);
    await expect(boundaryBar).not.toContainText("local fallback");
    await expect(boundaryBar).not.toContainText("Terms: local fixture");

    const termsLink = boundaryBar.locator("a");
    await expect(termsLink).toBeAttached();
    await expect(termsLink).toHaveAttribute("href", expectedTermsUrl);

    await expect
      .poll(() => okTiles.length, { timeout: 20_000, message: "Expected >= 1 live tile HTTP 200" })
      .toBeGreaterThanOrEqual(1);
    expect(badTiles, `Unexpected tile errors: ${badTiles.join("; ")}`).toEqual([]);
  } else {
    const unavailable = page.getByTestId("heat-zone-map-unavailable");
    await expect(unavailable).toBeVisible({ timeout: 45_000 });
    await expect(unavailable).toContainText("地圖暫不可用");
    await expect(unavailable).toContainText(
      "Production 不會渲染 local map、mock layer 或 fixture 點位。",
    );
    if (unavailableSubstring) {
      await expect(unavailable).toContainText(unavailableSubstring);
    }
    await expect(page.getByTestId("heat-zone-map")).toHaveCount(0);
    await expect(page.getByTestId("heat-zone-map-canvas")).toHaveCount(0);
    await expect(tray).toBeVisible();
    await expect(detail).toBeVisible();
  }

  const geocoderPanel = page.getByTestId("geocoder-search-panel");
  await expect(geocoderPanel).toBeVisible();

  if (geocoderExpect !== "skip") {
    const input = page.getByTestId("geocoder-query-input");
    const searchButton = page.getByTestId("geocoder-search-button");
    await input.fill(searchQuery);

    const responsePromise = page.waitForResponse((response) => {
      if (response.request().method().toUpperCase() !== "POST") return false;
      try {
        return new URL(response.url()).pathname === GEOCODE_SEARCH_PATH;
      } catch {
        return false;
      }
    });
    await searchButton.click();
    const searchResponse = await responsePromise;

    if (geocoderExpect === "results") {
      expect(searchResponse.status()).toBe(200);
      await expect(page.getByTestId("geocoder-error")).toHaveCount(0);
      await expect(page.getByTestId("geocoder-result-meta")).toBeVisible();
      await expect(page.getByTestId("geocoder-result-meta")).toContainText("correlation_id ");
      const candidateList = page.getByTestId("geocoder-candidate-list");
      await expect(candidateList).toBeVisible();
      await expect(page.getByTestId("geocoder-candidate-0")).toBeVisible();
      await expect(page.getByTestId("geocoder-candidate-coords-0")).toHaveText(COORDS_RE);
      if (expectedAddressSubstring) {
        await expect(candidateList).toContainText(expectedAddressSubstring);
      }
    } else {
      expect([502, 503, 504]).toContain(searchResponse.status());
      const errorBanner = page.getByTestId("geocoder-error");
      await expect(errorBanner).toBeVisible();
      await expect(errorBanner).toHaveAttribute("role", "alert");
      await expect(errorBanner).toContainText(
        "本次搜尋沒有取得任何座標，畫面不會以推估位置代替。",
      );
      await expect(page.getByTestId("geocoder-error-meta")).toContainText(
        UNAVAILABLE_GEOCODER_CODE_RE,
      );
      await expect(page.getByTestId("geocoder-candidate-list")).toHaveCount(0);
    }
  }

  expect(
    unexpectedMutations,
    `Read-only smoke observed unexpected mutating requests: ${unexpectedMutations.join(", ")}`,
  ).toEqual([]);
});
