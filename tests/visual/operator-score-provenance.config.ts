import { defineConfig } from "@playwright/test";
import path from "node:path";
import root from "../../playwright.config";
import base, { compiledWeb } from "./operator-intake-url.config";

// The provenance case reads the product app as tenant-a, which the synthetic
// PostgreSQL source does not have, so it keeps the original API and web pair.
const cwd = path.resolve(__dirname, "../..");
const [api, web] = Array.isArray(root.webServer) ? root.webServer : [];
const e2e = { ODP_PRODUCT_MODE: "poc", ODP_DEPLOY_ENV: "e2e", ODP_E2E_MODE: "true" };

export default defineConfig({
  ...base,
  testMatch: /(operator-intake-url-parity|operator-score-provenance)\.spec\.ts/,
  webServer: [
    { ...api, cwd, reuseExistingServer: false, env: { ...api.env, ...e2e } },
    { ...web, command: compiledWeb(web.url!), cwd, reuseExistingServer: false, env: { ...web.env, ...e2e } },
    ...(Array.isArray(base.webServer) ? base.webServer : []),
  ],
});
