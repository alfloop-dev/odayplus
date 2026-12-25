import { defineConfig } from "@playwright/test";
import path from "node:path";
import base from "../../playwright.config";

// Supplemental navigation proof on loopback synthetic data; does not replace
// the fixed acceptance inventory or authorize production persona journeys.
const root = path.resolve(__dirname, "../..");
const admin = process.env.ODP_INTAKE_URL_ADMIN_DATABASE_URL;
if (!admin) throw new Error("ODP_INTAKE_URL_ADMIN_DATABASE_URL must name a disposable loopback PostGIS server");
const adminUrl = new URL(admin);
if (!["postgres:", "postgresql:"].includes(adminUrl.protocol)
    || !["127.0.0.1", "localhost"].includes(adminUrl.hostname) || adminUrl.search || adminUrl.hash) {
  throw new Error("Dedicated loopback synthetic PostgreSQL server required");
}
const control = process.env.ODP_SCORE_BROWSER_CONTROL_KEY ??= "synthetic-browser-control-20261013-local-only";

// The synthetic case source has one fixed tenant and no reset, so each width
// owns a database, API and web origin. Every start rebuilds one migrated
// template and copies it per width; a database still in use fails the drop
// instead of being forced.
const apiPort = Number(process.env.ODP_API_PORT ?? 8099);
const webPort = Number(process.env.OPSBOARD_PORT ?? 3100);
const databaseUrl = (name: string) => {
  const url = new URL(adminUrl);
  url.pathname = `/odp_score_browser_intake_url_${apiPort}_${name}`;
  return url.href;
};
const targets = [1440, 1024, 390].map((width, index) => {
  const offset = index + 1;
  return { width, api: `http://127.0.0.1:${apiPort + offset}`, web: `http://127.0.0.1:${webPort + offset}`,
    database: databaseUrl(String(width)), buildTemplate: index === 0 ? "1" : "" };
});
process.env.ODP_INTAKE_URL_TARGETS = JSON.stringify(
  Object.fromEntries(targets.map(({ width, api, web }) => [width, { api, web }])),
);
// Runs inside single shell quotes: use double quotes only.
const recreateDatabase = `
import os, psycopg
from psycopg import sql
template, target = os.environ["ODP_INTAKE_URL_TEMPLATE_DATABASE_URL"], os.environ["ODP_SCORE_BROWSER_DATABASE_URL"]
name = lambda url: sql.Identifier(psycopg.conninfo.conninfo_to_dict(url)["dbname"])
with psycopg.connect(os.environ["ODP_INTAKE_URL_ADMIN_DATABASE_URL"], autocommit=True) as conn:
    if os.environ["ODP_INTAKE_URL_BUILD_TEMPLATE"]:
        from tests.support.intake_score_synthetic import prepare_database
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(name(template)))
        conn.execute(sql.SQL("CREATE DATABASE {}").format(name(template)))
        prepare_database(template)
    conn.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(name(target)))
    conn.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(name(target), name(template)))
`;

/** Several `next dev` processes would share one .next, so serve the build. */
export const compiledWeb = (origin: string) =>
  `npm run start --workspace=@oday-plus/web -- -p ${new URL(origin).port}`;
const [, baseWeb] = Array.isArray(base.webServer) ? base.webServer : [];

export default defineConfig({
  ...base,
  testDir: "..",
  testMatch: /operator-intake-url-parity\.spec\.ts/,
  workers: 1,
  retries: 0,
  fullyParallel: false,
  webServer: targets.flatMap(({ api, web, database, buildTemplate }) => [
    {
      command: `.venv/bin/python -c '${recreateDatabase}' && exec .venv/bin/python -m uvicorn tests.support.intake_score_browser_server:app --host 127.0.0.1 --port ${new URL(api).port}`,
      url: `${api}/_synthetic/health`, cwd: root, reuseExistingServer: false, timeout: 240_000,
      env: {
        ODP_INTAKE_URL_ADMIN_DATABASE_URL: admin,
        ODP_INTAKE_URL_TEMPLATE_DATABASE_URL: databaseUrl("template"),
        ODP_INTAKE_URL_BUILD_TEMPLATE: buildTemplate,
        ODP_SCORE_BROWSER_MODE: "isolated-synthetic",
        ODP_SCORE_BROWSER_DATABASE_URL: database,
        ODP_SCORE_BROWSER_CONTROL_KEY: control,
        ODP_INTAKE_SCORE_ATTEMPT_SIGNING_KEY: "synthetic-browser-attempt-key-20261013-local-only",
        ODP_INTAKE_SCORE_RETRY_POLICY_JSON: JSON.stringify({ policy_id: "synthetic-local-score-retry-v1", version: 1, max_attempts: 5, backoff_seconds: [10, 30, 120, 600] }),
        ODP_PRODUCT_MODE: "poc", ODP_DEPLOY_ENV: "e2e",
        ODP_AUDIT_WORM_SINK_URI: `file:///tmp/odayplus-intake-url-audit-${new URL(api).port}-${process.pid}`,
      } as Record<string, string>,
    },
    {
      ...baseWeb,
      command: compiledWeb(web),
      url: web, cwd: root, reuseExistingServer: false,
      env: { ...baseWeb?.env, ODP_API_BASE_URL: api, NEXT_PUBLIC_API_URL: api },
    },
  ]),
});
