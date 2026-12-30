import { defineConfig } from "@playwright/test";

// Explicit live-only entry. No local webServer, seed, request interception,
// retries, tracing, screenshots or credential-bearing artifacts.
// Default suite remains strictly business-ui.live.ts so existing live business
// journey callers never discover or trigger map/geocoder checks automatically.
const requestedSuite = (process.env.ODP_LIVE_UI_SUITE ?? "").trim();

function resolveLiveTestMatch(suite: string): string {
  if (!suite || suite === "business-ui") return "business-ui.live.ts";
  if (suite === "network-map") return "network-map.live.ts";
  throw new Error(
    `Unsupported ODP_LIVE_UI_SUITE "${suite}"; expected "", "business-ui", or "network-map".`,
  );
}

export default defineConfig({
  testDir: ".",
  testMatch: resolveLiveTestMatch(requestedSuite),
  workers: 1,
  retries: 0,
  timeout: 120_000,
  use: {
    browserName: "chromium",
    headless: true,
    trace: "off",
    screenshot: "off",
    video: "off",
  },
});
