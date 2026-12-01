import { expect, test, type Page } from "@playwright/test";
import nativeCameraPurpose from "../fixtures/operator-store-camera-purpose-native.json";
import currentMemoryWorkflow from "../fixtures/operator-store-typed-workflow-memory.json";
import { createHash } from "node:crypto";

type StoreLightStatus = "green" | "yellow" | "red";
type StoreOpsIssue = {
  id: string;
  title: string;
  storeId: string;
  storeName: string;
  status: string;
  severity: string;
  source: string;
  ownerRoleId: string;
  ownerName: string;
  slaDueAt: string;
  createdAt: string;
  updatedAt: string;
  evidenceIds: string[];
  summary: string;
  workflowRecords?: Record<string, unknown>[];
  outcomeReviews?: Record<string, unknown>[];
};

type MemoryWorkflowSample = {
  requestPayload: Record<string, unknown>;
  issueUpdatedAt: string;
  record: Record<string, unknown>;
  auditEvent: { id: string; occurredAt: string; metadata: Record<string, unknown> };
  evidenceItem?: Record<string, unknown>;
};
const memoryWorkflowSamples = currentMemoryWorkflow.actions as unknown as Record<string, MemoryWorkflowSample>;

function canonicalFixtureJSON(value: unknown): string {
  if (Array.isArray(value)) return "[" + value.map(canonicalFixtureJSON).join(",") + "]";
  if (value !== null && typeof value === "object") {
    const row = value as Record<string, unknown>;
    return "{" + Object.keys(row).sort().map((key) => JSON.stringify(key) + ":" + canonicalFixtureJSON(row[key])).join(",") + "}";
  }
  return JSON.stringify(value);
}

// These are explicitly mocked transport bindings around current, actually
// captured MemoryStoreOpsService records. They are not authenticated SQL,
// delivered media, device execution or measured outcome evidence.
function bindMemoryWorkflowReceipt(
  sample: MemoryWorkflowSample,
  action: string,
  issue: StoreOpsIssue,
  sourceIssueUpdatedAt: string,
  payload: Record<string, unknown>,
  headers: Record<string, string>,
) {
  const expectedPayload = structuredClone(sample.requestPayload);
  if (action === "field-report") expectedPayload.observedAt = sourceIssueUpdatedAt;
  expect(payload).toMatchObject(expectedPayload);
  const record = structuredClone(sample.record);
  const auditEvent = structuredClone(sample.auditEvent);
  record.correlationId = headers["x-correlation-id"];
  record.sourceIssueUpdatedAt = sourceIssueUpdatedAt;
  record.recordedAt = issue.updatedAt;
  if (action === "field-report") (record.submission as Record<string, unknown>).observedAt = payload.observedAt;
  auditEvent.occurredAt = action === "camera-purpose" ? sample.auditEvent.occurredAt : issue.updatedAt;
  auditEvent.metadata.idempotencyKey = headers["idempotency-key"];
  auditEvent.metadata.reviewRecordHash = createHash("sha256").update(canonicalFixtureJSON(record)).digest("hex");
  const history = action === "outcome" ? "outcomeReviews" : "workflowRecords";
  issue[history] = [...(issue[history] ?? []), record];
  return { auditEvent };
}

const stores = [
  {
    id: "ST-008",
    name: "台北信義 A11",
    district: "Xinyi",
    city: "Taipei",
    manager: "Mina Chen",
    lights: {
      demand: "green",
      operations: "red",
      staffing: "yellow",
      margin: "yellow",
    },
    riskScore: 88,
  },
  {
    id: "ST-014",
    name: "台北大安復興",
    district: "Da-an",
    city: "Taipei",
    manager: "Leo Huang",
    lights: {
      demand: "green",
      operations: "yellow",
      staffing: "green",
      margin: "green",
    },
    riskScore: 52,
  },
  {
    id: "ST-021",
    name: "新北板橋文化",
    district: "Banqiao",
    city: "New Taipei",
    manager: "An Lin",
    lights: {
      demand: "yellow",
      operations: "yellow",
      staffing: "red",
      margin: "red",
    },
    riskScore: 79,
  },
] as const;

const baseIssues: StoreOpsIssue[] = [
  {
    id: "ISS-1024",
    title: "晚間負評與清潔分數同步惡化",
    storeId: "ST-008",
    storeName: "台北信義 A11",
    status: "new",
    severity: "critical",
    source: "multiSignal",
    ownerRoleId: "opsLead",
    ownerName: "營運主管",
    slaDueAt: "2026-07-05T11:00:00.000Z",
    createdAt: "2026-07-05T06:24:00.000Z",
    updatedAt: "2026-07-05T06:24:00.000Z",
    evidenceIds: ["EV-1024-CAM", "EV-1024-FOUR"],
    summary:
      "Payment, review, camera, and ForecastOps signals point to a peak-hour incident.",
  },
  {
    id: "ISS-1021",
    title: "冷氣遠端重啟等待核准",
    storeId: "ST-014",
    storeName: "台北大安復興",
    status: "waitingapproval",
    severity: "high",
    source: "iot",
    ownerRoleId: "facilitiesLead",
    ownerName: "工務主任",
    slaDueAt: "2026-07-05T10:30:00.000Z",
    createdAt: "2026-07-05T04:50:00.000Z",
    updatedAt: "2026-07-05T07:30:00.000Z",
    evidenceIds: [],
    summary: "HVAC telemetry shows repeated compressor fault codes.",
  },
  {
    id: "ISS-1008",
    title: "補班日人力不足觀察中",
    storeId: "ST-021",
    storeName: "新北板橋文化",
    status: "observing",
    severity: "medium",
    source: "forecastOps",
    ownerRoleId: "supportLead",
    ownerName: "客服主管",
    slaDueAt: "2026-07-06T03:00:00.000Z",
    createdAt: "2026-07-04T02:10:00.000Z",
    updatedAt: "2026-07-05T01:15:00.000Z",
    evidenceIds: [],
    summary: "ForecastOps staffing light remains red after shift swap.",
  },
];

const baseEvidence = [
  {
    id: "EV-1024-CAM",
    issueId: "ISS-1024",
    kind: "camera",
    title: "Camera event placeholder",
    sourceLabel: "Camera Access",
    summary:
      "Video access is locked until an operator records a purpose for review.",
    polarity: "neutral",
    confidence: 0.7,
    occurredAt: "2026-07-04T20:05:00.000Z",
    lockedReason:
      "Purpose confirmation required before camera evidence can be opened.",
  },
  {
    id: "EV-1024-FOUR",
    issueId: "ISS-1024",
    kind: "forecastOps",
    title: "ForecastOps four-light snapshot",
    sourceLabel: "ForecastOps",
    summary: "Operations light is red; staffing and margin lights are yellow.",
    polarity: "supporting",
    confidence: 0.88,
    occurredAt: "2026-07-05T05:00:00.000Z",
  },
];

test("Package 10 issue detail exposes the four-light evidence without legacy filter chips", async ({
  page,
}) => {
  await mockStoreOpsApi(page);

  await page.goto("/operator");
  await page.getByRole("button", { name: /門市營運|Store Ops/ }).click();
  // The original lazy workspace can compile on first use in the dev-server lane.
  await expect(
    page.locator('[data-screen-label="Store Ops 門市營運"]'),
  ).toBeVisible({ timeout: 30_000 });

  await expect(page.locator('[aria-label="門市 Issue queue"]')).toContainText(
    "晚間負評與清潔分數同步惡化",
  );
  await page.locator('[aria-label="門市 Issue queue"] [data-issue-id="ISS-1024"]').click();
  await expect(page.getByText("FORECASTOPS 四燈")).toBeVisible();
  // This legacy mock has no health-owner metadata; its raw colors are not measurements.
  for (const dimension of ["需求", "設備", "清潔", "利潤"]) {
    await expect(page.getByText(`${dimension} 資料不可用`, { exact: true })).toBeVisible();
  }
  await expect(page.getByText("設備 紅", { exact: true })).toHaveCount(0);
  await expect(
    page.getByRole("button", { name: /Operations Red 1/ }),
  ).toHaveCount(0);
});

test("ISS-1024 lifecycle writes through Store Ops API and reloads updated state", async ({
  page,
}) => {
  const api = await mockStoreOpsApi(page);

  await page.goto("/operator");
  await page.getByRole("button", { name: /門市營運|Store Ops/ }).click();
  await expect(
    page.locator('[data-screen-label="Store Ops 門市營運"]'),
  ).toBeVisible({ timeout: 30_000 });

  await page.getByRole("button", { exact: true, name: "完成 Triage" }).click();
  await expect(page.getByRole("dialog").getByLabel("研判備註（選填）")).toHaveValue("");
  await page.getByRole("dialog")
    .getByLabel("研判備註（選填）")
    .fill(String(memoryWorkflowSamples.triage.requestPayload.notes));
  await page.getByRole("dialog")
    .getByRole("button", { exact: true, name: "完成 Triage" })
    .click();
  await waitForWrite(api, "/api/v1/operator/store-ops/issues/ISS-1024/triage");
  await expect(
    page.getByRole("button", { exact: true, name: "指派負責人" }),
  ).toBeVisible();

  await page.getByRole("button", { exact: true, name: "指派負責人" }).click();
  await page.getByRole("dialog").getByRole("button", { exact: true, name: "確認指派" }).click();
  await waitForWrite(api, "/api/v1/operator/store-ops/issues/ISS-1024/assign");
  await expect(
    page.getByRole("button", { exact: true, name: "建立處置" }),
  ).toBeVisible();

  await page
    .getByRole("button", { exact: true, name: "建立處置" })
    .click();
  await page.getByRole("dialog")
    .getByRole("button", { exact: true, name: "建立處置" })
    .click();
  await waitForWrite(api, "/api/v1/operator/store-ops/issues/ISS-1024/actions");
  await expect(
    page.getByRole("button", { exact: true, name: "提交現場回報" }),
  ).toBeVisible();

  await page
    .getByRole("button", { exact: true, name: "提交現場回報" })
    .click();
  await page
    .getByLabel("回報摘要")
    .fill("Counter lane cleaned and payment queue cleared.");
  await page
    .getByRole("button", { exact: true, name: "送出回報" })
    .click();
  await waitForWrite(
    api,
    "/api/v1/operator/store-ops/issues/ISS-1024/field-report",
  );
  await expect(
    page.getByRole("button", { exact: true, name: "判斷成效" }),
  ).toBeVisible();

  await page.getByRole("button", { exact: true, name: "判斷成效" }).click();
  await page
    .getByLabel("判斷理由")
    .fill("Negative review cluster stopped after field action.");
  await page
    .getByLabel("證據核對摘要")
    .fill("Payment queue and CS case trend returned to baseline.");
  await page
    .getByRole("button", { exact: true, name: "送出成效判斷" })
    .click();
  await waitForWrite(api, "/api/v1/operator/store-ops/issues/ISS-1024/outcome");

  await expect(page.locator('[aria-label="ISS-1024 detail"]')).toContainText(
    "已結案",
  );
  expect(api.writeRequests.map((url) => url.pathname)).toEqual(
    expect.arrayContaining([
      "/api/v1/operator/store-ops/issues/ISS-1024/triage",
      "/api/v1/operator/store-ops/issues/ISS-1024/assign",
      "/api/v1/operator/store-ops/issues/ISS-1024/actions",
      "/api/v1/operator/store-ops/issues/ISS-1024/field-report",
      "/api/v1/operator/store-ops/issues/ISS-1024/outcome",
    ]),
  );
  expect(
    api.writeHeaders.every(
      (headers) => headers["idempotency-key"] && headers["x-correlation-id"],
    ),
  ).toBe(true);
});

test("camera evidence remains locked until permitted purpose is submitted", async ({
  page,
}) => {
  const api = await mockStoreOpsApi(page);

  await page.goto("/operator");
  await page.getByRole("button", { name: /門市營運|Store Ops/ }).click();
  await expect(page).toHaveURL(/[?&]ws=store(&|$)/);
  await expect(
    page.locator('[data-screen-label="Store Ops 門市營運"]'),
  ).toBeVisible({ timeout: 30_000 });
  // This unlabelled mocked API is a canonical response, even in E2E/POC.
  // Wait for its stable unavailable tile rather than the initial demo flash.
  const detail = page.locator('[aria-label="ISS-1024 detail"]');
  const cameraTile = detail.locator("article").filter({ has: page.getByText("Camera 影像", { exact: true }) });
  await expect(cameraTile.getByText("影像內容不可用", { exact: true })).toBeVisible();
  await expect(cameraTile.getByText("影像內容不可用；調閱目的紀錄不代表存取授權。", { exact: true })).toBeVisible();
  await expect(cameraTile.getByText(baseEvidence[0].title, { exact: true })).toHaveCount(0);
  await expect(cameraTile.getByText(baseEvidence[0].summary, { exact: true })).toHaveCount(0);
  await expect(cameraTile.locator("video, audio, iframe, img, source")).toHaveCount(0);

  await cameraTile.getByRole("button", { name: "填寫調閱目的", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "調閱 Camera 片段" });
  await dialog
    .getByRole("textbox", { name: /調閱目的/ })
    .fill("payment incident quality audit");
  await dialog.getByText("調閱範圍與保留設定", { exact: true }).click();
  await dialog.getByRole("textbox", { name: "攝影機位置", exact: true })
    .fill(nativeCameraPurpose.requestPayload.cameraLocation);
  await dialog.getByRole("textbox", { name: "調閱時段", exact: true })
    .fill(nativeCameraPurpose.requestPayload.timeWindow);
  await dialog.getByRole("button", { exact: true, name: "記錄目的並檢視" }).click();
  await expect(dialog.getByText("必須確認隱私與稽核告知。")).toBeVisible();
  expect(api.writeRequests).toEqual([]);
  await expect(cameraTile.getByText("影像內容不可用", { exact: true })).toBeVisible();
  await dialog
    .getByRole("checkbox", { name: /確認隱私與稽核告知/ })
    .check();
  const [purposeRequest] = await Promise.all([
    page.waitForRequest(request => request.method() === "POST" && new URL(request.url()).pathname === "/api/v1/operator/store-ops/issues/ISS-1024/camera-purpose"),
    dialog.getByRole("button", { exact: true, name: "記錄目的並檢視" }).click(),
  ]);
  expect(purposeRequest.postDataJSON()).toMatchObject({ purpose: "payment incident quality audit", privacyAcknowledged: true });
  await waitForWrite(
    api,
    "/api/v1/operator/store-ops/issues/ISS-1024/camera-purpose",
  );

  await expect(dialog).toHaveCount(0);
  await expect(cameraTile.getByText("調閱目的已記錄", { exact: true })).toBeVisible();
  await expect(cameraTile.getByText("影像內容不可用；調閱目的紀錄不代表存取授權。", { exact: true })).toBeVisible();
  await expect(cameraTile.getByRole("button", { name: "更新調閱目的", exact: true })).toBeVisible();
  await expect(page.getByText("影像已解鎖", { exact: true })).toHaveCount(0);
  await expect(cameraTile.getByText(nativeCameraPurpose.evidenceItem.title, { exact: true })).toHaveCount(0);
  await expect(cameraTile.getByText(nativeCameraPurpose.evidenceItem.summary, { exact: true })).toHaveCount(0);
  await expect(cameraTile.getByText(memoryWorkflowSamples["camera-purpose"].evidenceItem!.title as string, { exact: true })).toHaveCount(0);
  await expect(cameraTile.getByText(memoryWorkflowSamples["camera-purpose"].evidenceItem!.summary as string, { exact: true })).toHaveCount(0);
  await expect(cameraTile.locator("video, audio, iframe, img, source")).toHaveCount(0);
  const purposeWrites = api.writeRequests.flatMap((url, index) =>
    url.pathname.endsWith("/issues/ISS-1024/camera-purpose") ? [index] : []);
  expect(purposeWrites).toHaveLength(1);
  expect(api.writeHeaders[purposeWrites[0]]["idempotency-key"]).toBeTruthy();
  expect(api.writeHeaders[purposeWrites[0]]["x-correlation-id"]).toBeTruthy();
  expect(
    api.writeRequests.some(
      (url) =>
        url.pathname ===
        "/api/v1/operator/store-ops/issues/ISS-1024/camera-purpose",
    ),
  ).toBe(true);
});

async function mockStoreOpsApi(page: Page) {
  const issues = baseIssues.map((issue) => ({
    ...issue,
    evidenceIds: [...issue.evidenceIds],
  }));
  const evidence = baseEvidence.map((item) => ({ ...item }));
  const auditEvents: unknown[] = [];
  const readRequests: URL[] = [];
  const writeRequests: URL[] = [];
  const writeHeaders: Record<string, string>[] = [];

  await page.route("**/api/v1/operator/store-ops/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());

    if (request.method() === "GET" && url.pathname.endsWith("/issues")) {
      readRequests.push(url);
      const filtered = filterIssues(issues, url);
      await route.fulfill({
        contentType: "application/json",
        body: JSON.stringify({
          stores,
          issues: filtered,
          evidence,
          auditEvents,
          fourLightSummary: summarizeLights(issues),
          count: filtered.length,
          filters: Object.fromEntries(url.searchParams.entries()),
        }),
      });
      return;
    }

    if (request.method() === "POST") {
      writeRequests.push(url);
      writeHeaders.push(request.headers());
      const issue = issues.find((item) =>
        url.pathname.includes(`/issues/${item.id}/`),
      );
      let cameraPurposeReceipt;
      const action = url.pathname.split("/").at(-1)!;
      const sample = memoryWorkflowSamples[action];
      const sourceIssueUpdatedAt = issue?.updatedAt;
      if (issue) {
        if (url.pathname.endsWith("/triage")) issue.status = "triaged";
        else if (url.pathname.endsWith("/assign")) issue.status = "assigned";
        else if (url.pathname.endsWith("/actions")) issue.status = "inprogress";
        else if (url.pathname.endsWith("/field-report"))
          issue.status = "observing";
        else if (url.pathname.endsWith("/outcome")) issue.status = "closed";
        else if (url.pathname.endsWith("/camera-purpose")) {
          const camera = evidence.find((item) => item.id === "EV-1024-CAM");
          if (camera) {
            // This declared mock copies a real owned-memory native producer
            // receipt; missing lockedReason by itself is not unlock evidence.
            expect(issue.id).toBe(nativeCameraPurpose.evidenceItem.issueId);
            expect(request.postDataJSON()).toMatchObject(nativeCameraPurpose.requestPayload);
            delete (camera as { lockedReason?: string }).lockedReason;
            Object.assign(camera, structuredClone(sample.evidenceItem));
            // Current producer updates issue time with the saved purpose record.
            issue.updatedAt = sample.issueUpdatedAt;
            cameraPurposeReceipt = { evidenceItem: camera };
          }
        }
        if (!url.pathname.endsWith("/camera-purpose")) issue.updatedAt = new Date().toISOString();
        if (sample && sourceIssueUpdatedAt) {
          const receipt = bindMemoryWorkflowReceipt(sample, action, issue, sourceIssueUpdatedAt, request.postDataJSON(), request.headers());
          auditEvents.push(receipt.auditEvent);
          cameraPurposeReceipt = { ...cameraPurposeReceipt, ...receipt };
        }
      }
      await route.fulfill({
        contentType: "application/json",
        body: JSON.stringify({
          stores,
          issues,
          evidence,
          auditEvents,
          fourLightSummary: summarizeLights(issues),
          count: issues.length,
          issue,
          ...cameraPurposeReceipt,
          idempotentReplay: false,
        }),
      });
      return;
    }

    await route.fallback();
  });

  return { readRequests, writeRequests, writeHeaders };
}

async function waitForWrite(
  api: Awaited<ReturnType<typeof mockStoreOpsApi>>,
  pathname: string,
) {
  await expect
    .poll(() => api.writeRequests.some((url) => url.pathname === pathname))
    .toBe(true);
}

function filterIssues(issues: StoreOpsIssue[], url: URL) {
  const light = url.searchParams.get("light");
  const lightStatus = url.searchParams.get("lightStatus");
  if (!light || !lightStatus) return issues;

  return issues.filter((issue) => {
    const store = stores.find((item) => item.id === issue.storeId);
    return store?.lights[light as keyof typeof store.lights] === lightStatus;
  });
}

function summarizeLights(issues: StoreOpsIssue[]) {
  return (["demand", "operations", "staffing", "margin"] as const).map(
    (dimension) => {
      const counts: Record<StoreLightStatus, number> = {
        green: 0,
        yellow: 0,
        red: 0,
      };
      const issueCounts: Record<StoreLightStatus, number> = {
        green: 0,
        yellow: 0,
        red: 0,
      };
      for (const store of stores) {
        const status = store.lights[dimension] as StoreLightStatus;
        counts[status] += 1;
        issueCounts[status] += issues.filter(
          (issue) => issue.storeId === store.id,
        ).length;
      }
      return {
        dimension,
        label: dimension[0].toUpperCase() + dimension.slice(1),
        counts,
        issueCounts,
      };
    },
  );
}
