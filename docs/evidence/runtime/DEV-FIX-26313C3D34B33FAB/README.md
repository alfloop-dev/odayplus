# Web 地圖公開建置設定與 Find Areas 地圖及地址搜尋驗證（隔離補件）

- Task ID：`DEV-FIX-26313C3D34B33FAB`
- 共用問題：`web-map-build-and-smoke`
- Owner：`Antigravity` · Reviewer：`Claude`
- 基準：`origin/dev`（`f8d24e0a9214f45ead7804f15b75fef52acf5240`；原始分枝起點 `2d6dc66845bc7284ddd4d590bf2fd4bab32a902c`；第一輪送審 SHA `a15e25904a2d60c81165a8ee8fb8c3ba42821049`；第二輪程式／測試修正 SHA `ef121e3f80dc12244b4e2981a21f6bf2166c7d6a`）
- 接回原卡：`ODP-EMGI-PROVIDER-ACCEPTANCE-261227`（PR `#2193`，覆核 SHA `ba76441d0c19d91f1cbbb2ce62edf000c4100754`，README `#135`／`#136` 缺件）。本任務**未修改** `#2193`、原卡或任何候選／現場設定。
- **合併時序限制（必守）**：`ODP-STAGING-ADMISSION-P10-20261226` 為 `blocked`（舊候選 `6141dc09a9b7` 已失效）；`ODP-STAGING-ADMISSION-P10-20261226-DEV` 協調中。本 PR 含非豁免路徑，**在既有 staging 部署啟動限制解除前不得合併進 `dev`**，避免再次使候選失效。

## 修改範圍（含第一輪獨審 7 項修正）

1. **公開建置期變數傳遞（無預設值／無 fallback／僅傳給 Web 建置）**：
   - `infra/docker/web.Dockerfile`：於 `builder`（`npm run build --workspace=@oday-plus/web` 前）與 `runner` 加入四項無預設值 `ARG` 與雙引號 `ENV`：`NEXT_PUBLIC_ODP_MAP_TILE_URL`、`NEXT_PUBLIC_ODP_GEOCODER_URL`、`NEXT_PUBLIC_ODP_MAP_ATTRIBUTION`、`NEXT_PUBLIC_ODP_MAP_TERMS_URL`。
   - `.github/workflows/deploy-dev.yml`：於 `jobs.build.env` 從 `<environment>-build` 的 `vars.*` 讀取四項公開變數（不讀 `secrets.*`、不加入 `check_release_environment.py` 必填清單，保持未設定環境可建置並於前端 fail-closed）；`build_publish_sign_attest` 支援 `shift 3` / `"$@"`，僅 `web` 建置傳入四項 `--build-arg`，`api`／`worker`／`scheduler`、預建映像重用（`EXISTING_COUNT=4`）、Cosign 簽章／驗證與 SBOM attestation 維持不變。
   - `product_ops/deployment/deploy_cloud_run_waji.sh`：僅於 `build_publish_sign "Web"` 附加同四項 `--build-arg`（未設定時為空字串，無硬編供應者）。
2. **Live 圖磚條款可見性、點擊隔離、窄版面換行與非 production 來源文字保留**：
   - `apps/web/features/operator/network/HeatZoneMap.tsx`：
     - 新增 `safeExternalHttpUrl`（僅放行 `http:`／`https:`）；`map-boundary-config` 改用 `safeTermsUrl`；僅於 `liveTiles && safeTermsUrl` 時在可見的 `heat-zone-map-status` 顯示 `<a data-testid="heat-zone-map-terms-link">圖磚條款</a>`。
     - `handleCanvasClick` 針對 `a, button, [data-testid="heat-zone-map-status"]` 提早返回，防止點擊「圖磚條款」時被外層 `onClickCapture` 同時觸發畫布點選並呼叫 `window.location.assign`；保留畫布點選原行為。
     - live + `caption` 模式以 `<span data-testid="heat-zone-map-attribution">` 包住底圖來源文字，供 smoke 驗證未裁切與可視範圍；離線／fixture 模式（`!liveTiles`）維持原純文字輸出，不新增額外標籤。
     - `readMapBoundaryConfig`：非 production（SSR 與 client）對 `NEXT_PUBLIC_ODP_MAP_ATTRIBUTION` 改用 `||` 保留 `"ODay Plus local fixture"`，修正 Docker 未傳參數時 `ENV` 為空字串導致 `??` 覆蓋為空白的行為；**production 分支仍維持 `?? ""`（無任何 fallback）**。
   - `apps/web/features/operator/network/heatZoneMap.module.css`：
     - `.mapShell` 加入 `box-sizing: border-box; grid-template-columns: minmax(0, 1fr); width: 100%; max-width: 100%; min-width: 0;`，`.mapCanvas` 加入 `width: 100%; max-width: 100%; min-width: 0; overflow: hidden;`，避免視窗由桌機縮至 `360px`／`320px` 時 CSS Grid 鎖在 MapLibre 舊畫布寬度（`674px`）而將來源與條款推出畫面。
     - `.mapCaption` 移除 `overflow: hidden`、`text-overflow: ellipsis`、`white-space: nowrap`，改用 `box-sizing: border-box; white-space: normal; overflow-wrap: anywhere;`；`.mapCaption a` 與 `.mapStatus a` 加上 `white-space: nowrap` 與底線樣式；`.mapStatus` 加上 `box-sizing: border-box; overflow-wrap: anywhere;`。
3. **明確可選取的唯讀 Live 地圖與地址搜尋 smoke**：
   - `tests/e2e/live/playwright.live.config.ts`：預設維持 `business-ui.live.ts`；僅在明確指定 `ODP_LIVE_UI_SUITE=network-map` 時選取 `network-map.live.ts`；其他未知值 fail-closed 拋錯。保留 `workers: 1`、`retries: 0`、`trace/screenshot/video: "off"`、無 `webServer`、無 `extraHTTPHeaders`。
   - `tests/e2e/live/network-map.live.ts`：
     - 純唯讀、零請求攔截、零 fixture。
     - `requestfailed` **僅排除 `net::ERR_ABORTED`**（正常取消之在途圖磚請求），其他失敗與非 200／非圖磚 content-type 回應仍一律計入 `badTiles` 並判失敗。
     - 新增 `assertAttributionAndTermsAccessible`：同時於桌機與 `360x800` 窄版面執行 `scrollIntoView({ block: "center" })`、`scrollWidth`/`scrollHeight` 無溢位檢查、`heat-zone-map-attribution` 與 `heat-zone-map-terms-link` 每個非空 `getClientRects()` 落在畫布、各軸裁切祖先（逐軸 `clipsX`/`clipsY`）與視窗範圍內、`document.elementFromPoint` 命中連結本身，並執行 `click({ trial: true })`。
     - 驗證 `POST /api/v1/operator/network-listings/geocode/search` 結果或 502/503/504 fail-closed 狀態、圖磚／設定不可用狀態，並斷言未發出任何非搜尋寫入（例如 `/geocode/adopt`）。
   - `tests/e2e/live/business-ui.live.ts` 契約完全未變更；`tests/e2e/e2e-network-find-areas-api-binding.spec.ts` 未增刪測項（canonical `130 tests in 18 files` 維持不變）。
4. **回歸測試**：
   - `apps/web/features/operator/network/__tests__/HeatZoneMap.geometry-refresh.test.tsx`（新增附近有區域／候選點時點條款不導頁但保留畫布點選，以及非 production 空字串保留 `"ODay Plus local fixture"` 而 production 保持空白）
   - `tests/e2e/test_live_business_journeys.py`（補齊 `net::ERR_ABORTED` 過濾、裁切／命中／`trial` click 與 `360px` 窄版面檢查契約）
   - `tests/ops/test_cloud_run_live_deployment.py`
   - `tests/ops/test_deploy_workflow_contract.py`

## 交回 `#2193`（`#135`／`#136`）前置條件、可執行命令與收據要求

> **映像重用前置條件（必讀）**：`.github/workflows/deploy-dev.yml` 在同一 `release_sha` 已存在四個不可變映像時（`EXISTING_COUNT=4`）會**直接重用既有映像並略過 `docker build`**，不會重新編譯 Next.js bundle。因此四項公開變數（`NEXT_PUBLIC_ODP_MAP_TILE_URL`、`NEXT_PUBLIC_ODP_GEOCODER_URL`、`NEXT_PUBLIC_ODP_MAP_ATTRIBUTION`、`NEXT_PUBLIC_ODP_MAP_TERMS_URL`）**必須在該 `release_sha` 首次建置前（`EXISTING_COUNT=0`）設入 `<environment>-build` GitHub Environment variables**。若某 `release_sha` 在補設變數前已建置過映像，單純重跑 `deploy-dev.yml` 仍會得到舊的地圖設定，**必須改用新的 `release_sha`**。

以下環境變數由執行的 Platform/Ops／QA 於受治理環境注入，**不得**寫入憑證、金鑰或真人地址於 repo 或收據：

| 變數 | 用途 | 說明 |
| --- | --- | --- |
| `ODP_LIVE_UI_SUITE` | 明確選取套件 | 設為 `network-map`；未設時預設只跑 `business-ui.live.ts` |
| `ODP_LIVE_UI_BASE_URL` | 已核准 Web origin | 例：`https://<staging-web-origin>` |
| `ODP_LIVE_UI_PATH` | Operator 路徑 | 預設 `/operator?ws=network`（須同 origin 且以 `/operator` 開頭） |
| `ODP_LIVE_UI_USERNAME` / `ODP_LIVE_UI_PASSWORD` | 測試帳號登入資訊 | 僅透過子程序環境傳入，禁印出或落地 |
| `ODP_LIVE_MAP_EXPECT_STATE` | 預期地圖狀態 | `ready` 或 `unavailable` |
| `ODP_LIVE_MAP_GEOCODER_EXPECT` | 預期地址搜尋狀態 | `results`、`unavailable` 或 `skip` |
| `ODP_LIVE_MAP_EXPECTED_TILE_ORIGIN` | `ready` 必填 | 核准圖磚端點 origin（或含路徑前綴） |
| `ODP_LIVE_MAP_EXPECTED_ATTRIBUTION` | `ready` 必填 | 預期可見之來源標示文字 |
| `ODP_LIVE_MAP_EXPECTED_TERMS_URL` | `ready` 必填 | 預期可見之條款 `http(s)` URL |
| `ODP_LIVE_MAP_SEARCH_QUERY` | 非 `skip` 必填 | 去識別化測試地址字串 |
| `ODP_LIVE_MAP_EXPECTED_ADDRESS_SUBSTRING` | `results` 選填 | 預期候選地址片段 |
| `ODP_LIVE_MAP_UNAVAILABLE_SUBSTRING` | `unavailable` 選填 | 例：`Map tile boundary error` 或 `Live tile provider 未設定` |

```bash
# 1) Ready smoke（staging 已於首次建置前設定四項 vars 並核准部署後執行）
ODP_LIVE_UI_SUITE=network-map \
ODP_LIVE_UI_BASE_URL="https://<staging-web-origin>" \
ODP_LIVE_UI_PATH="/operator?ws=network" \
ODP_LIVE_UI_USERNAME="<operator-user>" \
ODP_LIVE_UI_PASSWORD="<operator-pass>" \
ODP_LIVE_MAP_EXPECT_STATE=ready \
ODP_LIVE_MAP_GEOCODER_EXPECT=results \
ODP_LIVE_MAP_EXPECTED_TILE_ORIGIN="https://<tile-origin>" \
ODP_LIVE_MAP_EXPECTED_ATTRIBUTION="<provider-attribution>" \
ODP_LIVE_MAP_EXPECTED_TERMS_URL="https://<provider-terms-url>" \
ODP_LIVE_MAP_SEARCH_QUERY="<de-identified-test-address>" \
npx --no-install playwright test --config tests/e2e/live/playwright.live.config.ts --reporter=line

# 2) Unavailable / outage smoke
ODP_LIVE_UI_SUITE=network-map \
ODP_LIVE_UI_BASE_URL="https://<staging-web-origin>" \
ODP_LIVE_UI_PATH="/operator?ws=network" \
ODP_LIVE_UI_USERNAME="<operator-user>" \
ODP_LIVE_UI_PASSWORD="<operator-pass>" \
ODP_LIVE_MAP_EXPECT_STATE=unavailable \
ODP_LIVE_MAP_GEOCODER_EXPECT=unavailable \
ODP_LIVE_MAP_UNAVAILABLE_SUBSTRING="Live tile provider 未設定" \
ODP_LIVE_MAP_SEARCH_QUERY="<de-identified-test-address>" \
npx --no-install playwright test --config tests/e2e/live/playwright.live.config.ts --reporter=line

# 3) 確認預設呼叫契約不受影響（只列出 business-ui.live.ts）
npx --no-install playwright test --config tests/e2e/live/playwright.live.config.ts --list
```

### 實際 staging 驗收須留存的去識別化收據欄位
- `release_sha`（40 字元實際核准部署 commit）
- `web_image` 不可變 digest（`...@sha256:...`）與 `manifest_digest`
- **`publish-images` 建置證明（必留）**：build workflow run ID/URL，顯示 `EXISTING_COUNT=0`（全新建置而非重用），且映像建置／發布 UTC 時間晚於四項 `<environment>-build` vars 的設定稽核時間
- 每次執行之 UTC `started_at`／`finished_at`、`exit_code`、遮蔽後完整命令與輸出 SHA-256 digest
- 去識別化地址搜尋結果摘要（是否取得座標／信心／correlation ID；不得含憑證、cookie、token、個人資料）
- 確認未啟用任何替代供應者／mock／fallback，且 `staging` 正式部署仍由具名人類於 GitHub environment 核准並由 Product Validation 覆核回貼 `#135`、`#136`

## 隔離驗證結果 vs 仍缺的實際 staging 證據

| 項目 | 受測 SHA | 狀態與收據 | 證據界線 |
| --- | --- | --- | --- |
| `infra/docker/web.Dockerfile` 含四項設定建置（`odp-web-map-isolated:configured-r2`，`© MapTiler © OpenStreetMap contributors`） | `ef121e3f80dc12244b4e2981a21f6bf2166c7d6a` | 通過（`2026-12-27T10:47:46Z`–`10:54:04Z`），ID `sha256:456d972a1761057ebbe1de27ba87be84ffd463cc4b482721697542b8cb592094` | 隔離本機合成值；非真實供應者端點 |
| `infra/docker/web.Dockerfile` 非 production 未傳參數建置（`odp-web-map-isolated:fixture-r2`） | `46df47af21cfebf9fc1193ce0c5ed3f32e8037fe`（TSX/JS 與 `ef121e3f80dc` 完全一致） | 通過，ID `sha256:f97bd9bce3e204a7d465143d6a3cf3c873d44c5eed479f8fb28d9dcd185d8b74`；runner 四項地圖 `env` 全為 `""`，bundle chunk 仍保留 `ODay Plus local fixture` | 隔離建置驗證；非 staging |
| `infra/docker/web.Dockerfile` 缺件建置與 `missing_config` smoke（第一輪保留參考） | `f00d6c93c6d6af9670edc8d3c0721208256854c4` | 通過，ID `sha256:3a5643566556b62e713989f97ba024389c76a4ca459b74081925025937843475`；`missing_config`（`08:06:33Z`–`08:07:04Z`，exit `0`，SHA-256 `e14d9b429959b287d66af02c744f949dfaedf2ec879ac5d4cd062a62b7c07f30`，`tile_requests=0`、`geocode_search_requests=1`） | 第一輪收據；Dockerfile 之後未變更 |
| 合成 Docker + Chromium `configured_healthy`（含桌機 + `360x800` 窄版面未裁切與 `click({ trial: true })`） | `ef121e3f80dc12244b4e2981a21f6bf2166c7d6a` | 通過（exit `0`，`2026-12-27T10:54:18Z`–`10:54:33Z`，`15.145s`，SHA-256 `b58309be522e6501bd245682c6e5a40c49ae52f623c1d426bc3a4255ea7b5af7`）；`tile_requests=9`（`delayed_tiles=6`）、`geocode_search_requests=1`、`geocode_adopt_requests=0` | `postgres:16-alpine` + loopback metadata (`GCE_METADATA_HOST`) + 合成 API／圖磚；非 staging LIVE |
| 合成 Docker + Chromium `configured_outage` | `ef121e3f80dc12244b4e2981a21f6bf2166c7d6a` | 通過（exit `0`，`2026-12-27T10:54:33Z`–`10:54:48Z`，`14.212s`，SHA-256 `f89f5a499b689023939290c96b74b88963e937a61e0363065b440fefc1e3fd71`）；`tile_requests=9`（503）、`geocode_search_requests=1`（503）、`geocode_adopt_requests=0` | 同上，合成 503 |
| 合成 Docker + Chromium `configured_tile_503_rejected_when_ready`（負向證明非 `ERR_ABORTED` 仍失敗） | `ef121e3f80dc12244b4e2981a21f6bf2166c7d6a` | 通過（預期非零 exit `1`，`2026-12-27T10:54:48Z`–`10:55:44Z`，`56.775s`，SHA-256 `ff1943acd4df658677ab3cba7783dd42ed68b6e3ecaaadbce8f55574ed8864d7`）；登入後 `tile_requests=9`（503）即拒收 | 同上 |
| 合成 Docker + Chromium `default_business_ui_isolation`（`/operator?ws=today`） | `ef121e3f80dc12244b4e2981a21f6bf2166c7d6a` | 通過（exit `0`，`2026-12-27T10:55:44Z`–`10:55:50Z`，`5.928s`，SHA-256 `33f9d054329e4ad89c8e596846bf083349aaa13f6b0c19347cace66d03f5db76`）；`tile_requests=0`、`geocode_search_requests=0`、`geocode_adopt_requests=0` | 證明預設呼叫不觸發地圖／搜尋 |
| 真實 Chromium `1280px`／`360px`／`320px` 幾何、`net::ERR_ABORTED` 與條款點擊不導頁探針 | `ef121e3f80dc12244b4e2981a21f6bf2166c7d6a` | 通過（exit `0`，`32s`）：`1280px` (`canvasW=674`, `attrLines=1`, `hitIsLink=true`)、`360px` (`canvasW=334`, `attrLines=2`, `hitIsLink=true`)、`320px` (`canvasW=294`, `attrLines=2`, `hitIsLink=true`)；`TILE_PROBE` `okCount=13, abortedCount=4, otherFailed=[]`；`TERMS_CLICK_URL_UNCHANGED=true` | 隔離本機容器；`© MapTiler © OpenStreetMap contributors` |
| `HeatZoneMap.geometry-refresh.test.tsx` | `ef121e3f80dc12244b4e2981a21f6bf2166c7d6a` | 通過（`15 passed (15)`，含點條款不導頁／保留畫布點選與非 production 空字串保留） | 單元測試 |
| `npm run typecheck --workspace=@oday-plus/web` | `46df47af21cfebf9fc1193ce0c5ed3f32e8037fe`（TS/TSX 與 `ef121e3f80dc` 相同） | 通過（exit `0`） | 靜態型別檢查 |
| `test_cloud_run_live_deployment.py -k public_map`、`test_deploy_workflow_contract.py -k public_map`、`test_live_business_journeys.py -k "network_map or live_map_suite or suite_selection"` | `ef121e3f80dc12244b4e2981a21f6bf2166c7d6a` | 通過（`7 passed`、`3 passed`、`3 passed`，exit `0`） | 離線回歸 |
| `ruff check` / `check_code_boundaries.py` | `1f8e9f1ce7978c02ab257c9be52dafe1e4ee4786`（之後僅改 CSS） | 通過（`All checks passed!` / 1784 檔無 drift） | 靜態檢查 |
| Playwright 選擇隔離與 canonical 盤點 | `1f8e9f1ce7978c02ab257c9be52dafe1e4ee4786` | 通過：預設僅 `business-ui.live.ts`、`ODP_LIVE_UI_SUITE=network-map` 僅 `network-map.live.ts`、無效值 fail-closed 拒收；`--project=chromium` 維持 `Total: 130 tests in 18 files` | 本地 CLI 檢查 |
| 真實 `staging-build` 四項 GitHub 環境變數、真實供應者圖磚／geocoder 端點、異機部署、具名人類 UAT/GO | — | **仍缺（不在本卡範圍）** | 須由 Platform/Ops、QA 與 Product Validation 於核准部署後補齊 |

（臨時 Docker 映像 `odp-web-map-isolated:configured-r2`／`fixture-r2`、容器、`/tmp` 驗證腳本與 `test-results/` 均已於驗證後清理。）
