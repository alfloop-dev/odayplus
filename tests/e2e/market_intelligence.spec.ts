import { expect, test, type Page } from "@playwright/test";

import { primeOperatorPersona } from "./_operatorPersona";

const MARKET_INTELLIGENCE_DEEP_LINK =
  "/operator?ws=network&panel=market-intelligence&site_id=site-1&site_ids=site-1,site-2";

async function expectMarketIntelligenceInNetwork(page: Page) {
  // One panel only, mounted inside the Network workspace and nowhere else.
  // The workspace chunk loads lazily; a cold dev server compiles it first.
  await expect(page.getByTestId("market-intelligence-panel")).toHaveCount(1, { timeout: 15_000 });
  const panel = page
    .getByTestId("network-find-areas-workspace")
    .getByTestId("market-intelligence-panel");
  await expect(panel).toBeVisible();
  await expect(panel.getByRole("heading", { level: 2, name: "Market Intelligence", exact: true })).toBeVisible();

  // Since the backend might not have mocked data for these endpoints, the
  // sections may be empty. An error state is not accepted here. The first read
  // also waits for a cold dev server to compile the API route.
  await expect(panel.getByTestId("market-explorer").or(panel.getByTestId("market-explorer-empty"))).toBeVisible({ timeout: 15_000 });
  await expect(panel.getByTestId("site-dossier").or(panel.getByTestId("site-dossier-empty"))).toBeVisible();
  await expect(panel.getByTestId("candidate-compare").or(panel.getByTestId("candidate-compare-empty"))).toBeVisible();
}

test.describe("Market Intelligence Features", () => {
  test("Market Explorer, Site Dossier, and Candidate Compare render only inside Network and survive a reload", async ({ page }) => {
    // Three full page loads, the first possibly against a cold dev server.
    test.slow();
    await primeOperatorPersona(page, "expansion-manager");
    await page.goto(MARKET_INTELLIGENCE_DEEP_LINK);
    await expectMarketIntelligenceInNetwork(page);

    await page.reload();
    await expectMarketIntelligenceInNetwork(page);
    const params = new URL(page.url()).searchParams;
    expect(params.get("ws")).toBe("network");
    expect(params.get("panel")).toBe("market-intelligence");
    expect(params.get("site_id")).toBe("site-1");
    expect(params.get("site_ids")).toBe("site-1,site-2");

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
