import { expect, request as playwrightRequest, test, type Page } from "@playwright/test";

import { primeOperatorPersona } from "./_operatorPersona";

// Seeded Network SiteScore candidates. CS-1004 is in the default compare set,
// so its absence proves Compare shows the Market selection, not the default.
const SELECTED_CANDIDATES = ["CS-1001", "CS-1002"];
const MARKET_INTELLIGENCE_DEEP_LINK =
  `/operator?ws=network&panel=market-intelligence&site_id=${SELECTED_CANDIDATES[0]}`
  + `&site_ids=${SELECTED_CANDIDATES.join(",")}`;

async function expectMarketIntelligenceInNetwork(page: Page) {
  // One panel only, mounted inside the Network workspace and nowhere else.
  // The workspace chunk loads lazily; a cold dev server compiles it first.
  await expect(page.getByTestId("market-intelligence-panel")).toHaveCount(1, { timeout: 15_000 });
  const panel = page
    .getByTestId("network-find-areas-workspace")
    .getByTestId("market-intelligence-panel");
  await expect(panel).toBeVisible();
  await expect(panel.getByRole("heading", { level: 2, name: "Market Intelligence", exact: true })).toBeVisible();

  // Explorer and dossier may be empty when the data platform has nothing
  // published; an error state is not accepted. The first read also waits for
  // a cold dev server to compile the API route.
  await expect(panel.getByTestId("market-explorer").or(panel.getByTestId("market-explorer-empty"))).toBeVisible({ timeout: 15_000 });
  await expect(panel.getByTestId("site-dossier").or(panel.getByTestId("site-dossier-empty"))).toBeVisible();
  // The candidate comparison is never empty: it names each selected candidate.
  const compare = panel.getByTestId("candidate-compare");
  await expect(compare).toBeVisible({ timeout: 15_000 });
  for (const id of SELECTED_CANDIDATES) {
    await expect(compare.getByTestId(`cand-${id}`)).toContainText(id);
  }
}

async function expectNetworkCompareOfSelection(page: Page) {
  await expect(page.getByTestId("network-panel-compare")).toBeVisible({ timeout: 15_000 });
  const table = page.getByTestId("network-compare-table");
  for (const id of SELECTED_CANDIDATES) {
    await expect(table).toContainText(id, { timeout: 15_000 });
  }
  await expect(table).not.toContainText("CS-1004");
  const params = new URL(page.url()).searchParams;
  expect(params.get("ws")).toBe("network");
  expect(params.get("site_ids")).toBe(SELECTED_CANDIDATES.join(","));
}

test.describe("Market Intelligence Features", () => {
  test.beforeEach(async () => {
    // Compare selection is shared Network scoring state; start from the seed.
    const api = await playwrightRequest.newContext({
      baseURL: process.env.ODP_API_BASE_URL ?? "http://127.0.0.1:8099",
      extraHTTPHeaders: {
        "x-subject-id": "operator-expansion-manager",
        "x-roles": "expansion_user",
        "x-operator-role": "expansion-staff",
        "x-tenant-id": "tenant-a",
      },
    });
    const reset = await api.post("/api/v1/operator/network-scoring/reset");
    expect(reset.status()).toBe(200);
    await api.dispose();
  });

  test("Market Explorer, Site Dossier, and Candidate Compare render only inside Network, open Compare, and survive a reload", async ({ page }) => {
    // Several full page loads, the first possibly against a cold dev server.
    test.slow();
    await primeOperatorPersona(page, "expansion-manager");
    await page.goto(MARKET_INTELLIGENCE_DEEP_LINK);
    await expectMarketIntelligenceInNetwork(page);

    await page.reload();
    await expectMarketIntelligenceInNetwork(page);
    const params = new URL(page.url()).searchParams;
    expect(params.get("ws")).toBe("network");
    expect(params.get("panel")).toBe("market-intelligence");
    expect(params.get("site_id")).toBe(SELECTED_CANDIDATES[0]);
    expect(params.get("site_ids")).toBe(SELECTED_CANDIDATES.join(","));

    // Market → Compare uses the Network compare selection: entry, refresh and
    // a cold deep link all show the selected candidates by ID.
    await page.getByTestId("mi-open-compare").click();
    await expectNetworkCompareOfSelection(page);
    await page.reload();
    await expectNetworkCompareOfSelection(page);
    const compareDeepLink = page.url();

    const deepLinked = await page.context().newPage();
    await primeOperatorPersona(deepLinked, "expansion-manager");
    await deepLinked.goto(compareDeepLink);
    await expectNetworkCompareOfSelection(deepLinked);
    await deepLinked.close();

    // The same deep link must not show the panel to a persona without the
    // Network workspace. A new tab has its own sessionStorage persona.
    const refused = await page.context().newPage();
    await primeOperatorPersona(refused, "ops-lead");
    await refused.goto(MARKET_INTELLIGENCE_DEEP_LINK);
    await expect(refused.getByRole("region", { name: "Today KPI cards" })).toBeVisible();
    await expect(refused.getByTestId("network-find-areas-workspace")).toHaveCount(0);
    await expect(refused.getByTestId("market-intelligence-panel")).toHaveCount(0);
  });
});
