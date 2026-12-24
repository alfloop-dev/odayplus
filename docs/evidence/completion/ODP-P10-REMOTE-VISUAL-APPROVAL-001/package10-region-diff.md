# Package 10 原稿與營運後台逐區差異表及 VDC-001～004 本機實測（ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-9）

## 1. 任務範圍、基準核對與非宣稱聲明

- **子卡**：`ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-9`（獨立開發文件交付，僅修改本檔案；未新增 Python 檔，未修改產品程式、測試、設定、收據或原卡）。
- **原卡與接回位置**：`ODP-P10-REMOTE-VISUAL-APPROVAL-001`（目前狀態維持 `blocked`；原候選 PR #2037 不動）。
- **分支與基準**：`task/ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-9`，已合併 `origin/dev` **`78bf602a86f0`**（merge commit `e7fe79313e4c`；含 `53c45e9411`，即 PR #2082）。本文件的 LOCAL 截圖與雜湊是在前一個基準 `1ac294001212`（merge commit `342580dbb7db`）擷取，各表欄名維持該版本；在新基準重驗的結果見下一項。更早的基準 `6d8607f9bb39` 到 `1ac294001212` 只改了 6 個 data platform／訂單回填檔案，沒有動到 `apps/web`、`apps/api` 或 `modules`，因此 §4、§5 標明 `6d8607f9bb39` 的實測仍適用。
- **新基準 `78bf602a86f0` 重驗（merge commit `e7fe79313e4c`）**：這段只多了 PR #2110（Intake 拒絕稽核），改到 `apps/api` 與 `modules`，沒有改 `apps/web`、`tests/visual`、`tests/e2e`。實跑結果與本文件既有結論一致：
  - 環境 A 的 18 格（6 條路由 × 3 寬度）：雜湊與 axe 全部與 §2.3 相同，溢位與無標籤按鈕皆為 0。
  - `/intake/:intakeId` 3 格（新合成案例，Web 改用 `npm run build` 後 `npm run start`）：穩定頁高 7324／5349／4806 與 axe 都與 §2.3 相同；換了案例，雜湊本來就不同。
  - VDC-001～004 的結果見 §5.1。退役端點仍回 HTTP 422；`network_listings.py` 的引用行號已改為新基準的行號。
- **重複工作預檢（已完成）**：
  - `origin/dev` 上 `docs/evidence/completion/ODP-P10-REMOTE-VISUAL-APPROVAL-001/package10-region-diff.md` 原先不存在（僅既有 `generated-visual-receipt.json` 與 `generated-visual-receipt.md`）。
  - 本卡僅交付此單一 `.md` 檔。
- **PR #2108 第二次退修（head `cf6bad35d0`）的修正位置**：
  0. **擷取方法（§2.3 腳本與穩定性表）**：移除「排除載入中再等 500ms」的判斷，改為比較 500ms 與約 10 秒後的整頁文字與頁高，相同才拍。7 條路由 × 3 寬度全部重拍。
  1. **`radar`／`listings`（§2.3、§3.5、§3.6）**：6 張重拍並重量 axe，雜湊、頁高、內容與 37／39 差異的歸因都已更正。
  2. **D-08（§3.5、§6）**：改為**已重現**，換成穩定畫面的重現步驟，並分寬度記錄。
  3. **六步流程（§3.5）**：以穩定畫面重新比對並補列與 Staging 的差異；Staging 六步「未確認」不再歸因於 503。
  4. **`govern` 決策按鈕（§2.3、§3.7）**：3 張重拍，三種寬度都顯示三顆按鈕；刪除前版的 fail-closed 結論。
  5. **D-15（§3.4、§6.1、§6.2）**：維持無法判定，移出已確認清單，改列待確認項。
  - **其他路由**：`/intake/:intakeId` 前版 3 張也拍得太早（右下照片區仍為「照片與更新歷程讀取中…」），已重拍（§2.3、§3.8）。`store` 前版內容已載入，但逾期文字每分鐘都變、雜湊無法重現，已固定時鐘重拍。`operator`、`growth` 共 6 格與前版雜湊相同。
  - **穩定畫面新發現**：D-16（步驟 1、2 的圓圈文字幾乎看不見）；D-09 其中一句英文可在 LOCAL 重現。
- **明確非宣稱**：
  - **未執行 `verify_automated`**，**未宣稱 F11、tier0、tier1 或 tier2 任何項目通過**。
  - **未連線 Staging 或正式環境**、未部署、未觸發任何 GitHub workflow。
  - 本機隔離環境擷取一律標示 **`LOCAL`**，**不能代替 Staging 驗收**。
  - 本文件與提交不含任何截圖、帳號密碼、token、cookie、邀請連結或個資；所有截圖、log 與暫存腳本僅存於 worker scratch 目錄。
  - 本卡未修改任何產品程式或測試。

---

## 2. 輸入雜湊核對、擷取環境與重產指令

### 2.1 Package 10 原稿基線（18 張截圖）

| 項目 | 值 |
|---|---|
| 原稿 HTML 路徑 | `docs_archive/00_source_zips/operator_console/r7-20260720-package-10/extracted/Oday Plus Operator Console.dc.html` |
| SHA-256（已實測核對） | `cc4e6ae97462bc99b1c2353c792cb3bec40d51a6c5efcfde165e5f47105e661d`（與任務要求完全相符） |
| 擷取方式 | 本機 Python HTTP server 唯讀提供該 `extracted/` 目錄；Headless Chromium 以 route fulfill 從本機 `node_modules` 供應 `react@18.3.1` / `react-dom@18.3.1` UMD（阻擋所有外部 CDN 請求），於 `390×900`、`1024×900`、`1440×900` 擷取。 |
| 原稿角色切換 | 依原稿 `this.ALLOW`（line 3018）：`ops` 僅含 `today`/`ops`/`govern`（2 個未授權 `限` 標記）；`mkt`（蔡欣妤）解鎖 `growth`（3 個 `限`）；`netmgr`（吳孟哲）解鎖 `network` 與 `#intake/IN-3003`（3 個 `限`）。 |
| 註記 | 原稿未設獨立 `tab=listings` 畫面（`物件雷達` 即為對應原稿畫面）；`Intake` overlay 為 `position: fixed`，故 `fullPage: true` 截圖下方會帶出底層 `物件雷達` 內容。 |

| 原稿截圖檔名（未入庫） | 寬度 | `scrollW / innerW` | 溢位 | TopNav 高度 | 導覽 `限` 數 | SHA-256 |
|---|---:|---:|---:|---:|---:|---|
| `proto_operator_390px.png` | 390 | `492 / 390` | `+102px` | `127px` | 2 | `65f17d45c738248f74eef00c7991353f80318a20d6b04734234f2bf68c990217` |
| `proto_store_390px.png` | 390 | `680 / 390` | `+290px` | `127px` | 2 | `4257441407134691ff3db63d38781b84a07e1d4b0cdbd3a1fb294c5513444bc7` |
| `proto_growth_390px.png` | 390 | `620 / 390` | `+230px` | `127px` | 3 | `89c980336ed098a763a3c001048928b470f63b5642a06d74188666db1afde711` |
| `proto_network-radar_390px.png` | 390 | `492 / 390` | `+102px` | `127px` | 3 | `425c70d9f21e289d1c2637edb8749a9cc6edbbd4c52299e700adbfc3baf7c97e` |
| `proto_govern_390px.png` | 390 | `586 / 390` | `+196px` | `127px` | 2 | `caf04363f4cb1418424bd18afcc79e5b7232e773cbb060c958e4e37a332dab6e` |
| `proto_intake-detail_390px.png` | 390 | `492 / 390` | `+102px` | `127px` | 3 | `1288db33fde71f8f8dd843d41702a3ccb52170aa00ea3e5f1cdb8edfaef749c6` |
| `proto_operator_1024px.png` | 1024 | `1024 / 1024` | `0px` | `91px` | 2 | `38a5c3e4f0f84a0cc0dcc6672e048e2478e98e7ac8ba93d6a67b8c7e8dfd0569` |
| `proto_store_1024px.png` | 1024 | `1024 / 1024` | `0px` | `91px` | 2 | `e1d99bca5a7f02473a822d3294caee82566776611e1e141eb0cf761dc3b3abe8` |
| `proto_growth_1024px.png` | 1024 | `1024 / 1024` | `0px` | `91px` | 3 | `e67166d07e3aeab9174aff1822a248ea771c635cd09251c0968b4db7cde93b31` |
| `proto_network-radar_1024px.png` | 1024 | `1024 / 1024` | `0px` | `91px` | 3 | `2914cf866ab2cc4b3dee27c16de7ecee7364ab38357e296ef8450a1dad6ec384` |
| `proto_govern_1024px.png` | 1024 | `1024 / 1024` | `0px` | `91px` | 2 | `2a4cb996e7775065798691dfa1fc24cfdcfc2b64669a92cd1a2b7480a8f354a9` |
| `proto_intake-detail_1024px.png` | 1024 | `1024 / 1024` | `0px` | `91px` | 3 | `263c7146ce62b156d15a2b3ddb2deefe33bfeb7ed0b8e00620eae47b829095b8` |
| `proto_operator_1440px.png` | 1440 | `1440 / 1440` | `0px` | `53px` | 2 | `ed46a57feec5bf7e071a02ddcc682ac712ed1f3c569d06916e4dd2a14df3b82c` |
| `proto_store_1440px.png` | 1440 | `1440 / 1440` | `0px` | `53px` | 2 | `83c4f834b970143e2e4c79405555851f47ee480e9dd155f1525e26bf966765a8` |
| `proto_growth_1440px.png` | 1440 | `1440 / 1440` | `0px` | `53px` | 3 | `6b3aea268055319b728d5b224d5ab0f5d356d49427f7b22c3b9d7b57a2249413` |
| `proto_network-radar_1440px.png` | 1440 | `1440 / 1440` | `0px` | `53px` | 3 | `27c2e28483e7609aa96b77d0aca6872f70f7bf39bbd364a86a34aeff99a8b292` |
| `proto_govern_1440px.png` | 1440 | `1440 / 1440` | `0px` | `53px` | 2 | `90d2cd0a7a9f3ad77ffe12c0b865161d4c98b91bc56b413687c511739033c0a2` |
| `proto_intake-detail_1440px.png` | 1440 | `1440 / 1440` | `0px` | `53px` | 3 | `0f0290035f70bdd0219a75cdca52574446b8e134f9a816f3df83983ddf3d6f38` |

**可直接重現之最小原稿擷取腳本**（於 repo 根目錄、`npm ci` 完成後存至 `$ORCH_SCRATCH_DIR/capture_prototype.mjs` 執行；不需新增 repo 檔案）：

```bash
.venv/bin/python -m http.server 18123 --bind 127.0.0.1 \
  --directory "docs_archive/00_source_zips/operator_console/r7-20260720-package-10/extracted" &
HTTP_PID=$!
trap 'kill $HTTP_PID 2>/dev/null || true' EXIT
PLAYWRIGHT_BROWSERS_PATH=/home/lupin/.cache/ms-playwright \
  PROTO_PORT=18123 PROTO_OUT_DIR="$ORCH_SCRATCH_DIR/proto-captures" \
  node "$ORCH_SCRATCH_DIR/capture_prototype.mjs"
```

```js
// $ORCH_SCRATCH_DIR/capture_prototype.mjs
import { createRequire } from "node:module";
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";

const require = createRequire(path.resolve(process.cwd(), "package.json"));
const { chromium } = require("@playwright/test");
const port = Number(process.env.PROTO_PORT ?? 18123);
const outDir = process.env.PROTO_OUT_DIR;
fs.mkdirSync(outDir, { recursive: true });
const reactJs = fs.readFileSync(path.resolve("node_modules/react/umd/react.production.min.js"));
const reactDomJs = fs.readFileSync(path.resolve("node_modules/react-dom/umd/react-dom.production.min.js"));
const baseUrl = `http://127.0.0.1:${port}/Oday%20Plus%20Operator%20Console.dc.html`;
const views = [
  { name: "operator", role: null, nav: null, hash: "" },
  { name: "store", role: null, nav: "門市營運", hash: "" },
  { name: "growth", role: "蔡欣妤", nav: "營收成長", hash: "" },
  { name: "network-radar", role: "吳孟哲", nav: "展店與店網", subTab: "物件雷達", hash: "" },
  { name: "govern", role: null, nav: "治理稽核", hash: "" },
  { name: "intake-detail", role: "吳孟哲", nav: "展店與店網", subTab: "物件雷達", hash: "#intake/IN-3003" },
];
const sha256 = (f) => crypto.createHash("sha256").update(fs.readFileSync(f)).digest("hex");
const browser = await chromium.launch({ headless: true });
try {
  for (const width of [390, 1024, 1440]) {
    for (const view of views) {
      const ctx = await browser.newContext({ viewport: { width, height: 900 } });
      const page = await ctx.newPage();
      await page.route("**/*", (route) => {
        const u = route.request().url();
        if (u.startsWith(`http://127.0.0.1:${port}/`) || u.startsWith("data:") || u.startsWith("blob:")) return route.continue();
        if (u.includes("react-dom") && u.endsWith(".js")) return route.fulfill({ status: 200, contentType: "application/javascript", body: reactDomJs });
        if (u.includes("/react@") && u.endsWith(".js")) return route.fulfill({ status: 200, contentType: "application/javascript", body: reactJs });
        return route.abort();
      });
      await page.goto(baseUrl, { waitUntil: "domcontentloaded" });
      await page.waitForSelector('[data-screen-label="Top Navigation"]', { timeout: 20000 });
      if (view.role) {
        await page.locator('[data-screen-label="Top Navigation"] button').filter({ hasText: /林承翰|營運主管/ }).first().click();
        await page.waitForSelector('[data-screen-label="Role Switch Menu"]', { timeout: 5000 });
        await page.locator('[data-screen-label="Role Switch Menu"] button').filter({ hasText: view.role }).first().click();
        await page.waitForTimeout(200);
      }
      if (view.nav) { await page.locator('[data-screen-label="Top Navigation"] button').filter({ hasText: view.nav }).first().click(); await page.waitForTimeout(250); }
      if (view.subTab) { await page.locator("button").filter({ hasText: view.subTab }).first().click(); await page.waitForTimeout(250); }
      if (view.hash) {
        await page.evaluate((h) => { window.location.hash = h; }, view.hash);
        await page.waitForSelector('[data-screen-label="Intake 收件處理詳情頁"]', { timeout: 5000 });
        await page.waitForTimeout(250);
      }
      const outPath = path.join(outDir, `proto_${view.name}_${width}px.png`);
      await page.screenshot({ path: outPath, fullPage: true });
      const info = await page.evaluate(() => ({
        scrollW: document.documentElement.scrollWidth, innerW: window.innerWidth,
        topNavHeight: Math.round(document.querySelector('[data-screen-label="Top Navigation"]')?.getBoundingClientRect().height ?? 0),
        lockedBadges: [...document.querySelectorAll('[data-screen-label="Top Navigation"] span')].filter((el) => el.textContent?.trim() === "限").length,
      }));
      console.log(JSON.stringify({ fileName: path.basename(outPath), sha256: sha256(outPath), ...info }));
      await ctx.close();
    }
  }
} finally { await browser.close(); }
```

### 2.2 Staging 唯讀截圖（Staging #1432，期望 SHA `c5ace8df081bad585bdd837aecd5b87a5a8dd274`）

- **目錄**：`/home/lupin/odayplus/.odp_data/release/full-uat-current-dev-20261203/dec20-vm-chromium-visual-and-uat/staging-p10-business/`
- **唯讀驗證**：本次作業前後皆以 `sha256sum` 核對全數 21 檔，與 [`generated-visual-receipt.md`](generated-visual-receipt.md) 第 6 節完全一致（**0 mismatch**，前後 `diff -u` 為空）。
- **重要環境事實**：
  - `release_identity` HTTP **504**（`WEB_API_UPSTREAM_TIMEOUT`），故 `api_release_sha: null`、`web_release_sha: null`（實際部署版本未經讀回確認）。
  - `bootstrap_check` HTTP 200，`allowedWorkspaces: ["today", "store", "growth", "network", "govern"]`（非平台管理員營運角色 `stg-p10-ops-tqckx0`）。
  - `network-radar` 與 `network-listings` 共 6 個 slot（390/1024/1440）皆受 `/api/v1/operator/network-scoring` **HTTP 503** 影響，**不得判為相符**。
  - `/intake/:intakeId` 因 `discovered_intake_case.links` 為空，**Staging 缺件（0 張截圖）**。

### 2.3 LOCAL 本機隔離截圖（`origin/dev` `1ac294001212`，一律標示 **`LOCAL`**）

#### 環境啟動指令（補齊 `playwright.config.ts:56-68` 全部 10 個環境變數）

- **環境 A（6 條 `/operator*` 路由）**：
  ```bash
  # 終端 1：隔離 API（loopback）
  MLFLOW_DISABLE_AGENT_HINT=1 .venv/bin/python -m uvicorn apps.api.oday_api.main:app --host 127.0.0.1 --port 18099

  # 終端 2：隔離 Web（含全部 5 個 ODP_* 與 5 個 NEXT_PUBLIC_* 變數，缺 NEXT_PUBLIC_* 會顯示「登入已過期」）
  ODP_API_BASE_URL=http://127.0.0.1:18099 \
  ODP_DATA_BINDING_MODE=fixture \
  ODP_DEPLOY_ENV=e2e \
  ODP_E2E_MODE=true \
  ODP_PRODUCT_MODE=poc \
  NEXT_PUBLIC_API_URL=http://127.0.0.1:18099 \
  NEXT_PUBLIC_ODP_DATA_BINDING_MODE=fixture \
  NEXT_PUBLIC_ODP_DEPLOY_ENV=e2e \
  NEXT_PUBLIC_ODP_E2E_MODE=true \
  NEXT_PUBLIC_ODP_PRODUCT_MODE=poc \
  npm run dev --workspace=@oday-plus/web -- -p 13100
  ```
- **環境 B（`/intake/:intakeId` 與 retained PG 測試）**：
  ```bash
  # 終端 1：暫存 PostGIS（密碼僅存暫存檔，不寫入 repo）
  docker run -d --rm --name odp-p10-dev9-pg \
    -e POSTGRES_USER=postgres -e POSTGRES_PASSWORD="<LOCAL_EPHEMERAL_PG_PASS>" \
    -e POSTGRES_DB=odp_score_browser_dev9 \
    -p 127.0.0.1:15432:5432 postgis/postgis:16-3.5

  # 初始化 DB
  .venv/bin/python -c 'from tests.support.intake_score_synthetic import prepare_database; prepare_database("postgresql://postgres:<LOCAL_EPHEMERAL_PG_PASS>@127.0.0.1:15432/odp_score_browser_dev9")'

  # 終端 2：合成 PostgreSQL 瀏覽器 API（需 ODP_PRODUCT_MODE=poc 與 >=32 字元 control key）
  ODP_SCORE_BROWSER_DATABASE_URL="postgresql://postgres:<LOCAL_EPHEMERAL_PG_PASS>@127.0.0.1:15432/odp_score_browser_dev9" \
  ODP_SCORE_BROWSER_MODE=isolated-synthetic \
  ODP_SCORE_BROWSER_CONTROL_KEY="<LOCAL_EPHEMERAL_CTRL_KEY>" \
  ODP_PRODUCT_MODE=poc ODP_PERSISTENCE=postgresql MLFLOW_DISABLE_AGENT_HINT=1 \
  .venv/bin/python -m uvicorn tests.support.intake_score_browser_server:app --host 127.0.0.1 --port 38299

  # 終端 3：Web（本輪截圖同樣用 npm run dev；同環境 A 全部 10 個變數，API URL 改指向 127.0.0.1:38299，port 38300；
  # 執行 retained/VDC-002 Playwright 測試建議比照 .github/workflows/ci.yml:2045-2055 先 npm run build 再 npm run start 以避免 next dev StrictMode 逾時）
  ```

#### 實送 HTTP Headers 與角色工作區授權揭露（關鍵更正）

依 `apps/web/features/operator/operatorSecurityHeaders.ts:17-42` 實送非平台管理員之單一／窄化角色標頭（**不再混送 5 個角色**）：

| 路由 | `x-operator-role` | 實送 `x-roles` | 伺服器 `shell.py:99-110` 實際開放工作區 | 實際鎖定（`aria-disabled="true"`）頁籤 | 是否有 `限` 標記 |
|---|---|---|---|---|---|
| `/operator`, `?ws=store`, `?ws=govern` | `ops-lead` | `operations_manager` | `today`, `store`, `growth`, `govern` | `network`（1 格） | **無（0）** |
| `?ws=growth` | `marketing-manager` | `marketing_manager` | `today`, `store`, `growth`, `govern` | `network`（1 格） | **無（0）** |
| `?ws=network&tab=radar`, `?ws=network&tab=listings` | `expansion-manager` | `expansion_user,site_reviewer` | 全部 5 格 | 無（0 格） | **無（0）** |
| `/intake/:intakeId` | `expansion-manager` | `expansion_user,site_reviewer` | 全部 5 格 | 無（0 格） | **無（0）** |

> **揭露與差異說明**：
> - 前版 PR #2108 初稿（`bdaaf979b1`）宣稱 `ops-lead` 僅開放 `["today", "store", "govern"]`（對齊 `apps/web/features/operator/navigation.tsx:70` 與原稿 `ALLOW.ops`），但當時擷取腳本實送了 5 個角色導致 5 個頁籤全未鎖定。
> - 本次改送正確的單一角色 `x-roles: operations_manager` 後，**仍出現 4 格開放（`today`/`store`/`growth`/`govern`）、僅 `network` 鎖定**，原因是後端 `apps/api/app/routes/operator_modules/shell.py:99-110` 依 `can_read("operator_console")` 一次開放所有非 `network` 工作區，而前端以伺服器回傳的 `allowedWorkspaces` 覆寫 persona 目錄（`navigation.tsx` 僅作為 label）。且無論哪一角色，**鎖定頁籤都缺少原稿的 `限` 標記**（見 §3.1 與 D-13）。

#### LOCAL 21 張截圖雜湊與每格 axe 結果（全數 `overflow=0`、`unlabeledButtons=0`、「未確認」0 處）

| LOCAL 截圖檔名（未入庫） | 角色 | `h1` | axe 違規（`id:nodes`） | SHA-256 |
|---|---|---|---|---|
| `local_operator_390px.png` | `ops-lead` | `早安，林承翰 — 營運主管` | `color-contrast:27`、`region:2` | `942d17f4ee7e85ca4efa2159f36d1c26cc5e429226dad6fe70ed1794562813cd` |
| `local_operator_1024px.png` | `ops-lead` | `早安，林承翰 — 營運主管` | `color-contrast:28`、`region:2` | `ff591d828a1ebb8a9f434ba3e7e664e512a54b58aac23364f866fae7ffc09319` |
| `local_operator_1440px.png` | `ops-lead` | `早安，林承翰 — 營運主管` | `color-contrast:28`、`region:2` | `a2a499e049f78a28a46bddb8e714ea373d682541f7d60df204440cdc8359e12e` |
| `local_store_390px.png` | `ops-lead` | `門市營運` | `aria-prohibited-attr:4`、`color-contrast:29`、`region:2`、`scrollable-region-focusable:1` | `d18c11c3d62fd0da8c1f77ed41fc44fe310bcda8dfccb26601f52ee013e38b99` |
| `local_store_1024px.png` | `ops-lead` | `門市營運` | `aria-prohibited-attr:4`、`color-contrast:34`、`region:2` | `d186d3126721555c74c19e7b681b8f30747f86b3c517e5ab62ca2499fb493144` |
| `local_store_1440px.png` | `ops-lead` | `門市營運` | `aria-prohibited-attr:4`、`color-contrast:34`、`region:2` | `0e554759b6f76758ffe67f84a491b081f9e69f1206f11bfa64969483facc7b8c` |
| `local_growth_marketing-manager_390px.png` | `marketing-manager` | 無 | `aria-allowed-attr:5`、`color-contrast:22`、`page-has-heading-one:1`、`region:2` | `31dd3c046925f2933e032f2028ea95f79008b2d6a9f94f8147ca0b7775ac9c8d` |
| `local_growth_marketing-manager_1024px.png` | `marketing-manager` | 無 | `aria-allowed-attr:5`、`color-contrast:23`、`page-has-heading-one:1`、`region:2` | `c3152d41cf385fabd878a67e107be79ed2879689d1da6d1b20964a44a6d13381` |
| `local_growth_marketing-manager_1440px.png` | `marketing-manager` | 無 | `aria-allowed-attr:5`、`color-contrast:23`、`page-has-heading-one:1`、`region:2` | `c53a5e9b6de89c53d175fee4adcccbb2c9706b7ee635741844c21e7d1a5e32c3` |
| `local_network-radar_expansion-manager_390px.png` | `expansion-manager` | 無 | `color-contrast:30`、`page-has-heading-one:1`、`region:2` | `00df9b045a5d273e2dd418681e776073d41d7a1ef03e40db427fa9489b83e64c` |
| `local_network-radar_expansion-manager_1024px.png` | `expansion-manager` | 無 | `color-contrast:36`、`page-has-heading-one:1`、`region:2` | `329bd7657beca1dc5c18f059b7ec6007944545d32d81780d4793c767e366d0f7` |
| `local_network-radar_expansion-manager_1440px.png` | `expansion-manager` | 無 | `color-contrast:37`、`page-has-heading-one:1`、`region:2` | `fa54a5d9c38abdc5c513dffbc79448925e79cf1c281905ad90da9689d8601b96` |
| `local_network-listings_expansion-manager_390px.png` | `expansion-manager` | 無 | `color-contrast:30`、`page-has-heading-one:1`、`region:2` | `00df9b045a5d273e2dd418681e776073d41d7a1ef03e40db427fa9489b83e64c` |
| `local_network-listings_expansion-manager_1024px.png` | `expansion-manager` | 無 | `color-contrast:36`、`page-has-heading-one:1`、`region:2` | `329bd7657beca1dc5c18f059b7ec6007944545d32d81780d4793c767e366d0f7` |
| `local_network-listings_expansion-manager_1440px.png` | `expansion-manager` | 無 | `color-contrast:37`、`page-has-heading-one:1`、`region:2` | `fa54a5d9c38abdc5c513dffbc79448925e79cf1c281905ad90da9689d8601b96` |
| `local_govern_390px.png` | `ops-lead` | `治理稽核` | `color-contrast:13`、`heading-order:1`、`region:2` | `2196028c60ca6212746196f27c7595ee7107a8d6c6fc042c6b67d485a27d6596` |
| `local_govern_1024px.png` | `ops-lead` | `治理稽核` | `color-contrast:13`、`heading-order:1`、`region:2` | `1059c6f9428ceea04adcefb12008e96945dbf44c953167ba71357a3f1983a9f2` |
| `local_govern_1440px.png` | `ops-lead` | `治理稽核` | `color-contrast:13`、`heading-order:1`、`region:2` | `e139f9bfcd0aa1bdea5cb16eee18698f00b1ceb86a85882116d508e818fce3e3` |
| `local_intake-detail_390px.png` | `expansion-manager` | 無 | 詳情對話框範圍：**0**；整頁：`color-contrast:18`、`page-has-heading-one:1`、`region:2` | `00695bb29be56270157946dce3ce0d1b80e756d9f7c49b36917e099529f3502c` |
| `local_intake-detail_1024px.png` | `expansion-manager` | 無 | 詳情對話框範圍：**0**；整頁：`color-contrast:19`、`page-has-heading-one:1`、`region:2` | `84a90165cfeb0d2c09bd5c31614ac73ee0acb69276e93f086c6deb59f2389597` |
| `local_intake-detail_1440px.png` | `expansion-manager` | 無 | 詳情對話框範圍：**0**；整頁：`color-contrast:19`、`page-has-heading-one:1`、`region:2` | `3e0676c527996d8164084541c2b4a64d6cf7353b9935d7022b4fe7e0c63b0dcd` |

#### 每格穩定性比對（同一次執行的輸出）

| 截圖 | 500ms 頁高 | 約 10 秒頁高 | 兩點比對 | 約 20 秒頁高 | 結果 |
|---|---:|---:|---|---:|---|
| `operator` 390 | 2729 | 2729 | 文字與頁高相同 | — | 第 1、2 點相同，穩定 |
| `operator` 1024 | 1309 | 1309 | 文字與頁高相同 | — | 第 1、2 點相同，穩定 |
| `operator` 1440 | 1288 | 1288 | 文字與頁高相同 | — | 第 1、2 點相同，穩定 |
| `store` 390 | 4399 | 4498 | 文字與頁高都不同 | 4498 | 第 2、3 點相同，穩定 |
| `store` 1024 | 3218 | 3378 | 文字與頁高都不同 | 3378 | 第 2、3 點相同，穩定 |
| `store` 1440 | 2068 | 2068 | 頁高相同、文字不同 | 2068 | 第 2、3 點相同，穩定 |
| `growth` 390 | 3110 | 3110 | 頁高相同、文字不同 | 3110 | 第 2、3 點相同，穩定 |
| `growth` 1024 | 1302 | 1302 | 頁高相同、文字不同 | 1302 | 第 2、3 點相同，穩定 |
| `growth` 1440 | 1193 | 1193 | 頁高相同、文字不同 | 1193 | 第 2、3 點相同，穩定 |
| `network-radar` 390 | 3956 | 3956 | 文字與頁高相同 | — | 第 1、2 點相同，穩定 |
| `network-radar` 1024 | 2159 | 2159 | 文字與頁高相同 | — | 第 1、2 點相同，穩定 |
| `network-radar` 1440 | 1704 | 1704 | 文字與頁高相同 | — | 第 1、2 點相同，穩定 |
| `network-listings` 390 | 3956 | 3956 | 文字與頁高相同 | — | 第 1、2 點相同，穩定 |
| `network-listings` 1024 | 2159 | 2159 | 文字與頁高相同 | — | 第 1、2 點相同，穩定 |
| `network-listings` 1440 | 1704 | 1704 | 文字與頁高相同 | — | 第 1、2 點相同，穩定 |
| `govern` 390 | 1187 | 1286 | 文字與頁高都不同 | 1286 | 第 2、3 點相同，穩定 |
| `govern` 1024 | 900 | 900 | 頁高相同、文字不同 | 900 | 第 2、3 點相同，穩定 |
| `govern` 1440 | 900 | 900 | 頁高相同、文字不同 | 900 | 第 2、3 點相同，穩定 |
| `intake-detail` 390 | 7196 | 7324 | 文字與頁高都不同 | 7324 | 第 2、3 點相同，穩定 |
| `intake-detail` 1024 | 5203 | 5349 | 文字與頁高都不同 | 5349 | 第 2、3 點相同，穩定 |
| `intake-detail` 1440 | 4625 | 4806 | 文字與頁高都不同 | 4806 | 第 2、3 點相同，穩定 |

- **第一點不同很常見**：500ms 時的畫面不能當成載入完成。同一格在不同次執行中，第一點的頁高也可能不同（例如 `radar` 1440 曾量到 1523），但穩定值每次相同。
- **與審查者量測相符**：`radar`／`listings` 1440 頁高 1704、1024 頁高 2159、「未確認」0 處，為本輪獨立量得。
- **擷取前必須先熱機**：穩定判斷擋不住 API 逾時。在 `78bf602a86f0` 第一次重跑時，伺服器剛啟動、同機又在跑其他測試，18 格有 13 格與本表不同；`radar`／`listings` 的文字內出現「連線逾時 — 後端未在時限內回應」，但連續兩點相同，腳本仍判為穩定。該輪不採用；伺服器熱機後單獨重跑，18 格全部相同。重跑時請先各開一次六條路由，並檢查輸出的 `.txt` 沒有「連線逾時」，再採用雜湊。
- **重現性**：從本文件抽出腳本，在兩個全新空目錄各跑一次環境 A，18 格雜湊與 axe 全部相同（兩次之間只加了一個輸出欄位與並行數）。環境 B 以同一合成案例重拍一次，3 格雜湊也相同。
- **雜湊的適用限制**：
  - `store`：逾期文字由瀏覽器時鐘逐分鐘計算（`storeOpsViewModel.ts:517`），腳本只在這條路由把時鐘固定為 `2026-12-24T22:00:00Z`。
  - `/intake/:intakeId`：每個新案例的 UUID 與送件時間都不同，換案例或換資料庫後雜湊必然不同，請比對頁高、結構與 axe。
  - `govern` 1440：web 重啟前後曾出現最大 6／255 的字緣色差（文字與頁高相同），雜湊因此不同。
- **更正 37／39 的歸因**：前版 `listings` 1440 記 39、`radar` 1440 記 37，並歸因於 `next dev` 指示標，這是錯的。前版先拍圖、後量 axe，而畫面當時仍在載入。本輪扣住 `network-scoring` 回應，量到回應前為 390 `34`／1024 `40`／1440 `41`，回應後為 `30`／`36`／`37`，指示標在兩個時點都在。穩定後兩條路由筆數相同。（沒有重現到剛好 39 的那個中間時點。）
- **退役端點實測**：`POST /api/v1/operator/network-listings/intake/submit` 在 `78bf602a86f0` 仍回傳 **HTTP 422** `LEGACY_URL_CREATE_RETIRED: use POST /api/v1/canonical-intakes with an explicit reason and scope`（`modules/opsboard/application/network_listings.py:2765`）。
- **未登入 cookie session 註記**：環境 A/B 在 `fixture/e2e` 模式下背景檢查 `GET /auth/session` 會回 HTTP 401（無任何 `network-scoring` 503）。

#### 可直接重現之最小 LOCAL 擷取腳本（內嵌，不新增 repo 檔案；取代前版兩支腳本）

穩定判斷：內容條件成立後 500ms 取第一點，再隔約 10 秒取第二點，整頁文字與頁高都相同才拍圖。不同就每 10 秒再取一點，直到連續兩點相同；12 點仍不穩定即失敗，不拍圖。`radar` 與 `listings` 另須先等 `network-scoring` 回 200，且標題列的「示範資料」標籤與「關聯資料尚未完成讀取」都消失。

```bash
# 於 repo 根目錄執行；從本文件抽出腳本，放進全新的空目錄
RUN_DIR="$(mktemp -d "$ORCH_SCRATCH_DIR/clean-XXXX")"
awk '/^\/\/ \$ORCH_SCRATCH_DIR\/capture_local\.mjs/{p=1} /^```/{p=0} p' \
  docs/evidence/completion/ODP-P10-REMOTE-VISUAL-APPROVAL-001/package10-region-diff.md > "$RUN_DIR/capture_local.mjs"
LOCAL_ENV=A LOCAL_WEB_URL=http://127.0.0.1:13100 LOCAL_OUT_DIR="$RUN_DIR/a" node "$RUN_DIR/capture_local.mjs"
```

```js
// $ORCH_SCRATCH_DIR/capture_local.mjs（於 repo 根目錄執行）
//   環境 A：LOCAL_ENV=A LOCAL_WEB_URL=http://127.0.0.1:13100 LOCAL_OUT_DIR=<空目錄> node capture_local.mjs
//   環境 B：LOCAL_ENV=B LOCAL_WEB_URL=http://127.0.0.1:38300 LOCAL_API_URL=http://127.0.0.1:38299 \
//           ODP_SCORE_BROWSER_CONTROL_KEY=<LOCAL_EPHEMERAL_CTRL_KEY> LOCAL_OUT_DIR=<空目錄> node capture_local.mjs
import { createRequire } from "node:module";
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";

const require = createRequire(path.resolve(process.cwd(), "package.json"));
const { chromium } = require("@playwright/test");
const AxeBuilder = require("@axe-core/playwright").default;
const env = process.env.LOCAL_ENV ?? "A";
const webUrl = process.env.LOCAL_WEB_URL;
const outDir = process.env.LOCAL_OUT_DIR;
fs.mkdirSync(outDir, { recursive: true });
const sha = (data) => crypto.createHash("sha256").update(data).digest("hex");
const EXPANSION = { "x-operator-role": "expansion-manager", "x-roles": "expansion_user,site_reviewer" };
const OPS = { "x-subject-id": "local-visual-ops-lead", "x-tenant-id": "tenant-a", "x-operator-role": "ops-lead", "x-roles": "operations_manager" };
const MKT = { "x-subject-id": "local-visual-mkt", "x-tenant-id": "tenant-a", "x-operator-role": "marketing-manager", "x-roles": "marketing_manager" };
const EXP = { "x-subject-id": "local-visual-exp", "x-tenant-id": "tenant-a", ...EXPANSION };
const inbox = '[data-testid="network-panel-listings"] [data-testid="intake-search-input"]';

// 門市逾期文字由瀏覽器時鐘逐分鐘計算（storeOpsViewModel.ts:517），只在該路由固定時鐘，雜湊才可重現。
const routes = env === "A" ? [
  { prefix: "local_operator", headers: OPS, url: "/operator", mustAny: ["今天最需要處理"], forbidden: ["目前沒有可顯示的 KPI 資料"] },
  { prefix: "local_store", headers: OPS, url: "/operator?ws=store", clock: "2026-12-24T22:00:00Z", mustAny: ["主要異常來源", "ACTION RAIL"] },
  { prefix: "local_growth_marketing-manager", headers: MKT, url: "/operator?ws=growth", ready: '[data-testid="growth-item-table"]', mustAny: ["新增 Growth Action"] },
  { prefix: "local_network-radar_expansion-manager", headers: EXP, url: "/operator?ws=network&tab=radar", ready: inbox, network: true },
  { prefix: "local_network-listings_expansion-manager", headers: EXP, url: "/operator?ws=network&tab=listings", ready: inbox, network: true },
  { prefix: "local_govern", headers: OPS, url: "/operator?ws=govern", mustAny: ["核准中心"] },
] : [await intakeRoute()];

// 合成案例每次都有新的 UUID 與送件時間；指定 LOCAL_SCENARIO_FILE 可對同一案例重拍並比對雜湊。
async function intakeRoute() {
  const saved = process.env.LOCAL_SCENARIO_FILE;
  if (saved) return intakeView(JSON.parse(fs.readFileSync(saved, "utf8")));
  const res = await fetch(`${process.env.LOCAL_API_URL}/_synthetic/scenarios`, {
    method: "POST",
    headers: { "content-type": "application/json", "x-synthetic-control": process.env.ODP_SCORE_BROWSER_CONTROL_KEY },
    body: JSON.stringify({ retained_history: "possible-match" }),
  });
  if (!res.ok) throw new Error(`scenario HTTP ${res.status}`);
  const { proposer_id, tenant_id, intake_id } = await res.json();
  fs.writeFileSync(path.join(outDir, "scenario.json"), JSON.stringify({ proposer_id, tenant_id, intake_id }));
  return intakeView({ proposer_id, tenant_id, intake_id });
}
function intakeView(s) {
  return { prefix: "local_intake-detail", headers: { "x-subject-id": s.proposer_id, "x-tenant-id": s.tenant_id, ...EXPANSION },
    url: `/intake/${s.intake_id}?ws=network&tab=radar`, ready: '[data-testid="intake-submission-summary"]', scope: '[data-testid="intake-detail-dialog"]' };
}

const sample = (page) => page.evaluate(() => ({ text: document.body.innerText, height: document.documentElement.scrollHeight }));
const same = (a, b) => a.text === b.text && a.height === b.height;

// 穩定判斷：內容條件成立後 500ms 取第一點，再隔約 10 秒取第二點；整頁文字與頁高都相同才算穩定。
// 不同就每 10 秒再取一點，直到連續兩點相同；12 點仍不穩定即失敗，不拍圖。
async function settle(page) {
  await page.waitForTimeout(500);
  const points = [await sample(page)];
  while (points.length < 12) {
    await page.waitForTimeout(points.length === 1 ? 9500 : 10000);
    points.push(await sample(page));
    if (same(points.at(-1), points.at(-2))) return points;
  }
  throw new Error(`not stable: ${points.map((p) => p.height).join(",")}`);
}

const browser = await chromium.launch({ headless: true });
try {
  // 每格各用獨立 context；最多 9 格並行，每格仍各自等滿兩個時點。
  const cells = routes.flatMap((r) => [390, 1024, 1440].map((width) => ({ r, width })));
  await Promise.all(Array.from({ length: Math.min(9, cells.length) }, async () => {
    for (let cell = cells.shift(); cell; cell = cells.shift()) await capture(cell);
  }));
} finally { await browser.close(); }

async function capture({ r, width }) {
    const ctx = await browser.newContext({ viewport: { width, height: 900 }, extraHTTPHeaders: r.headers });
    const page = await ctx.newPage();
    if (r.clock) await page.clock.setFixedTime(new Date(r.clock));
    const scoring = [];
    page.on("response", (res) => { if (new URL(res.url()).pathname === "/api/v1/operator/network-scoring") scoring.push(res.status()); });
    await page.addInitScript((h) => {
      sessionStorage.setItem("oday.operator.role", h["x-operator-role"]);
      sessionStorage.setItem("oday.operator.subject", h["x-subject-id"]);
      sessionStorage.setItem("oday.operator.tenant", h["x-tenant-id"]);
    }, r.headers);
    const scoringOk = r.network ? page.waitForResponse((res) => new URL(res.url()).pathname === "/api/v1/operator/network-scoring" && res.status() === 200, { timeout: 90000 }) : null;
    await page.goto(`${webUrl}${r.url}`, { waitUntil: "domcontentloaded", timeout: 90000 });
    await page.waitForSelector("header nav", { timeout: 60000 });
    if (r.ready) await page.waitForSelector(r.ready, { timeout: 60000 });
    if (scoringOk) await scoringOk;
    await page.waitForFunction(({ forbidden, mustAny, network }) => {
      const t = document.body.innerText;
      if (["登入已過期", "載入中", "讀取中", ...forbidden].some((bad) => t.includes(bad))) return false;
      if (mustAny.length && !mustAny.some((ok) => t.includes(ok))) return false;
      if (!network) return true;
      // 頁首橫幅固定含「本機示範資料」，故只檢查 Network 標題列的「示範資料」標籤。
      const chip = [...document.querySelectorAll('[data-testid="network-header"] span')].some((el) => el.textContent.trim() === "示範資料");
      return !chip && !t.includes("關聯資料尚未完成讀取");
    }, { forbidden: r.forbidden ?? [], mustAny: r.mustAny ?? [], network: Boolean(r.network) }, { timeout: 90000 });
    const points = await settle(page);
    const file = `${r.prefix}_${width}px.png`;
    await page.screenshot({ path: path.join(outDir, file), fullPage: true });
    const axe = async (b) => (await b.analyze()).violations.map((v) => `${v.id}:${v.nodes.length}`);
    const full = await axe(new AxeBuilder({ page }));
    const scoped = r.scope ? await axe(new AxeBuilder({ page }).include(r.scope)) : undefined;
    const dom = await page.evaluate(() => ({
      h1: document.querySelector("h1")?.textContent?.trim() ?? null,
      overflow: document.documentElement.scrollWidth - window.innerWidth,
      unlabeled: [...document.querySelectorAll('button, [role="button"]')].filter((el) => !(el.getAttribute("aria-label") || el.getAttribute("aria-labelledby") || el.getAttribute("title") || el.textContent?.trim())).length,
      unconfirmed: (document.body.innerText.match(/未確認/g) ?? []).length,
      steps: [...document.querySelectorAll('[data-testid^="network-step-"]')].map((el) => {
        const mark = el.querySelector('[aria-hidden="true"]');
        const css = getComputedStyle(mark);
        return `${mark.textContent.trim()}|${el.dataset.state}|${mark.nextElementSibling.nextElementSibling.textContent.trim()}|${css.color} on ${css.backgroundColor}`;
      }),
      badges: [...document.querySelectorAll('[aria-label="Listing sources"] article')].map((el) => {
        const badge = el.querySelector("strong + span");
        return `${el.querySelector("strong").textContent}|${badge.textContent.trim()}|${Math.round(badge.getBoundingClientRect().height)}px`;
      }),
      decisions: [...document.querySelectorAll("button")].map((el) => el.textContent.trim()).filter((t) => ["核准", "退回修改", "駁回"].includes(t)),
    }));
    const after = await sample(page);
    fs.writeFileSync(path.join(outDir, file.replace(".png", ".txt")), points.at(-1).text);
    console.log(JSON.stringify({ file, sha256: sha(fs.readFileSync(path.join(outDir, file))), heights: points.map((p) => p.height),
      textSha: points.map((p) => sha(p.text).slice(0, 8)), firstPairSame: same(points[0], points[1]),
      textSameAfterShot: after.text === points.at(-1).text, scoring, ...dom, axe: full, scoped }));
    await ctx.close();
}
```

---

## 3. 逐區差異總表（7 條 `REQUIRED_VISUAL_ROUTES` × 3 寬度 × 7 區塊）

> **分類詞彙（嚴格四類）**：`產品缺陷`、`已核准的設計變更`（須附來源文件或 PR，查無依據改列`無法判定`）、`資料不同`、`無法判定`。
> **來源隔離原則**：每一列皆嚴格分開 **Staging（`c5ace8df`，實際 `release-identity` 504 未讀回）** 與 **LOCAL（`1ac294001212` 本機隔離建置）** 兩欄與其 SHA-256，不混為同一結論。凡 390 / 1024 / 1440 結果不同者皆**分列呈現**。

### 3.1 共通頂部導覽與橫幅（所有路由皆適用）

| 寬度 | 區塊 | 原稿（`cc4e6ae9`） | Staging（`c5ace8df`）差異與分類 | LOCAL（`1ac294001212`）差異與分類 | 判定依據 |
|---|---|---|---|---|---|
| 1440 | 導覽列（動作區） | 53px 單列：`POC DEMO · R7`、搜尋框（無 `⌘K`）、`通知 4`、`待核准 4`（無 `任務中心`）、角色選單、獨立 `登出` | `STAGING` badge、`⌘K`、`任務中心 2`、登出收進角色選單。分類：環境 badge／登出收納為 `已核准的設計變更`；新增 `任務中心` 為 `無法判定` | `E2E` badge、`⌘K`、`任務中心 6`（ops-lead）、登出收進角色選單；53px 單列。分類：環境 badge／登出收納為 `已核准的設計變更`；新增 `任務中心` 為 `無法判定` | PR #1432（`aa3705ec5a` / `f75cf5fafe`）；未查獲 `任務中心` 單獨核准文件 |
| 1024 | 導覽列（換行） | 91px 兩列換行；`0px` 溢位 | brand+nav 同列、actions 折行（`0px` 溢位）。分類：`已核准的設計變更` | brand+nav 同列、actions 折行（`0px` 溢位）。分類：`已核准的設計變更` | PR #1432（`operator.module.css:2362-2383`） |
| 390 | 導覽列（捲動與裁切） | `127px` 高；整頁寬 `492–680px`（`+102～+290px` 溢位） | 整頁 `0px` 溢位；第 5 頁籤 `治理稽核 GOVERN` 於 `scrollLeft=0` 被右緣裁切（顯示 `治理 / GOVE`）。分類：`已核准的設計變更`（建議加捲動提示） | 整頁 `0px` 溢位；`nav` 內寬 `366px`／內容 `404px`，Tab 4 `[339.6, 415.6]`（右緣裁切 `37.6px`）；聚焦後 `scrollLeft=38`（`visibleAfterFocus=true`）。分類：`已核准的設計變更` | PR #1432（`operator.module.css:2376-2381`）與 `OperatorConsole.tsx:1435-1445` |
| 全寬度 | 導覽列（未授權 `限` 標記） | 未授權頁籤顯示 **`限`** 外框小標記（`Oday Plus Operator Console.dc.html:47`；`ops` 2 個、`mkt`/`netmgr` 3 個） | Staging `stg-p10-ops-tqckx0` 開放全部 5 格，故無鎖定頁籤可比對。分類：`無法判定` | 即使送單一角色 `x-roles: operations_manager`（`network` 實際 `aria-disabled="true"`），**0 個 `限` 標記**（僅淡化樣式＋`title`）。分類：**`產品缺陷`**（D-13；未查獲移除 `限` 之核准文件） | `Oday Plus Operator Console.dc.html:47`、`OperatorConsole.tsx:1420-1452`、`operator.module.css:194-205` |
| 全寬度 | 導覽列（角色授權不一致） | `ops` 僅開放 `today/ops/govern` | 帳號 `stg-p10-ops-tqckx0` 開放 5 格（帳號實際授權不同）。分類：`資料不同` | `ops-lead`（`x-roles: operations_manager`）實際開放 `today/store/growth/govern`（4 格，僅鎖 `network`），與 `navigation.tsx:70`（`["today","store","govern"]`）及原稿不一致；`expansion-manager` 開放 5 格。分類：**`無法判定`**（`shell.py:99-110` 依 `can_read("operator_console")` 開放，與 persona catalog 不同步） | `apps/api/app/routes/operator_modules/shell.py:99-110`、`apps/web/features/operator/navigation.tsx:70` |
| 全寬度 | 橫幅／地標 | 黃底 `POC Demo` 橫幅 + `重設示範資料`（原稿無 landmark） | 綠點 `Live API 目前顯示的是經驗證的正式營運資料。` + `重設視角`。分類：文案為 `資料不同`；landmark 未掃描為 `無法判定` | `Local fixture mode`（環境 A）／`開發／驗收 API 資料`（環境 B）；`.pocBanner` 位於 `<header>` 與 `<main>` 之外，觸發 axe **`region`（moderate: 2 nodes）**。分類：**`產品缺陷`**（D-05） | `OperatorConsole.tsx:1606-1615` |
| 全寬度 | 導覽列文字對比 | 深藍底 `#181E38` 配小字 `#7A83AC` | 未執行 axe 對比度掃描。分類：`無法判定` | axe `color-contrast`（serious），含 `.workspaceNavItem small`（`#7a83ac`）與 `.pocBannerAction`（`#9a7a2a`）。分類：**`產品缺陷`**（D-04） | `operator.module.css:171, 808` |

---

### 3.2 路由 1：`/operator`（`Today 今日工作`）

- **Staging 截圖 SHA-256**：390 `7f701251840986d437468bcdea7d87be87313f1950f275c8bc8dc35a9f6e3458` ｜ 1024 `877735f53fe3f588b64614d0ed8fb274f1f0688330daaaac818d10792bd2efab` ｜ 1440 `8761c94d45e704ddec13e82d37d179ece179298bc034a67fd7b4a0026268a337`
- **LOCAL 截圖 SHA-256**：390 `942d17f4ee7e85ca4efa2159f36d1c26cc5e429226dad6fe70ed1794562813cd` ｜ 1024 `ff591d828a1ebb8a9f434ba3e7e664e512a54b58aac23364f866fae7ffc09319` ｜ 1440 `a2a499e049f78a28a46bddb8e714ea373d682541f7d60df204440cdc8359e12e`

| 區塊 | 寬度 | 原稿區塊 | Staging `c5ace8df` | LOCAL `1ac294001212` | 判定依據 |
|---|---|---|---|---|---|
| 標題列 | 390/1024/1440 | `晚安，林承翰 — 營運主管`、12 門市、`Demo 視角` | `早安，營運主管 — 營運主管`、0 stores、`目前視角：營運主管`。分類：`資料不同` | `早安，林承翰 — 營運主管`、12 門市、`2026/07/05`。分類：`資料不同` | 帳號／資料集差異 |
| 篩選 | 390/1024/1440 | 無獨立篩選列 | 同原稿。分類：無差異 | 同原稿。分類：無差異 | 截圖核對 |
| 清單（KPI + 今天最需要處理） | 390 | 6 KPI 單欄；右側 `需要你決策`／`門市風險`／`動態` 置底 | 6 KPI 全 `0`；2 筆英文 `external-fetch:listing.partner_feed:blocked:...`，長 ID 自動折行；`listing.partner_feed` badge 完整未截斷。分類：`資料不同` | 6 KPI（`即將逾期` 為 `—` 資料尚未備妥）單欄堆疊；6 筆 fixture 項目；無水平溢位。分類：`資料不同` | 截圖核對 |
| 清單（KPI + 今天最需要處理） | 1024 / 1440 | 1024/1440 雙欄（左清單、右三卡） | 2 筆英文標題，1024/1440 下 badge 截斷為 **`listing...`**。分類：`資料不同`（內容）；badge 截斷為 `無法判定` | 1024 下右側三卡排成下方 3 欄；1440 為標準雙欄；6 筆 fixture + 4 筆 `需要你決策` + 4 門市散點圖 + 4 筆英文 `AUDIT FEED`（原稿 12 門市、6 筆動態）。分類：`資料不同` | 截圖核對 |
| 對話框 | 1440 | `Notifications`、`Role Switch Menu` | 未開啟。分類：`無法判定` | `⌘K` Command Palette 開啟與 Escape 關閉後焦點返回 trigger（`cmdFocusReturned=true`）。分類：通過焦點返回 | `probe_env_a_details.mjs` |
| 操作按鈕 | 390 / 1024 / 1440 | `進行核准 →`、`完成 Triage →` | `前往處理 →`、`重設視角`；該次 run `unlabeledButtons: 1`（無 selector）。分類：`無法判定`（§4.2） | `前往處理 →`、`Open Govern →`、`重設視角`；**0 個無標籤按鈕**；axe `color-contrast`：**390px `27` nodes、1024px `28` nodes、1440px `28` nodes**。分類：**`產品缺陷`**（D-04） | `capture_local.mjs` |

---

### 3.3 路由 2：`/operator?ws=store`（`Store Ops 門市營運`）

- **Staging 截圖 SHA-256**：390 `4fb161e2b8a163d305649ca0889ec17a5e6a6568ff82e28b7e371d89d8cb13e9` ｜ 1024 `d5598119aa97ee026314d63c65819c08f4d99c640ae850ddaa48597b209f5f3e` ｜ 1440 `16f15b4e0bf4db1a997ab6c2e17c24ec50e1bc797873efc280a70d7aa9b22f0a`
- **LOCAL 截圖 SHA-256**（固定時鐘）：390 `d18c11c3d62fd0da8c1f77ed41fc44fe310bcda8dfccb26601f52ee013e38b99` ｜ 1024 `d186d3126721555c74c19e7b681b8f30747f86b3c517e5ab62ca2499fb493144` ｜ 1440 `0e554759b6f76758ffe67f84a491b081f9e69f1206f11bfa64969483facc7b8c`

| 區塊 | 寬度 | 原稿區塊 | Staging `c5ace8df` | LOCAL `1ac294001212`（已確認完全載入） | 判定依據 |
|---|---|---|---|---|---|
| 標題列／全店四燈摘要 | 390/1024/1440 | `門市營運` + 四燈卡（3/8/14/52）+ 來源長條 + `TREND vs 昨日` | 空資料 gate（`尚無資料 / 目前沒有營運資料`）。分類：`資料不同` | 完整四燈卡（0/0/0/0 + `另有 3 家指標資料未取得`）、來源長條、`TREND · API SNAPSHOT`；`<i aria-label="...%">` 觸發 **`aria-prohibited-attr`（serious: 4 nodes）**。分類：缺值為 `資料不同`；`<i aria-label>` 為 **`產品缺陷`**（D-02） | `DesignAlignedWorkspaces.tsx:1363` |
| 篩選 | 390/1024/1440 | 快速篩選 6 鈕 + 搜尋框 + 狀態/來源 chips | 空資料 gate 無篩選列。分類：`資料不同` | 6 快速篩選 + 搜尋框 + chips 齊備；390px 自動折行無溢位。分類：相符（LOCAL） | 截圖核對 |
| 清單 | 390/1024/1440 | 左欄 Issue 列表（中文 mock） | 空資料 gate 無清單。分類：`資料不同` | 3 筆 fixture Issue（固定時鐘下的 `overdue` 逾期文字）。分類：`資料不同` | 截圖核對 |
| 詳情（8 階段 stepper） | 390 | 中欄壓縮成 1 字寬直條（原稿嚴重破版） | 空資料 gate 無詳情。分類：`資料不同` | 改單欄堆疊無破版，但 `.progress` `<ol>` 僅顯示至 `已指派` 須水平捲動且無 `tabIndex`，觸發 axe **`scrollable-region-focusable: 1`（serious）**。分類：**`產品缺陷`**（D-03，**僅 390px 出現**） | `DesignAlignedWorkspaces.tsx:1522` |
| 詳情（8 階段 stepper） | 1024 | 水平排列良好 | 空資料 gate 無詳情。分類：`資料不同` | 中欄較窄，8 階段標籤直折成 2～3 行（`已 / 分 / 類`、`成效 / 待判`）；**無 `scrollable-region-focusable`**。分類：`無法判定`（排版擁擠，建議檢視最小欄寬） | 截圖核對 |
| 詳情（8 階段 stepper） | 1440 | 水平排列良好 | 空資料 gate 無詳情。分類：`資料不同` | 8 階段單列完整展開；**無 `scrollable-region-focusable`**。分類：相符（LOCAL） | 截圖核對 |
| 詳情（證據融合與圖表） | 390 / 1024 / 1440 | 6 卡 + **`付款失敗率` 紅柱狀圖（`12.4%`）** + 底部 6 分頁 | 空資料 gate 無詳情。分類：`資料不同` | 6 卡齊備；`付款失敗率` 區顯示 `來源未提供付款失敗率序列 — 不以信心值代替付款失敗率`（分類：`資料不同`）；底部來源分頁條在 390px 僅見前 5 頁籤、1024px 截於 `IoT 設備`、1440px 完整顯示至 `清潔`＋`證據來源明細`。 | 截圖核對 |
| 操作按鈕 | 390 / 1024 / 1440 | `完成 Triage`、`升級` | 空資料 gate 僅 `重新載入`、`技術資訊`。分類：`資料不同` | `完成 Triage`、`回覆審查`、`更多動作`；`unlabeled=0`；axe `color-contrast`：**390px `29` nodes、1024px `34` nodes、1440px `34` nodes**。分類：**`產品缺陷`**（D-04） | `capture_local.mjs` |

---

### 3.4 路由 3：`/operator?ws=growth`（`Growth 營收成長`）

- **Staging 截圖 SHA-256**：390 `e35f8d0e21cef9fad85611c5897fcfd201b4d887691d3fa5007913b88bea2014` ｜ 1024 `cd35a87ea151429f5b3eacf061be9ebb92039fcb097d45d8ee1e5c774f7cc660` ｜ 1440 `5bde9c927a4ef396e82c362b4058d92cb80675a81a0f508efb6f6b793e81c9e8`
- **LOCAL 截圖 SHA-256**（`marketing-manager`）：390 `31dd3c046925f2933e032f2028ea95f79008b2d6a9f94f8147ca0b7775ac9c8d` ｜ 1024 `c3152d41cf385fabd878a67e107be79ed2879689d1da6d1b20964a44a6d13381` ｜ 1440 `c53a5e9b6de89c53d175fee4adcccbb2c9706b7ee635741844c21e7d1a5e32c3`

| 區塊 | 寬度 | 原稿區塊 | Staging `c5ace8df` | LOCAL `1ac294001212` | 判定依據 |
|---|---|---|---|---|---|
| 標題列 | 390/1024/1440 | `營收成長` + 副標 | 空資料 gate。分類：`資料不同` | 使用 `<div className={g.headerTitle}>` 而非 `<h1>`，觸發 axe **`page-has-heading-one`（moderate: 1）**。分類：**`產品缺陷`**（D-06） | `GrowthWorkspace.tsx:323` |
| 建立入口（3 卡） | 390 / 1024 / 1440 | 3 張建立卡（390px 原稿水平溢位 `+230px`） | 空資料 gate。分類：`資料不同` | 390px 單欄垂直堆疊無溢位；1024/1440px 維持 3 欄並排。分類：響應式修正（`已核准的設計變更`／相符 LOCAL） | 截圖核對 |
| 篩選（選中樣式差異） | 390/1024/1440 | 左欄 `類型` 與 `狀態` 選中皆為**深藍實底白字**（`#2E3A97`） | 空資料 gate。分類：`資料不同` | **`類型` 選中（`.typeChipActive`）為淺藍底＋淺藍框**（`rgb(236, 239, 251)` / `rgb(185, 196, 238)`，`#2e3a97` 字），僅 **`狀態` 選中（`.statusChipActive`）** 為深藍實底白字（`rgb(46, 58, 151)`）。分類：**`產品缺陷`**（D-14；選中樣式不一致，未見核准變更） | `growth.module.css:467-471, 500-504` |
| 清單（活動卡內容與屬性） | 390/1024/1440 | 每張卡含 **`GRW-201..206` 編號** + 黃／橘 **`衝突檢查` 提示列**（如 `衝突檢查：與 GRW-202 檔期重疊...`） | 空資料 gate。分類：`資料不同` | **缺少 `GRW` 編號顯示**（僅存於 HTML `title={item.id}`）且**缺少卡片層級 `衝突檢查` 提示列**（僅在右側詳情欄顯示 `衝突檢查：已進入核准生命週期`）；另 `<Link aria-selected>` 觸發 **`aria-allowed-attr`（CRITICAL: 5 nodes）**。分類：缺編號／衝突列為 **`無法判定`**（可能未回傳或未實作卡片顯示；列為 §6.2 待確認項 D-15，不計入已確認缺陷）；`aria-selected` 為 **`產品缺陷`**（D-01） | `GrowthWorkspace.tsx:787-865`、`Oday Plus Operator Console.dc.html:740, 3260-3285` |
| 詳情（右欄） | 390 / 1024 / 1440 | 8 階段 stepper + AI 建議 + 指標 + 衝突檢查（390px 原稿直排破版） | 空資料 gate。分類：`資料不同` | 390px 單欄置底無破版；1024/1440px 為三欄並排（`1024px` 右欄 stepper 標籤較緊密）；含 `衝突檢查`、`PriceOps 來源 rec-9001`、`AUDIT`。分類：`資料不同`（內容） | 截圖核對 |
| 操作按鈕 | 390 / 1024 / 1440 | `建立活動草稿` | 空資料 gate 僅 `重新載入`、`技術資訊`。分類：`資料不同` | `判斷成效`、`重新整理判定`；`unlabeled=0`；axe `color-contrast`：**390px `22` nodes、1024px `23` nodes、1440px `23` nodes**。分類：**`產品缺陷`**（D-04） | `capture_local.mjs` |

---

### 3.5 路由 4：`/operator?ws=network&tab=radar`（`Network 展店與店網 — 物件雷達`）

> [!WARNING]
> **Staging #1432 本路由全 3 寬度（slots 9–11）皆發生 `/api/v1/operator/network-scoring` HTTP 503（各 1 筆 console error），嚴禁判為「相符」。**

- **Staging 截圖 SHA-256（受 503 影響）**：390 `3b2ce98dc109aaba7d1569022526e6810d349050d31c911d47fcc61e90f84d05` ｜ 1024 `8dd73bde8d0b09b29ce319f507d586b92ba44663f8d6d9ca960394f764036f3c` ｜ 1440 `e2a7e476b8e0ae87149bead7a6687f66ca85711bf16eef729755ac22ff8b6ef5`
- **LOCAL 截圖 SHA-256**（`expansion-manager`，`network-scoring` 回 200 且畫面穩定後拍攝）：390 `00df9b045a5d273e2dd418681e776073d41d7a1ef03e40db427fa9489b83e64c` ｜ 1024 `329bd7657beca1dc5c18f059b7ec6007944545d32d81780d4793c767e366d0f7` ｜ 1440 `fa54a5d9c38abdc5c513dffbc79448925e79cf1c281905ad90da9689d8601b96`

| 區塊 | 寬度 | 原稿區塊 | Staging `c5ace8df`（**受 503 影響**） | LOCAL `1ac294001212`（`expansion-manager`，穩定畫面） | 判定依據 |
|---|---|---|---|---|---|
| 標題列 | 390/1024/1440 | `展店與店網`；KPI `1／1／1／4` | KPI `0／0／0／0`。**受 503 影響**，無法分辨是真的沒有資料還是讀取失敗。分類：`無法判定` | KPI `1 今日新物件／0 進行中候選／3 待審 Review／1 重配候選`，分類：`資料不同`。標題用 `<h2>` 非 `<h1>`，觸發 axe **`page-has-heading-one`（moderate: 1）**，分類：**`產品缺陷`**（D-06） | `NetworkFindAreasWorkspace.tsx:2987` |
| 六步流程：步驟狀態 | 390/1024/1440 | 1 `✓` 完成、2 標 `目前`，3～6 為無標籤的一般編號 | 六步都是黃底 `未確認`，圓圈為編號 `1`～`6`。**原因是沒有選取候選點，不是 503**：未選取時程式在檢查 `scoring` 讀取結果之前就回傳這個狀態，提示文字也正是「請選取候選點」這一句。分類：`資料不同`（選取狀態與資料模式不同） | 1 `✓`／`HZ-01`、2 `目前步驟`／`L-2024`、3 下一步／`L-2024`、4～6 黃底 `!`／`缺資料`；`未確認` 0 處。這是 fixture 模式由 API 提供的示範步驟，Staging 走的是另一條投影路徑，兩者不能互相代替。與原稿相比，多了編號標籤與 `缺資料` 樣式，且候選點步驟顯示的是物件編號 `L-2024`；查無核准文件。分類：`無法判定` | `networkWorkflowProjection.ts:52-59, 98-104`、`NetworkFindAreasWorkspace.tsx:2799-2830`、`network_listings.py:4048-4119` |
| 六步流程：圓圈文字 | 390/1024/1440 | 深底白字，`✓` 與 `2` 清楚可讀 | 六步都是黃底深字，沒有完成或目前狀態可比對。分類：`無法判定` | 步驟 1 的 `✓` 與步驟 2 的 `2` 為灰字 `rgb(110, 120, 145)` 壓在深底上，對比只有 **1.11:1** 與 **2.19:1**，幾乎看不見。圓圈是 `aria-hidden`，axe 不會報。分類：**`產品缺陷`**（D-16） | `networkFindAreas.module.css:2955-2972` |
| 六步流程：下一步與提示列 | 390/1024/1440 | `下一步：查看本區物件並轉為候選點`，無提示列 | 右上為 `請選取候選點以查看流程`，下方多一條黃底提示 `請選取候選點以查看對應物件與已保存報告；區域與物件頁籤仍可瀏覽。`。分類：`資料不同`（同上，未選取候選點） | `下一步：查看本區物件並轉為候選點`，無提示列。分類：相符（LOCAL） | `networkWorkflowProjection.ts:98-104`、`NetworkFindAreasWorkspace.tsx:3012-3013` |
| 六步流程：`目前流程` 列 | 390/1024/1440 | 顯示實際對象：`信義松仁生活圈 → 591｜信義區松仁路 18 坪店面 → 尚未建立候選點 → — → — → —` | 只列步驟名稱。分類：`無法判定` | 只列步驟名稱，不顯示選到的區域與物件；390px 右端 `審核` 需捲動才看得到。查無核准文件。分類：`無法判定` | `ExpansionStepper.tsx:104-120` |
| 子頁籤 | 390 / 1024 / 1440 | **7** 頁籤（無 `Merge & Split`），有件數標記 | **受 503 影響**；多第 8 頁籤 `空間治理 Merge & Split`，沒有件數標記。390px 可見到 `候選點 Candidates`；1024px 8 頁籤都看得到。分類：第 8 頁籤為 `已核准的設計變更`；件數為 `無法判定` | 含第 8 頁籤，件數為物件雷達 1、比較 3、審核 3、低效重配 1。**390px** 裁切於 `候選點 Can`；**1024px** 因件數標記占寬，第 8 頁籤完全在可視範圍外，需橫向捲動；**1440px** 全部展開。分類：第 8 頁籤為 `已核准的設計變更`（`1e37cf996e`）；件數為 `資料不同` | `networkUrlState.ts:3-12`、截圖核對 |
| 收件匣頂部工具列 | **390** | 按鈕與標題不裁切（但整頁溢位） | 帳號無展店角色，顯示 `權限不足 — URL 收件佇列僅開放展店角色`。分類：`資料不同` | **`＋ 從網址新增物件` 被右緣裁切**（按鈕 `left: 331, right: 472`，畫面寬 390，僅見 `+ 從`）。原因是 `.inboxPaginationControls` 缺 `flex-wrap: wrap` 且固定 `width: 320px`。分類：**`產品缺陷`**（D-12，**390px 專屬**） | `intake.module.css:33-51`、`ListingInboxIntakeView.tsx:116-159` |
| 收件匣狀態計數列與權限列 | 390/1024/1440 | 右上 **`需覆核／待補錄／處理中／隔離／失敗`** 計數列 + 紫色 **`Intake 權限：Expansion manager ...`** 提示列（`dc.html:966, 5270`） | 未顯示（無展店角色）。分類：`資料不同` | **未見獨立計數列與 `Intake 權限` 提示列**，只有 5 顆含件數的檢視頁籤與黃字 `目前無法驗證正式收件的讀取資格…`。分類：**`無法判定`**（未查獲移除這兩列的設計簽核文件） | `Oday Plus Operator Console.dc.html:966, 5270` |
| 篩選（欄位數與內距） | 390 / 1024 / 1440 | 單列 7 顆 pill 篩選鈕 | 左側區域篩選顯示英文 **`All zones`**，分類：**`產品缺陷`**（D-09）；收件篩選因無展店角色未顯示，分類：`資料不同` | 共 **`18` 個篩選欄位**（`10 inputs + 8 selects`，另有 `重置` 按鈕）：390px 垂直堆疊；1024／1440px 折成多列；**`.inboxFilterBar` 的 `padding: 0px`** 讓欄位貼齊卡片邊界。分類：貼邊為 **`產品缺陷`**（D-11）；18 欄佈局為 `無法判定` | `intake.module.css:465-471`、`ListingInboxIntakeView.tsx:186-325` |
| 來源卡 | 390 / 1024 / 1440 | 9 張來源卡；1440px 下狀態標籤皆單行 | 無來源卡。**受 503 影響**。分類：`無法判定` | 3 張來源卡。`已連接` 標籤折行（單行高 23px、折行高 40px）：**1440px** 為 `Synthetic intake fixture` 與 `591 licensed broker intake` 兩張；**1024px** 只有 `591 licensed broker intake`；**390px** 都不折。分類：張數為 `資料不同`；折行為 **`產品缺陷`**（D-08，**已重現**） | `networkFindAreas.module.css:1175-1182, 1303-1309`、`ListingRadarPanel.tsx:203-207` |
| 清單／詳情／操作按鈕 | 390 / 1024 / 1440 | 收件 `IN-3001..3010`、物件 7 筆；詳情有 `轉為候選點` 等 5 顆按鈕 | 物件 0 筆，顯示英文 **`No listings match the selected filter`**、**`No listing selected`**。分類：英文為 **`產品缺陷`**（D-09）；件數**受 503 影響**，為 `無法判定` | 收件 0 筆、物件 2 筆（`L-2024`、`L-2030`）。390／1024px 詳情在清單下方，1440px 左右並排。詳情只有 1 顆停用按鈕 `目前未找到可存取的關聯紀錄`，沒有原稿的 5 顆。`unlabeled=0`；axe `color-contrast`：**390px `30`、1024px `36`、1440px `37` nodes**。分類：件數為 `資料不同`；按鈕差異為 `無法判定`；對比度為 **`產品缺陷`**（D-04） | `ListingRadarPanel.tsx:237,362,430`、`listingNavigation.ts:20`、截圖核對 |

> **503 的範圍**：503 影響 Staging 的評分資料，因此件數、KPI 與空清單都無法判定。六步「未確認」、收件匣權限不足與英文文案各有其他原因，恢復 200 後仍須在選取候選點、使用展店角色的條件下重拍才能比對。

---

### 3.6 路由 5：`/operator?ws=network&tab=listings`（別名至 `tab=radar`）

> [!WARNING]
> **Staging #1432 本路由全 3 寬度（slots 12–14）同受 `/api/v1/operator/network-scoring` HTTP 503 影響，嚴禁判為「相符」。**

- **Staging 截圖 SHA-256（受 503 影響）**：390 `e3a023d4c32fa6ce3bd19b9b9834adf0c505878a0817fba16a64edb962a64192` ｜ 1024 `8dd73bde8d0b09b29ce319f507d586b92ba44663f8d6d9ca960394f764036f3c` ｜ 1440 `e2a7e476b8e0ae87149bead7a6687f66ca85711bf16eef729755ac22ff8b6ef5`
- **LOCAL 截圖 SHA-256**（`expansion-manager`，`network-scoring` 回 200 且畫面穩定後拍攝）：與 §3.5 `tab=radar` **3 個寬度位元組完全相同**（390 `00df9b04...`、1024 `329bd765...`、1440 `fa54a5d9...`）。

| 區塊 | 寬度 | 原稿對應 | Staging `c5ace8df`（**受 503 影響**） | LOCAL `1ac294001212` | 判定依據 |
|---|---|---|---|---|---|
| 全部 7 區塊 | 390 / 1024 / 1440 | 原稿無獨立 `listings` 路由，對應 `Network 物件雷達` | 1024/1440 SHA-256 與 `tab=radar` 相同，同受 503 影響。分類：別名機制為 `已核准的設計變更`；其餘受 503 影響，為 `無法判定`，逐項同 §3.5 | 3 寬度與 `tab=radar` 位元組全同；穩定頁高與文字也相同；子區塊差異與缺陷同 §3.5（含 D-04、D-06、D-08、D-11、D-12、D-16）；axe `color-contrast`：390 `30`、1024 `36`、1440 `37` nodes，與 `radar` 一致。分類：別名機制為 `已核准的設計變更` | PR #2008（`0c5064977d`）、`networkUrlState.ts:22` |

---

### 3.7 路由 6：`/operator?ws=govern`（`Govern 治理稽核`）

- **Staging 截圖 SHA-256**：390 `e15bf3dbcef819d9246191d52ecdd048a01e69fc3b8eb6d0e48b6fb8c43867de` ｜ 1024 `909cb109b2f82b5f8193bf43c9fdf26e5d01bec71a7536c0c240b0ebdf3625c0` ｜ 1440 `cf4a79007c6328284bdcfa48c073d9c8c7693b1019ef5da18a383c378daf723c`
- **LOCAL 截圖 SHA-256**（畫面穩定後拍攝）：390 `2196028c60ca6212746196f27c7595ee7107a8d6c6fc042c6b67d485a27d6596` ｜ 1024 `1059c6f9428ceea04adcefb12008e96945dbf44c953167ba71357a3f1983a9f2` ｜ 1440 `e139f9bfcd0aa1bdea5cb16eee18698f00b1ceb86a85882116d508e818fce3e3`

| 區塊 | 寬度 | 原稿區塊 | Staging `c5ace8df` | LOCAL `1ac294001212`（已確認完全載入） | 判定依據 |
|---|---|---|---|---|---|
| 標題列／篩選頁籤 | 390/1024/1440 | `治理稽核` + `核准中心 4`、`Decision Log`、`Audit Trail` | `<h1>` 正常；3 頁籤齊備，0 件。分類：`資料不同` | `<h1>` 正常（`GovernanceWorkspace.tsx:1193`）；3 頁籤齊備，4 件。分類：`資料不同` | 截圖核對 |
| 清單／詳情 | 390 / 1024 / 1440 | 左欄 4 筆 `APR-501..504` + 右欄詳情（390px 原稿壓縮破版） | `目前沒有核准請求`（空狀態）。分類：`資料不同` | 390px 單欄堆疊無破版；1024/1440px 左右雙欄；詳情標題 `<h3 className={styles.detailTitle}>` 跳過 `<h2>`，觸發 axe **`heading-order: 1`（moderate）**。分類：**`產品缺陷`**（D-07） | `GovernanceWorkspace.tsx:1288` |
| 操作按鈕 | 390 / 1024 / 1440 | `核准`、`退回修改`、`駁回` 三鈕 | 空狀態無按鈕。分類：`資料不同` | 穩定後**三種寬度都顯示 `核准`、`退回修改`、`駁回` 三鈕**，390px 為垂直堆疊、無裁切（頁高 1187 → 1286）。載入初期會先短暫顯示決策權限未確認的提醒，之後才換成按鈕，所以前版的寬度差異與兩鈕之說都是拍得太早造成的。**按鈕來自 fixture 模式沿用呼叫端權限，不代表正式環境的權限結果**；本卡沒有驗證正式環境的決策權限。`unlabeled=0`；axe `color-contrast: 13` nodes。分類：三鈕為相符（LOCAL）；對比度為 **`產品缺陷`**（D-04） | `GovernanceWorkspace.tsx:404-411`、`local_govern_390/1024/1440px.png` |

---

### 3.8 路由 7：`/intake/:intakeId`（`Intake 收件處理詳情頁`）

> [!IMPORTANT]
> **本路由在 Staging #1432 無可讀案件（`discovered_intake_case.links` 為空），屬 `Staging 缺件`。以下僅列 `LOCAL`（`1ac294001212` + 暫存 PG `possible-match` 合成案例）結果，不可代替 Staging 驗收。**

- **Staging 截圖**：**`Staging 缺件`（0 張）**
- **LOCAL 截圖 SHA-256**（`expansion-manager`，合成案例 `4e8395fd-43d4-4dcb-a0c4-ba264a3ffa72`，畫面穩定後拍攝）：390 `00695bb29be56270157946dce3ce0d1b80e756d9f7c49b36917e099529f3502c` ｜ 1024 `84a90165cfeb0d2c09bd5c31614ac73ee0acb69276e93f086c6deb59f2389597` ｜ 1440 `3e0676c527996d8164084541c2b4a64d6cf7353b9935d7022b4fe7e0c63b0dcd`
- **載入過程**：最初比較區會顯示 `AUTHORITATIVE_TARGET_UNAVAILABLE`（目標資料尚未取得），約 10 秒內換成完整比較結果，右下照片與更新歷程也在這段時間載入。前版 3 張拍在照片載入前（頁高 390 `7143`／1024 `5203`／1440 `4625`），穩定值為 `7324`／`5349`／`4806`。下表各區塊在穩定畫面上重新看過，原結論不變。

| 區塊 | 寬度 | 原稿區塊 | Staging `c5ace8df` | LOCAL `1ac294001212`（環境 B，**`LOCAL`**） | 判定依據 |
|---|---|---|---|---|---|
| 標題列 | 390/1024/1440 | `← 返回物件雷達`、durable URL、狀態 badge、ETag | **Staging 缺件** | `← 返回收件匣`、`收件處理詳情`、durable URL、狀態 badge、`重新整理`；scoped `intake-detail-dialog` axe **0** 違規，但整頁缺 `<h1>` 觸發 **`page-has-heading-one: 1`** 與 `region: 2`。分類：見 §6 | `capture_local.mjs` |
| 送件摘要／指派與 SLA／來源政策區塊（**內距與卡片缺陷**） | 390 / 1024 / 1440 | **5 張獨立白底有框 meta 卡**；`指派與 SLA` 與 `來源證據／WORM` 皆有明確內距（約 12–14px） | **Staging 缺件** | **實測 `.sectionBox`（`送件摘要`、`指派與 SLA`、`來源政策與證據`、`解析與修正`、`比對證據`）皆為 `padding: 0px`**，文字與按鈕貼齊外框左緣；**`.metaGrid` 同樣 `padding: 0px` 且子元素無框（`border: 0px none`）**，缺少原稿 5 張獨立 meta 卡（390px 為 2 欄、1024px 為 3 欄、1440px 為 5 欄）。分類：**`產品缺陷`**（D-11；移除前稿誤寫「無缺陷」） | `intake.module.css:610-614, 723-727`、`IntakeProcessingDetail.tsx:153,422`、`AssignmentSlaSummary.tsx:132` |
| 清單／時序 | 390/1024/1440 | 7 階段水平 stepper | **Staging 缺件** | 7 階段 stepper（帶文字標記不單靠顏色）；390px 自動換行無溢位。分類：相符（LOCAL） | 截圖核對 |
| 詳情（比較表與 RWD） | **390** vs **1024/1440** | 比較表 + WORM 證據 | **Staging 缺件** | **390px**：顯示 **`DESKTOP_REQUIRED — POSSIBLE_MATCH 完整比對需在桌面完成`** 提示卡，隱藏橫向比較表，整頁 `0px` 溢位；**1024/1440px**：完整顯示三欄並排比較表（`compare-table-grid`），`0px` 溢位。分類：符合 VDC-002（LOCAL） | `local_intake-detail_390/1024/1440px.png`、VDC-002 測試 |
| 對話框（轉交／暫停） | 390/1024/1440 | 原稿**單一** `Dialog 轉交／暫停`（有 **VDC-001 反轉缺陷**） | **Staging 缺件** | 拆分為獨立 `TransferIntakeDialog.tsx` 與 `PauseSlaDialog.tsx`（Vitest **29 passed**）。分類：**`已核准的設計變更`**（修正原稿缺陷） | `REVIEW_003` VDC-001 |
| 操作按鈕 | 390 / 1024 / 1440 | `轉交`、`暫停 SLA` | **Staging 缺件** | 本 retained 案例為 `UNASSIGNED`，顯示 `暫停 SLA (Pause)`（count=1）、無 `轉交` 按鈕（count=0）；全寬度 `unlabeled=0`；整頁 axe `color-contrast`：**390px `18`、1024px `19`、1440px `19` nodes**（scoped `intake-detail-dialog` = **0**）。分類：按鈕條件顯示正確；整頁對比度見 D-04 | `capture_local.mjs` |

---

## 4. 已知問題在最新 `dev`（`6d8607f9bb39`）之重驗結果

### 4.1 390px 頂部導覽第 5 個頁籤裁切

- **現象**：`nav` 容器 `clientWidth = 366px`、`scrollWidth = 404px`（溢出容器寬度 `38px`）；`scrollLeft = 0` 時 Tab 4（`治理稽核 Govern`）為 `[339.6, 415.6]`（超過 `clipRight = 378` **37.6px**）。
- **整頁溢位**：**`0px`**（`390 / 390`），滿足 VDC-002。
- **鍵盤聚焦自動捲動重驗**：聚焦 Tab 4 後 `OperatorConsole.tsx:1435-1445` 的 `onFocus` 自動捲至 `scrollLeft = 38`，Tab 4 變為 `[301.6, 377.6]`（**`visibleAfterFocus = true`**）。
- **判定**：**`已核准的設計變更`**（PR #1432 `aa3705ec5a`、`operator.module.css:2376-2381`）。**建議（非阻塞）**：加上右側漸層捲動提示。

### 4.2 `vdc_003` 記錄之 `unlabeledButtons: 1`

- **Staging `c5ace8df` 現象**：`staging-business-visual-audit.json` 記 `unlabeledButtons: 1`（無 selector）。
- **最新 `dev`（`1ac294001212`）實測**：動態 DOM 全清查 **21/21 張截圖（7 路由 × 3 寬度）皆為 `0` 個無標籤按鈕**。
- **判定**：最新 `dev` 未重現；因 Staging 稽核檔缺 selector，**無法判定**當時具體節點，須於下次 Staging 重拍時一併確認。

---

## 5. VDC-001～004 本機實測結果與 VDC-005 缺項清單

### 5.1 既有測試執行總表（於 `origin/dev` `6d8607f9bb39` 實跑，未修改任何測試或設定）

> 合併 `78bf602a86f0` 後已重跑下列各項，結果與下表相同（表內秒數為 `6d8607f9bb39` 當次的紀錄）：
> - VDC-001：29 passed，exit 0。
> - VDC-002：4 passed，exit 0；VDC-003 retained：3 passed，exit 0（兩個 spec 分開執行，皆 `--workers=1 --retries=0`，0 skipped）。環境 B 的 API 沒有 `/platform/health`，需另設 `ODP_PLAYWRIGHT_API_HEALTH_URL=<API URL>/_synthetic/health` 與 `ODP_PLAYWRIGHT_REUSE_EXISTING=1`。
> - VDC-004：3 failed，exit 1，都停在 `operator-intake-url-parity.spec.ts:58`（D-10）。
> - VDC-003 `canonical native:` **沒有在新基準於本機重跑**，下表是 `6d8607f9bb39` 的結果。

| 對應 VDC | 實際執行指令 | Exit | Passed | Failed | Skipped | 備註 |
|---|---|---:|---:|---:|---:|---|
| **VDC-001** | `npm run test --workspace=@oday-plus/web -- features/operator/network/intake/__tests__/AssignmentSlaSummary.test.tsx features/operator/network/intake/__tests__/Package10VisualP1.test.tsx` | `0` | **29** | 0 | 0 | `AssignmentSlaSummary` 25 + `Package10VisualP1` 4（38.72s） |
| **VDC-002 + VDC-003 (retained)** | 環境 B（`next start` e2e build，避免 `next dev` StrictMode 雙重抓取逾時）執行 `npx playwright test tests/e2e/operator-assisted-listing-intake-a11y.spec.ts tests/e2e/operator-assisted-listing-intake-mobile.spec.ts -g "retained|VDC-002" --workers=1 --retries=0` | `0` | **7** | 0 | 0 | **3 項 retained**（`prefers-reduced-motion` 7.5s、inbox axe 13.1s、detail axe 12.9s）+ **4 項 VDC-002**（390 queue 5.3s、390 desktop-required 8.7s、1024 fold 7.6s、1440 side-by-side 9.1s），總時 1.2m |
| **VDC-003 (`canonical native:`)** | 先依 `.github/workflows/ci.yml:972-980` 建置 production Web，再執行 `INTAKE_TEST_DATABASE_URL="postgresql://postgres:<LOCAL_EPHEMERAL_PG_PASS>@127.0.0.1:15432/postgres" PLAYWRIGHT_BROWSERS_PATH=/home/lupin/.cache/ms-playwright MLFLOW_DISABLE_AGENT_HINT=1 .venv/bin/pytest tests/integration/test_native_matching_case_command_postgresql.py -k "test_native_browser_password_session_and_registered_worker_read_real_persisted_result and UNSCOPED" -v -s --tb=short` | `0` | **1** | 0 | 98 deselected | `run_native_identity_browser`（168.07s）於真實 PG16 + password session + registered worker + production Next.js 執行 `operator-assisted-listing-intake.spec.ts`、`operator-network-assisted-intake.spec.ts` 與 **`operator-assisted-listing-intake-a11y.spec.ts --grep "canonical native:"`**（全 3 項 focus/Escape、Tab+Enter、screen-reader landmarks 通過） |
| **VDC-004** | `OPSBOARD_PORT=13101 ODP_API_PORT=18101 ODP_API_BASE_URL=http://127.0.0.1:18101 PLAYWRIGHT_BROWSERS_PATH=/home/lupin/.cache/ms-playwright MLFLOW_DISABLE_AGENT_HINT=1 INTAKE_URL_EVIDENCE_DIR="$ORCH_SCRATCH_DIR/vdc-logs/intake-url" npx playwright test --config=tests/visual/operator-intake-url.config.ts` | `1` | 0 | **3** | 0 | 1440 / 1024 / 390 全在 `operator-intake-url-parity.spec.ts:58` 失敗：`POST /api/v1/operator/network-listings/intake/submit` 回 HTTP 422 `LEGACY_URL_CREATE_RETIRED`（D-10） |

> 另註：前版（基準 `95fca5528a`）曾跑過 `operator-shell-layout.spec.ts`（20 passed / 1 failed 因缺 native scenario）與 `operator-store-ops-parity.config.ts`（55 passed / 3 failed 為 5s 逾時）；**本次合併 `6d8607f9bb39` 後未重跑該兩組**，僅重跑上述 VDC-001～004 必要測試。

### 5.2 各項 VDC 摘要

- **VDC-001**：Vitest **29 passed**（分離 `TransferIntakeDialog` / `PauseSlaDialog` 與 409 衝突草稿保留）；原稿 `IN-3003` Transfer/Pause 反轉缺陷已重現；真實 PG `UNASSIGNED` 案例顯示 `暫停 SLA (Pause)`（無 `轉交`）。Transfer 在已指派 real PG 案例下的瀏覽器互動與 WORM receipt 產出維持列為 **`未知`**。
- **VDC-002**：Playwright **`4 passed`** + 21 張 `LOCAL` 截圖全數 `overflow = 0px`。
- **VDC-003**：
  - **retained 3 項全部通過**（`prefers-reduced-motion`、inbox axe、detail axe）。
  - **`canonical native:` 3 項透過 `run_native_identity_browser`（`UNSCOPED` profile）全部通過**（exit 0，168.07s）：Add URL focus trap + Escape focus return、Tab+Enter 送件、screen-reader landmarks/stage labels。
  - **全站其他工作台 axe 違規仍存在**（D-01～D-07，如 `Growth` `aria-allowed-attr` CRITICAL、`Store` `aria-prohibited-attr` / `scrollable-region-focusable`、全站 `color-contrast` / `region`）。
- **VDC-004**：既有 `operator-intake-url.config.ts` **3/3 失敗**於退役端點（D-10）；fresh-context 分享連結與 `ambiguous-id` 拒絕流程仍列 **`未知`**。

### 5.3 VDC-005 缺少的審查結論與 release SHA（不代填任何核准）

- **缺少的跨領域正式簽核**：System Design、Frontend、Accessibility、QA 與 Claude 正式遠端視覺驗收結論皆尚未記錄。
- **缺少的 release SHA 讀回與候選對齊**：
  - Staging #1432 `/api/v1/platform/release-identity` 回 HTTP **504**（`WEB_API_UPSTREAM_TIMEOUT`），`api_release_sha` 與 `web_release_sha` 皆為 **`null`**。
  - `docs/evidence/gates/RELEASE_GATE_REGISTRY.json` 的 `release.candidate_sha` 為 `f2a97f4308908d14b8d3217841381b8abeb0e7b0`，與 Staging `c5ace8df...` 及本機基準 `1ac294001212` 皆不同。
  - `docs/evidence/PRODUCT_RELEASE_GO_NO_GO.md` 仍為 `conditional go ...` / `pending-human`。

---

## 6. 缺陷清單與待確認項（供 Supervisor 分派，本卡未修改程式）

### 6.1 已確認缺陷

| ID | 嚴重度 | 檔案與行號 | 缺陷描述 | 最小重現 |
|---|---|---|---|---|
| **D-01** | **Critical** | `apps/web/features/operator/GrowthWorkspace.tsx:787-795` | `<Link>`（`<a>`）直接掛載 `aria-selected`，觸發 axe `aria-allowed-attr`（5 nodes） | 以 `marketing-manager` 開啟 `/operator?ws=growth` 執行 axe |
| **D-02** | **Serious** | `apps/web/features/operator/DesignAlignedWorkspaces.tsx:1363` | 來源分布長條 `<i aria-label="...%">` 無適當 role，觸發 `aria-prohibited-attr`（4 nodes） | 以 `ops-lead` 開啟 `/operator?ws=store`（已載入完成）執行 axe |
| **D-03** | **Serious** | `apps/web/features/operator/DesignAlignedWorkspaces.tsx:1522` | 390px 下 8 階段 `<ol className={styles.progress}>` 可水平捲動但無 `tabIndex`，觸發 `scrollable-region-focusable`（1 node，**僅 390px**） | 以 `ops-lead` 於 `390×900` 開啟 `/operator?ws=store` 執行 axe |
| **D-04** | **Serious** | `apps/web/features/operator/operator.module.css:171, 413, 808`（及各工作台 CSS） | 多處小字／次要按鈕未達 WCAG 2.2 AA 4.5:1（Today 27–28、Store 29–34、Growth 22–23、Network 30–37、Govern 13、Intake 整頁 18–19 nodes） | 任一工作台執行 `@axe-core/playwright` `color-contrast` |
| **D-05** | **Moderate** | `apps/web/features/operator/OperatorConsole.tsx:1606-1615` | `.pocBanner` `<div>` 置於 `<header>` 與 `<main>` 之外，全站觸發 axe `region`（2 nodes） | 任一工作台執行 axe `region` |
| **D-06** | **Moderate** | `apps/web/features/operator/GrowthWorkspace.tsx:323`、`apps/web/features/operator/NetworkFindAreasWorkspace.tsx:2987` | `Growth` 使用 `<div>`、`Network` 使用 `<h2>` 而非 `<h1>`，觸發 `page-has-heading-one`（1 node） | 開啟 `?ws=growth` 或 `?ws=network&tab=radar` 執行 axe |
| **D-07** | **Moderate** | `apps/web/features/operator/GovernanceWorkspace.tsx:1288` | 核准詳情標題用 `<h3>`（跳過 `<h2>`），觸發 `heading-order`（1 node） | 以 `ops-lead` 於任一寬度開啟 `?ws=govern`（有核准案件）執行 axe |
| **D-08** | **Minor (Visual)** | `apps/web/features/operator/networkFindAreas.module.css:1175-1182, 1303-1309` | **已重現**。來源卡的 `.toneBadge` 沒有 `white-space: nowrap` 與 `flex: none`，卡名較長時標籤被壓縮，`已連接` 折成兩行（高 40px，單行為 23px） | 環境 A 以 `expansion-manager` 開啟 `/operator?ws=network&tab=radar`，等 `network-scoring` 回 200 且畫面穩定。1440px 看 `Synthetic intake fixture` 與 `591 licensed broker intake` 兩張卡；1024px 看 `591 licensed broker intake`。390px 不會重現 |
| **D-09** | **Minor (i18n)** | `apps/web/features/operator/network/ListingRadarPanel.tsx:237, 362, 430` | 繁中介面混出硬編碼英文：`"All zones"`、`"No listings match the selected filter"`、`"No listing selected"` | LOCAL：環境 B 開啟 `/intake/:intakeId`，頁面下方物件清單顯示 `No listings match the selected filter`。另外兩句只在 Staging `network-radar_1440px.png` 看到，LOCAL 未重現 |
| **D-10** | **Test Drift** | `tests/visual/operator-intake-url-parity.spec.ts:57-58` | 既有視覺測試仍呼叫已退役 `POST /api/v1/operator/network-listings/intake/submit`（`modules/opsboard/application/network_listings.py:2765` 回 422 `LEGACY_URL_CREATE_RETIRED`），3/3 失敗 | 執行 `npx playwright test --config=tests/visual/operator-intake-url.config.ts` |
| **D-11** | **Minor (Visual)** | `apps/web/features/operator/network/intake/intake.module.css:465-471, 610-614, 723-727` | `.inboxFilterBar`（radar）與 `.sectionBox`／`.metaGrid`（`/intake/:intakeId`）皆 `padding: 0px`，導致篩選欄、送件摘要、指派與 SLA、來源政策內容貼齊外框左緣；`.metaGrid` 子項亦缺原稿 5 張獨立白底有框 meta 卡 | 以 `expansion-manager` 開啟 `?ws=network&tab=radar` 或 `/intake/:intakeId`（1440px）檢視 `getComputedStyle(...).padding` |
| **D-12** | **Major (Mobile)** | `apps/web/features/operator/network/intake/intake.module.css:33-51`、`ListingInboxIntakeView.tsx:116-159` | `.inboxPaginationControls` 缺 `flex-wrap: wrap` 且固定 `width: 320px`，於 390px 下把 `＋ 從網址新增物件` 推到 `left=331..right=472`（被裁切 `+82px`，僅見 `+ 從`） | 以 `expansion-manager` 於 `390×900` 開啟 `?ws=network&tab=radar` |
| **D-13** | **Minor (Visual)** | `apps/web/features/operator/OperatorConsole.tsx:1420-1452`、`operator.module.css:194-205` | 未授權／鎖定頁籤（`aria-disabled="true"`）缺少原稿 `限` 外框小標記（`Oday Plus Operator Console.dc.html:47`） | 以 `ops-lead`（`x-roles: operations_manager`）開啟 `/operator` 檢視頂部 `展店與店網` 頁籤 |
| **D-14** | **Minor (Visual)** | `apps/web/features/operator/growth.module.css:467-471` | 類型篩選選中樣式 `.typeChipActive` 使用淺藍底＋淺藍框（`#eceffb`/`#b9c4ee`），與原稿深藍實底白字及同側 `.statusChipActive`（`#2e3a97`）不一致 | 以 `marketing-manager` 開啟 `?ws=growth` 比對左欄 `全部類型` 與 `全部` |
| **D-16** | **Minor (Visual)** | `apps/web/features/operator/networkFindAreas.module.css:2955-2972` | 六步流程圓圈的 `✓`（完成）與數字（目前）幾乎看不見。`:2955` 把圓圈文字改成灰色 `#6e7891`，完成與目前兩個狀態只改底色、沒有改回白字，對比為 1.11:1 與 2.19:1；原稿是深底白字。圓圈為 `aria-hidden`，axe 不會報 | 環境 A 以 `expansion-manager` 開啟 `/operator?ws=network&tab=radar`，畫面穩定後看步驟 1、2 的圓圈（三種寬度皆同） |

### 6.2 待確認項（無法判定，不計入已確認缺陷）

| ID | 位置 | 現象 | 需要確認的事 |
|---|---|---|---|
| **D-15** | `apps/web/features/operator/GrowthWorkspace.tsx:787-865` | 活動卡沒有顯示 `GRW-xxx` 編號（只放在 `title={item.id}`），也沒有原稿的卡片層級 `衝突檢查` 提示列 | 設計負責人是否已同意移除；若沒有，再確認是 API 未回傳還是前端未實作 |

---

## 7. 接回方式與獨立審查清單（Claude2）

1. 原卡 `ODP-P10-REMOTE-VISUAL-APPROVAL-001` 維持 `blocked`，PR #2037 不動。
2. 本子卡合併後於原卡記錄 PR #2108、核准 head SHA 與合併 SHA，將 §6.1 已確認缺陷（D-01～D-14、D-16）交 Supervisor 決定修正分工，§6.2 的 D-15 另行確認。
3. 外部條件（`network-scoring` 503 重拍、`release-identity` SHA 讀回、Staging 可讀 intake 補拍、`unlabeledButtons` selector 確認、VDC-005 各領域簽核）仍須另行完成，本卡不代行。
4. 審查建議核對：僅修改本單一 `.md` 檔、不含截圖與機敏值、`radar`/`listings` 標明 503、`/intake/:intakeId` 標明 Staging 缺件、VDC-005 未代填、未宣稱 `verify_automated` / F11 / tier 通過。
