#!/usr/bin/env node
/**
 * Capture authenticated remote visual audit screenshots and raw audit JSON.
 *
 * Output is designed to feed `delivery_toolchain/e2e/build_visual_approval_receipt.py`
 * directly without manual editing. Routes, viewports, and data-dependent routes
 * are loaded from `delivery_toolchain/e2e/check_product_grade_ci_gates.py` so no
 * second copy of the contract exists.
 *
 * Credentials are read strictly from environment variables:
 *   ODP_VISUAL_AUDIT_USERNAME
 *   ODP_VISUAL_AUDIT_PASSWORD
 *
 * Exit codes:
 *   0  Raw audit JSON and screenshots written successfully
 *   2  Usage / CLI / environment / contract load error (nothing written)
 *   3  Authentication, principal verification, or runtime capture failure (nothing written)
 *   4  Refused: authenticated account holds platform_admin role (nothing written)
 */

import { execFileSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { performance } from "node:perf_hooks";
import { fileURLToPath, pathToFileURL } from "node:url";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
const GATE_SCRIPT_PATH = path.resolve(SCRIPT_DIR, "check_product_grade_ci_gates.py");

export const EXIT_OK = 0;
export const EXIT_USAGE_ERROR = 2;
export const EXIT_CAPTURE_ERROR = 3;
export const EXIT_ADMIN_REFUSED = 4;

const DEFAULT_AUDIT_FILE = "staging-business-visual-audit.json";
const DEFAULT_ENVIRONMENT = "unspecified";
const DEFAULT_TIMEOUT_MS = 30_000;
const DEFAULT_SETTLE_MS = 300;
const MAX_TEXT_BODY_CHARS = 2_000;
const RESPONSE_BODY_TIMEOUT_MS = 2_000;
const SHA40_RE = /^[0-9a-f]{40}$/;
const PNG_SIGNATURE = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
const READ_ONLY_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);
const FORBIDDEN_ROLE = "platform_admin";
const ENV_USERNAME = "ODP_VISUAL_AUDIT_USERNAME";
const ENV_PASSWORD = "ODP_VISUAL_AUDIT_PASSWORD";

// Aligned with delivery_toolchain/e2e/check_live_production_data.py
const SURROGATE_TOKEN_RE =
  /(?:^|[/_.:@-])(mock|fixture|synthetic|seed(?:ed)?|demo|sample|fake)(?:$|[/_.:@-])/i;
const SURROGATE_EXACT = new Set([
  "fixture",
  "mock",
  "synthetic",
  "seed",
  "seeded",
  "demo",
  "sample",
  "fake",
  "memory",
  "in-memory",
  "sqlite",
  "local-baseline-seed",
  "r4-seed",
]);
const FIXTURE_JSON_KEYS = new Set([
  "data_origin",
  "provider",
  "mode",
  "source",
  "data_mode",
  "binding_mode",
  "source_id",
  "dataset",
  "origin",
]);
const DOM_FIXTURE_TOKEN_RE =
  /(?:^|[\s/:._,@[\](){}"'=-])(local-baseline-seed|r4-seed|fixture|mock|synthetic|seeded|fake)(?:$|[\s/:._,@[\](){}"'=-])/i;

class AuditCaptureError extends Error {
  constructor(message, exitCode = EXIT_CAPTURE_ERROR) {
    super(message);
    this.name = "AuditCaptureError";
    this.exitCode = exitCode;
  }
}

export function scrubSecrets(input, secrets = []) {
  let text = String(input ?? "");
  const variants = new Set();
  for (const raw of secrets) {
    if (typeof raw !== "string" || !raw.length) continue;
    variants.add(raw);
    variants.add(encodeURIComponent(raw));
  }
  const ordered = [...variants].sort((a, b) => b.length - a.length);
  for (const needle of ordered) {
    if (!needle) continue;
    text = text.split(needle).join("[REDACTED]");
  }
  return text;
}

export function parseArgs(argv) {
  const opts = {
    baseUrl: null,
    expectedSha: null,
    outputDir: null,
    auditFile: DEFAULT_AUDIT_FILE,
    environment: DEFAULT_ENVIRONMENT,
    timeoutMs: DEFAULT_TIMEOUT_MS,
    settleMs: DEFAULT_SETTLE_MS,
    printContract: false,
  };

  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    const eqIdx = arg.indexOf("=");
    const flag = eqIdx >= 0 ? arg.slice(0, eqIdx) : arg;
    const inlineValue = eqIdx >= 0 ? arg.slice(eqIdx + 1) : undefined;

    if (
      flag === "--username" ||
      flag === "--password" ||
      flag === "--user" ||
      flag === "--pass" ||
      flag === "--roles" ||
      flag === "--role"
    ) {
      throw new AuditCaptureError(
        `Refused flag ${flag}: credentials must come strictly from ${ENV_USERNAME}/${ENV_PASSWORD}, and roles come strictly from the server.`,
        EXIT_USAGE_ERROR,
      );
    }

    if (flag === "--print-contract") {
      if (inlineValue !== undefined) {
        throw new AuditCaptureError("--print-contract does not accept a value", EXIT_USAGE_ERROR);
      }
      opts.printContract = true;
      continue;
    }

    const readValue = () => {
      if (inlineValue !== undefined) return inlineValue;
      if (i + 1 >= argv.length) {
        throw new AuditCaptureError(`Missing value for ${flag}`, EXIT_USAGE_ERROR);
      }
      i += 1;
      return argv[i];
    };

    switch (flag) {
      case "--base-url":
        opts.baseUrl = readValue();
        break;
      case "--expected-sha":
        opts.expectedSha = readValue();
        break;
      case "--output-dir":
        opts.outputDir = readValue();
        break;
      case "--audit-file":
        opts.auditFile = readValue();
        break;
      case "--environment":
        opts.environment = readValue();
        break;
      case "--timeout-ms": {
        const parsed = Number.parseInt(readValue(), 10);
        if (!Number.isFinite(parsed) || parsed <= 0) {
          throw new AuditCaptureError("--timeout-ms must be a positive integer", EXIT_USAGE_ERROR);
        }
        opts.timeoutMs = parsed;
        break;
      }
      case "--settle-ms": {
        const parsed = Number.parseInt(readValue(), 10);
        if (!Number.isFinite(parsed) || parsed < 0) {
          throw new AuditCaptureError("--settle-ms must be a non-negative integer", EXIT_USAGE_ERROR);
        }
        opts.settleMs = parsed;
        break;
      }
      default:
        throw new AuditCaptureError(`Unknown argument: ${flag}`, EXIT_USAGE_ERROR);
    }
  }

  if (opts.printContract) {
    return opts;
  }

  if (!opts.baseUrl || !opts.baseUrl.trim()) {
    throw new AuditCaptureError(
      "--base-url is required (no default remote URL is configured)",
      EXIT_USAGE_ERROR,
    );
  }
  let parsedUrl;
  try {
    parsedUrl = new URL(opts.baseUrl.trim());
  } catch {
    throw new AuditCaptureError("--base-url must be a valid http(s) URL", EXIT_USAGE_ERROR);
  }
  if (parsedUrl.protocol !== "http:" && parsedUrl.protocol !== "https:") {
    throw new AuditCaptureError("--base-url must use http:// or https://", EXIT_USAGE_ERROR);
  }
  if (parsedUrl.username || parsedUrl.password) {
    throw new AuditCaptureError(
      `--base-url must not contain embedded credentials; use ${ENV_USERNAME}/${ENV_PASSWORD}`,
      EXIT_USAGE_ERROR,
    );
  }
  opts.baseUrl = parsedUrl.origin;

  if (!opts.expectedSha || !SHA40_RE.test(opts.expectedSha.trim())) {
    throw new AuditCaptureError(
      "--expected-sha is required and must be a lowercase 40-character hex commit SHA",
      EXIT_USAGE_ERROR,
    );
  }
  opts.expectedSha = opts.expectedSha.trim();

  if (!opts.outputDir || !opts.outputDir.trim()) {
    throw new AuditCaptureError("--output-dir is required", EXIT_USAGE_ERROR);
  }
  opts.outputDir = path.resolve(opts.outputDir.trim());

  if (
    !opts.auditFile ||
    opts.auditFile.includes("/") ||
    opts.auditFile.includes("\\") ||
    opts.auditFile === "." ||
    opts.auditFile === ".." ||
    path.isAbsolute(opts.auditFile)
  ) {
    throw new AuditCaptureError(
      "--audit-file must be a plain filename without path separators",
      EXIT_USAGE_ERROR,
    );
  }

  if (!opts.environment || !opts.environment.trim()) {
    throw new AuditCaptureError("--environment must be non-empty", EXIT_USAGE_ERROR);
  }
  opts.environment = opts.environment.trim();

  return opts;
}

export function loadVisualContractFromGate(gatePath = GATE_SCRIPT_PATH) {
  const pyCode = [
    "import ast, json, pathlib, sys",
    "tree = ast.parse(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))",
    "targets = {'REQUIRED_VISUAL_ROUTES', 'REQUIRED_VISUAL_VIEWPORTS', 'DATA_DEPENDENT_VISUAL_ROUTES'}",
    "found = {}",
    "for node in tree.body:",
    "    if isinstance(node, ast.Assign):",
    "        for target in node.targets:",
    "            if isinstance(target, ast.Name) and target.id in targets:",
    "                val = ast.literal_eval(node.value)",
    "                found[target.id] = sorted(val)",
    "missing = sorted(targets - set(found))",
    "if missing:",
    "    raise SystemExit('missing contract constants: ' + ', '.join(missing))",
    "print(json.dumps(found))",
  ].join("\n");

  let stdout;
  try {
    stdout = execFileSync("python3", ["-c", pyCode, gatePath], {
      encoding: "utf-8",
      stdio: ["ignore", "pipe", "pipe"],
    });
  } catch (err) {
    throw new AuditCaptureError(
      `Failed to load visual contract from ${gatePath}: ${err.stderr || err.message}`,
      EXIT_USAGE_ERROR,
    );
  }

  const parsed = JSON.parse(stdout);
  const routes = parsed.REQUIRED_VISUAL_ROUTES;
  const viewports = parsed.REQUIRED_VISUAL_VIEWPORTS;
  const dataDependentRoutes = parsed.DATA_DEPENDENT_VISUAL_ROUTES;

  if (
    !Array.isArray(routes) ||
    routes.length === 0 ||
    !routes.every((r) => typeof r === "string" && r.startsWith("/"))
  ) {
    throw new AuditCaptureError("Invalid REQUIRED_VISUAL_ROUTES contract", EXIT_USAGE_ERROR);
  }
  if (
    !Array.isArray(viewports) ||
    viewports.length === 0 ||
    !viewports.every((v) => Number.isInteger(v) && v > 0)
  ) {
    throw new AuditCaptureError("Invalid REQUIRED_VISUAL_VIEWPORTS contract", EXIT_USAGE_ERROR);
  }
  if (
    !Array.isArray(dataDependentRoutes) ||
    !dataDependentRoutes.every((r) => typeof r === "string" && r.startsWith("/"))
  ) {
    throw new AuditCaptureError("Invalid DATA_DEPENDENT_VISUAL_ROUTES contract", EXIT_USAGE_ERROR);
  }

  const sortedViewports = [...new Set(viewports)].sort((a, b) => a - b);
  const dataDepSet = new Set(dataDependentRoutes);
  const baseRoutes = routes
    .filter((route) => !dataDepSet.has(route))
    .sort((a, b) => {
      const aHasQuery = a.includes("?") ? 1 : 0;
      const bHasQuery = b.includes("?") ? 1 : 0;
      if (aHasQuery !== bHasQuery) return aHasQuery - bHasQuery;
      return a.localeCompare(b);
    });

  return {
    routes: [...routes].sort(),
    base_routes: baseRoutes,
    viewports: sortedViewports,
    data_dependent_routes: [...dataDepSet].sort(),
  };
}

export function deriveRouteKey(routePath) {
  const parsed = new URL(routePath, "http://placeholder.invalid");
  const pathPart = parsed.pathname
    .replace(/^\/+/, "")
    .replace(/[^a-zA-Z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .toLowerCase();
  const segments = [pathPart || "root"];
  for (const [k, v] of parsed.searchParams.entries()) {
    const cleanK = k.replace(/[^a-zA-Z0-9]+/g, "-").replace(/^-+|-+$/g, "").toLowerCase();
    const cleanV = v.replace(/[^a-zA-Z0-9]+/g, "-").replace(/^-+|-+$/g, "").toLowerCase();
    if (cleanK && cleanV) segments.push(`${cleanK}-${cleanV}`);
    else if (cleanK) segments.push(cleanK);
  }
  return segments.join("-");
}

export function extractCorrelationId(headers = {}, body = null) {
  const lowerHeaders = {};
  for (const [k, v] of Object.entries(headers || {})) {
    lowerHeaders[String(k).toLowerCase()] = v;
  }
  for (const name of ["x-correlation-id", "correlation-id", "x-request-id"]) {
    const val = lowerHeaders[name];
    if (typeof val === "string" && val.trim()) return val.trim();
  }
  if (body && typeof body === "object" && !Array.isArray(body)) {
    const candidates = [
      body.correlation_id,
      body.correlationId,
      body.error?.correlation_id,
      body.error?.correlationId,
      body.detail?.correlation_id,
      body.detail?.error?.correlation_id,
    ];
    for (const candidate of candidates) {
      if (typeof candidate === "string" && candidate.trim()) return candidate.trim();
    }
  }
  return null;
}

export function deriveVdc005(releaseIdentity, expectedSha) {
  const status = releaseIdentity?.status;
  const body = releaseIdentity?.body;
  let apiReleaseSha = null;
  let webReleaseSha = null;
  let releaseProfile = null;
  if (status === 200 && body && typeof body === "object" && !Array.isArray(body)) {
    if (typeof body.release_sha === "string" && SHA40_RE.test(body.release_sha)) {
      apiReleaseSha = body.release_sha;
    }
    if (typeof body.web_release_sha === "string" && SHA40_RE.test(body.web_release_sha)) {
      webReleaseSha = body.web_release_sha;
    }
    if (typeof body.release_profile === "string" && body.release_profile.trim()) {
      releaseProfile = body.release_profile.trim();
    }
  }
  return {
    expected_sha: expectedSha,
    api_release_sha: apiReleaseSha,
    web_release_sha: webReleaseSha,
    release_profile: releaseProfile,
  };
}

export function scanJsonForFixtureMarkers(value, surface, secrets = []) {
  const hits = [];
  const visit = (node, jsonPath) => {
    if (node === null || node === undefined) return;
    if (Array.isArray(node)) {
      for (let i = 0; i < node.length; i += 1) {
        visit(node[i], `${jsonPath}[${i}]`);
      }
      return;
    }
    if (typeof node !== "object") return;
    for (const [key, entry] of Object.entries(node)) {
      const nextPath = `${jsonPath}.${key}`;
      if (typeof entry === "string" && FIXTURE_JSON_KEYS.has(key.toLowerCase())) {
        const lower = entry.trim().toLowerCase();
        if (SURROGATE_EXACT.has(lower) || SURROGATE_TOKEN_RE.test(entry)) {
          hits.push({
            surface: scrubSecrets(surface, secrets),
            json_path: nextPath,
            key,
            value: scrubSecrets(entry.slice(0, 120), secrets),
          });
        }
      } else if (entry && typeof entry === "object") {
        visit(entry, nextPath);
      }
    }
  };
  visit(value, "$");
  return hits;
}

export function scanDomTextForFixtureMarkers(text, dataAttrs, surface, secrets = []) {
  const hits = [];
  if (Array.isArray(dataAttrs)) {
    for (const attr of dataAttrs) {
      if (attr && typeof attr.name === "string") {
        hits.push({
          surface: scrubSecrets(surface, secrets),
          kind: "dom_attribute",
          attribute: attr.name,
          value: scrubSecrets(String(attr.value ?? "").slice(0, 120), secrets),
        });
      }
    }
  }
  if (typeof text === "string" && text.length) {
    const match = DOM_FIXTURE_TOKEN_RE.exec(text);
    if (match) {
      const start = Math.max(0, match.index - 24);
      const end = Math.min(text.length, match.index + match[0].length + 24);
      hits.push({
        surface: scrubSecrets(surface, secrets),
        kind: "dom_text",
        matched: match[1],
        excerpt: scrubSecrets(text.slice(start, end).replace(/\s+/g, " ").trim(), secrets),
      });
    }
  }
  return hits;
}

function safeServerActorId(accountId, envUsername, envPassword) {
  const raw = accountId.trim();
  const containsSecret =
    (envUsername && (raw === envUsername || raw.includes(envUsername))) ||
    (envPassword && raw.includes(envPassword));
  if (containsSecret) {
    const digest = crypto.createHash("sha256").update(raw, "utf-8").digest("hex").slice(0, 16);
    return `account-sha256:${digest}`;
  }
  return raw;
}

function readPngDimensions(buffer) {
  if (buffer.length < 24 || !buffer.subarray(0, 8).equals(PNG_SIGNATURE)) {
    throw new AuditCaptureError("Captured screenshot is not a valid PNG file");
  }
  const chunkType = buffer.subarray(12, 16).toString("ascii");
  if (chunkType !== "IHDR") {
    throw new AuditCaptureError(`Captured PNG missing IHDR header (found ${chunkType})`);
  }
  return {
    width: buffer.readUInt32BE(16),
    height: buffer.readUInt32BE(20),
  };
}

function writeJsonAtomic(filePath, payload) {
  const dir = path.dirname(filePath);
  fs.mkdirSync(dir, { recursive: true });
  const tmpPath = path.join(dir, `.${path.basename(filePath)}.tmp-${process.pid}-${Date.now()}`);
  try {
    fs.writeFileSync(tmpPath, `${JSON.stringify(payload, null, 2)}\n`, "utf-8");
    fs.renameSync(tmpPath, filePath);
  } catch (err) {
    try {
      fs.unlinkSync(tmpPath);
    } catch {
      // Ignore cleanup errors
    }
    throw err;
  }
}

async function fetchJsonProbe(requestCtx, url, timeoutMs, secrets) {
  const started = performance.now();
  try {
    const response = await requestCtx.get(url, {
      timeout: timeoutMs,
      maxRedirects: 0,
    });
    const durationMs = Math.round((performance.now() - started) * 100) / 100;
    const status = response.status();
    const headers = response.headers();
    const contentType = String(headers["content-type"] || "").toLowerCase();
    let body = null;
    const rawText = await response.text();
    if (contentType.includes("application/json") || rawText.trim().startsWith("{") || rawText.trim().startsWith("[")) {
      try {
        body = JSON.parse(rawText);
      } catch {
        body = scrubSecrets(rawText.slice(0, MAX_TEXT_BODY_CHARS), secrets);
      }
    } else if (rawText.length > 0) {
      body = scrubSecrets(rawText.slice(0, MAX_TEXT_BODY_CHARS), secrets);
    }
    const correlationId = extractCorrelationId(headers, body);
    return {
      status,
      body,
      durationMs,
      correlationId: correlationId ? scrubSecrets(correlationId, secrets) : null,
      headers,
    };
  } catch (err) {
    const durationMs = Math.round((performance.now() - started) * 100) / 100;
    return {
      status: 0,
      body: { error: { code: "REQUEST_FAILED", summary: scrubSecrets(err.message, secrets) } },
      durationMs,
      correlationId: null,
      headers: {},
    };
  }
}

function normalizeIntakeLink(rawHref, baseOrigin) {
  if (typeof rawHref !== "string" || !rawHref.trim()) return null;
  let parsed;
  try {
    parsed = new URL(rawHref, baseOrigin);
  } catch {
    return null;
  }
  if (parsed.origin !== baseOrigin) return null;
  const parts = parsed.pathname.split("/").filter(Boolean);
  if (parts.length !== 2 || parts[0] !== "intake") return null;
  const caseId = decodeURIComponent(parts[1]).trim();
  if (!caseId || caseId === "new") return null;
  return `${baseOrigin}/intake/${encodeURIComponent(caseId)}`;
}

async function runCapture(opts, username, password) {
  const secrets = [username, password];
  const contract = loadVisualContractFromGate();
  const { chromium } = await import("@playwright/test");

  const browser = await chromium.launch({ headless: true });
  const createdPngs = [];
  const blockedWriteRequests = [];
  const fixtureScan = {
    scannedSurfaces: 0,
    surfaces: [],
    hits: [],
  };
  const discoveredIntakeSet = new Set();
  const scannedRoutes = new Set();
  const usedFileNames = new Set();

  try {
    // Reuse settings from tests/e2e/live/playwright.live.config.ts:
    // headless chromium, fresh context, no trace, no video, no storageState.
    const context = await browser.newContext({
      viewport: { width: contract.viewports[0], height: 844 },
      deviceScaleFactor: 1,
      ignoreHTTPSErrors: false,
    });
    const page = await context.newPage();

    // Step 1: Formal /login form submission (reusing tests/e2e/live/business-ui.live.ts)
    const loginUrl = new URL("/login", opts.baseUrl).href;
    await page.goto(loginUrl, { waitUntil: "domcontentloaded", timeout: opts.timeoutMs });
    await page.locator('input[name="username"]').fill(username);
    await page.locator('input[name="password"]').fill(password);

    const loginNavPromise = page
      .waitForEvent("framenavigated", {
        predicate: (frame) => frame === page.mainFrame(),
        timeout: opts.timeoutMs,
      })
      .catch(() => null);
    await page.locator('button[type="submit"]').click({ timeout: opts.timeoutMs });
    await loginNavPromise;
    await page.waitForLoadState("load", { timeout: opts.timeoutMs }).catch(() => null);

    const postLoginUrl = new URL(page.url());
    if (
      postLoginUrl.pathname === "/login" ||
      /^\/login(?:\/|\?|$)/.test(postLoginUrl.pathname + postLoginUrl.search)
    ) {
      const errorCode = postLoginUrl.searchParams.get("error");
      const detail = errorCode ? ` (${scrubSecrets(errorCode, secrets)})` : "";
      throw new AuditCaptureError(
        `Login via /login failed or remained on login page${detail}`,
        EXIT_CAPTURE_ERROR,
      );
    }

    // Step 2: Enforce strictly read-only HTTP methods after login
    await context.route("**/*", async (route) => {
      const req = route.request();
      const method = req.method().toUpperCase();
      if (READ_ONLY_METHODS.has(method)) {
        await route.continue();
        return;
      }
      let reqPath = "";
      try {
        const u = new URL(req.url());
        reqPath = `${u.pathname}${u.search}`;
      } catch {
        reqPath = scrubSecrets(req.url(), secrets);
      }
      blockedWriteRequests.push({
        method,
        path: scrubSecrets(reqPath, secrets),
      });
      await route.abort("blockedbyclient");
    });

    // Step 3: Server-authoritative identity check (roles never from CLI)
    const principalProbe = await fetchJsonProbe(
      context.request,
      `${opts.baseUrl}/api/v1/auth/principal`,
      opts.timeoutMs,
      secrets,
    );
    if (
      principalProbe.status !== 200 ||
      !principalProbe.body ||
      typeof principalProbe.body !== "object" ||
      Array.isArray(principalProbe.body)
    ) {
      throw new AuditCaptureError(
        `Server principal check failed with status ${principalProbe.status}`,
        EXIT_CAPTURE_ERROR,
      );
    }
    const accountId = principalProbe.body.account_id;
    const serverRoles = principalProbe.body.roles;
    if (typeof accountId !== "string" || !accountId.trim()) {
      throw new AuditCaptureError(
        "Server principal response missing valid account_id",
        EXIT_CAPTURE_ERROR,
      );
    }
    if (
      !Array.isArray(serverRoles) ||
      serverRoles.length === 0 ||
      !serverRoles.every((r) => typeof r === "string" && r.trim().length > 0)
    ) {
      throw new AuditCaptureError(
        "Server principal response missing non-empty roles list",
        EXIT_CAPTURE_ERROR,
      );
    }
    if (serverRoles.includes(FORBIDDEN_ROLE)) {
      throw new AuditCaptureError(
        `Refused: authenticated account holds forbidden role '${FORBIDDEN_ROLE}'`,
        EXIT_ADMIN_REFUSED,
      );
    }

    const actorId = safeServerActorId(accountId, username, password);
    const businessAccount = {
      ok: true,
      username: actorId,
      roles: [...new Set(serverRoles)],
    };

    // Step 4: Bootstrap & Release-Identity probes
    const bootstrapProbe = await fetchJsonProbe(
      context.request,
      `${opts.baseUrl}/api/v1/operator/bootstrap`,
      opts.timeoutMs,
      secrets,
    );
    const bootstrapCheck = {
      status: bootstrapProbe.status,
      duration_ms: bootstrapProbe.durationMs,
      ...(bootstrapProbe.correlationId ? { correlation_id: bootstrapProbe.correlationId } : {}),
    };
    if (bootstrapProbe.status === 200 && bootstrapProbe.body && typeof bootstrapProbe.body === "object") {
      fixtureScan.scannedSurfaces += 1;
      fixtureScan.surfaces.push("api:/api/v1/operator/bootstrap");
      fixtureScan.hits.push(
        ...scanJsonForFixtureMarkers(
          bootstrapProbe.body,
          "api:/api/v1/operator/bootstrap",
          secrets,
        ),
      );
    }

    const releaseIdentityProbe = await fetchJsonProbe(
      context.request,
      `${opts.baseUrl}/api/v1/platform/release-identity`,
      opts.timeoutMs,
      secrets,
    );
    const releaseIdentity = {
      status: releaseIdentityProbe.status,
      body: releaseIdentityProbe.body,
      duration_ms: releaseIdentityProbe.durationMs,
      ...(releaseIdentityProbe.correlationId
        ? { correlation_id: releaseIdentityProbe.correlationId }
        : {}),
    };
    const vdc005 = deriveVdc005(releaseIdentity, opts.expectedSha);

    // Step 5: Persistent page listeners routed to active slot
    let activeSlot = null;
    const scannedApiSet = new Set();

    page.on("console", (msg) => {
      if (!activeSlot || msg.type() !== "error") return;
      activeSlot.consoleErrors.push(scrubSecrets(msg.text(), secrets));
    });
    page.on("pageerror", (err) => {
      if (!activeSlot) return;
      activeSlot.consoleErrors.push(scrubSecrets(err.message || String(err), secrets));
    });
    page.on("response", (response) => {
      const slot = activeSlot;
      if (!slot) return;
      const task = (async () => {
        const status = response.status();
        const req = response.request();
        const method = req.method().toUpperCase();
        const rawUrl = response.url();
        let parsedUrl = null;
        try {
          parsedUrl = new URL(rawUrl);
        } catch {
          parsedUrl = null;
        }
        const headers = response.headers();
        const contentType = String(headers["content-type"] || "").toLowerCase();
        const reqPath = parsedUrl ? `${parsedUrl.pathname}${parsedUrl.search}` : rawUrl;

        let parsedBody = null;
        if (
          status >= 400 ||
          (status === 200 &&
            parsedUrl &&
            parsedUrl.origin === opts.baseUrl &&
            parsedUrl.pathname.startsWith("/api/v1/") &&
            contentType.includes("application/json"))
        ) {
          let timer = null;
          try {
            // Bound body reads so a page that ignores a fetch() body cannot
            // stall slot capture indefinitely.
            const text = await Promise.race([
              response.text(),
              new Promise((_, reject) => {
                timer = setTimeout(
                  () => reject(new Error("response body read timed out")),
                  RESPONSE_BODY_TIMEOUT_MS,
                );
              }),
            ]);
            if (text && (contentType.includes("application/json") || text.trim().startsWith("{"))) {
              parsedBody = JSON.parse(text);
            }
          } catch {
            parsedBody = null;
          } finally {
            if (timer !== null) clearTimeout(timer);
          }
        }

        if (status >= 400) {
          const correlationId = extractCorrelationId(headers, parsedBody);
          slot.httpErrors.push({
            method,
            path: scrubSecrets(reqPath, secrets),
            url: scrubSecrets(rawUrl, secrets),
            status,
            ...(correlationId ? { correlation_id: scrubSecrets(correlationId, secrets) } : {}),
          });
        } else if (
          status === 200 &&
          parsedBody &&
          typeof parsedBody === "object" &&
          parsedUrl &&
          parsedUrl.origin === opts.baseUrl &&
          parsedUrl.pathname.startsWith("/api/v1/")
        ) {
          const surfaceKey = `api:${parsedUrl.pathname}${parsedUrl.search}`;
          if (!scannedApiSet.has(surfaceKey)) {
            scannedApiSet.add(surfaceKey);
            fixtureScan.scannedSurfaces += 1;
            fixtureScan.surfaces.push(scrubSecrets(surfaceKey, secrets));
          }
          fixtureScan.hits.push(...scanJsonForFixtureMarkers(parsedBody, surfaceKey, secrets));
        }
      })();
      slot.pending.push(task);
    });

    fs.mkdirSync(opts.outputDir, { recursive: true });
    const slots = [];

    const captureSlot = async (routePath, viewportWidth, discoverIntake) => {
      const routeKey = deriveRouteKey(routePath);
      const fileName = `${routeKey}_${viewportWidth}px.png`;
      if (usedFileNames.has(fileName)) {
        throw new AuditCaptureError(`Duplicate screenshot filename derived: ${fileName}`);
      }
      usedFileNames.add(fileName);

      const height = viewportWidth <= 480 ? 844 : 900;
      await page.setViewportSize({ width: viewportWidth, height });

      const slotState = {
        consoleErrors: [],
        httpErrors: [],
        pending: [],
      };
      activeSlot = slotState;
      try {
        const targetUrl = new URL(routePath, opts.baseUrl).href;
        try {
          await page.goto(targetUrl, { waitUntil: "networkidle", timeout: opts.timeoutMs });
        } catch {
          await page.waitForLoadState("load", { timeout: opts.timeoutMs }).catch(() => null);
        }
        if (opts.settleMs > 0) {
          await page.waitForTimeout(opts.settleMs);
        }
        await Promise.allSettled(slotState.pending);

        const metrics = await page.evaluate(() => {
          const docEl = document.documentElement;
          const innerWidth = window.innerWidth;
          const scrollWidth = Math.ceil(docEl ? docEl.scrollWidth : innerWidth);
          const bodyText = document.body ? document.body.innerText || "" : "";
          const dataAttrs = [];
          for (const el of document.querySelectorAll(
            "[data-fixture], [data-mock], [data-data-origin]",
          )) {
            for (const name of ["data-fixture", "data-mock", "data-data-origin"]) {
              if (el.hasAttribute(name)) {
                dataAttrs.push({ name, value: el.getAttribute(name) || "" });
              }
            }
          }
          const hrefs = Array.from(document.querySelectorAll("a[href]")).map(
            (anchor) => anchor.getAttribute("href") || "",
          );
          return { innerWidth, scrollWidth, bodyText, dataAttrs, hrefs };
        });

        const surface = `dom:${routePath}@${viewportWidth}`;
        fixtureScan.scannedSurfaces += 1;
        fixtureScan.surfaces.push(surface);
        fixtureScan.hits.push(
          ...scanDomTextForFixtureMarkers(metrics.bodyText, metrics.dataAttrs, surface, secrets),
        );

        if (discoverIntake) {
          scannedRoutes.add(routePath);
          for (const href of metrics.hrefs) {
            const normalized = normalizeIntakeLink(href, opts.baseUrl);
            if (normalized) discoveredIntakeSet.add(normalized);
          }
        }

        const pngPath = path.join(opts.outputDir, fileName);
        await page.screenshot({ path: pngPath, type: "png", fullPage: true });
        createdPngs.push(pngPath);

        const pngBuffer = fs.readFileSync(pngPath);
        const { width: pngWidth } = readPngDimensions(pngBuffer);
        if (pngWidth !== viewportWidth) {
          throw new AuditCaptureError(
            `PNG width mismatch for ${fileName}: expected ${viewportWidth}, got ${pngWidth}`,
          );
        }
        const sha256 = crypto.createHash("sha256").update(pngBuffer).digest("hex");
        const overflowPx = Math.max(0, metrics.scrollWidth - metrics.innerWidth);

        slots.push({
          route_key: routeKey,
          route_path: routePath,
          width_px: viewportWidth,
          png_width: pngWidth,
          file_name: fileName,
          sha256,
          final_url: scrubSecrets(page.url(), secrets),
          scroll_width: metrics.scrollWidth,
          inner_width: metrics.innerWidth,
          overflow_px: overflowPx,
          has_horizontal_overflow: overflowPx > 0,
          console_errors: slotState.consoleErrors,
          http_errors: slotState.httpErrors,
        });
      } finally {
        activeSlot = null;
      }
    };

    // Capture all base routes across all required viewports
    for (const routePath of contract.base_routes) {
      for (const viewportWidth of contract.viewports) {
        await captureSlot(routePath, viewportWidth, true);
      }
    }

    // If a readable intake case was discovered, capture all required viewports for it
    const discoveredLinks = [...discoveredIntakeSet].sort();
    let selectedIntakeRoutePath = null;
    if (discoveredLinks.length > 0 && contract.data_dependent_routes.includes("/intake/:intakeId")) {
      const selectedUrl = new URL(discoveredLinks[0]);
      selectedIntakeRoutePath = selectedUrl.pathname;
      for (const viewportWidth of contract.viewports) {
        await captureSlot(selectedIntakeRoutePath, viewportWidth, false);
      }
    }

    if (blockedWriteRequests.length > 0) {
      throw new AuditCaptureError(
        `Read-only invariant violated: blocked ${blockedWriteRequests.length} non-GET/HEAD/OPTIONS request(s): ${JSON.stringify(blockedWriteRequests)}`,
        EXIT_CAPTURE_ERROR,
      );
    }

    const fixturePerformed = fixtureScan.scannedSurfaces > 0;
    const auditPayload = {
      recorded_at_utc: new Date().toISOString(),
      environment: opts.environment,
      base_url: opts.baseUrl,
      expected_release_sha: opts.expectedSha,
      contract_source: "delivery_toolchain/e2e/check_product_grade_ci_gates.py",
      read_only_enforced: true,
      blocked_write_requests: blockedWriteRequests,
      release_identity: releaseIdentity,
      business_account: businessAccount,
      bootstrap_check: bootstrapCheck,
      production_fixture_count: fixturePerformed ? fixtureScan.hits.length : null,
      fixture_marker_hits: fixtureScan.hits,
      fixture_scan: {
        performed: fixturePerformed,
        scanned_surfaces: fixtureScan.scannedSurfaces,
        hit_count: fixtureScan.hits.length,
        surfaces: fixtureScan.surfaces,
      },
      discovered_intake_case: {
        links: discoveredLinks,
        selected_route_path: selectedIntakeRoutePath,
        scanned_routes: [...scannedRoutes].sort(),
      },
      slots,
      vdc: {
        vdc_005_version_check: vdc005,
      },
    };

    const auditPath = path.join(opts.outputDir, opts.auditFile);
    writeJsonAtomic(auditPath, auditPayload);
    console.log(`capture_visual_audit: wrote ${auditPath} (${slots.length} slots)`);
    return EXIT_OK;
  } catch (err) {
    // Clean up any partial screenshots written during a refused/failed run
    for (const pngPath of createdPngs) {
      try {
        fs.unlinkSync(pngPath);
      } catch {
        // Ignore cleanup errors
      }
    }
    throw err;
  } finally {
    await browser.close();
  }
}

async function main() {
  const secrets = [process.env[ENV_USERNAME] || "", process.env[ENV_PASSWORD] || ""];
  try {
    const opts = parseArgs(process.argv.slice(2));
    if (opts.printContract) {
      console.log(JSON.stringify(loadVisualContractFromGate(), null, 2));
      return EXIT_OK;
    }

    const username = process.env[ENV_USERNAME] || "";
    const password = process.env[ENV_PASSWORD] || "";
    if (!username || !password) {
      throw new AuditCaptureError(
        `Both ${ENV_USERNAME} and ${ENV_PASSWORD} environment variables are required`,
        EXIT_USAGE_ERROR,
      );
    }

    return await runCapture(opts, username, password);
  } catch (err) {
    const exitCode = err instanceof AuditCaptureError ? err.exitCode : EXIT_CAPTURE_ERROR;
    const message = scrubSecrets(err?.message || String(err), secrets);
    console.error(`capture_visual_audit: ${message}`);
    return exitCode;
  }
}

const isDirectEntry =
  typeof process.argv[1] === "string" && import.meta.url === pathToFileURL(process.argv[1]).href;
if (isDirectEntry) {
  const code = await main();
  process.exit(code);
}
