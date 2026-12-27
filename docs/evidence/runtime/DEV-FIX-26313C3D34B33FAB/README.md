# Web 地圖公開建置設定與 Find Areas 地圖及地址搜尋驗證（隔離補件）

- Task ID：`DEV-FIX-26313C3D34B33FAB`
- 共用問題：`web-map-build-and-smoke`
- Owner：`Antigravity` · Reviewer：`Claude`
- 基準：`origin/dev`（`2d6dc66845bc7284ddd4d590bf2fd4bab32a902c`）
- 接回原卡：`ODP-EMGI-PROVIDER-ACCEPTANCE-261227`（PR `#2193`，覆核 SHA `ba76441d0c19d91f1cbbb2ce62edf000c4100754`，README `#135`／`#136` 缺件）。本任務**未修改** `#2193`、原卡或任何候選／現場設定。
- **合併時序限制（必守）**：`ODP-STAGING-ADMISSION-P10-20261226` 為 `blocked`（舊候選 `6141dc09a9b7` 已失效）；`ODP-STAGING-ADMISSION-P10-20261226-DEV`（owner：`Claude`）正在重建並重綁候選 `2d6dc66845bc7284ddd4d590bf2fd4bab32a902c`（staging core-ops build run `52066492976`）。本 PR 含非豁免路徑，**在既有 staging 部署啟動限制解除前不得合併進 `dev`**，避免再次使候選失效。

## 修改範圍

1. **公開建置期變數傳遞（無預設值／無 fallback／僅傳給 Web 建置）**：
   - `infra/docker/web.Dockerfile`：於 `builder`（`npm run build --workspace=@oday-plus/web` 前）與 `runner` 加入四項無預設值 `ARG` 與雙引號 `ENV`：`NEXT_PUBLIC_ODP_MAP_TILE_URL`、`NEXT_PUBLIC_ODP_GEOCODER_URL`、`NEXT_PUBLIC_ODP_MAP_ATTRIBUTION`、`NEXT_PUBLIC_ODP_MAP_TERMS_URL`。
   - `.github/workflows/deploy-dev.yml`：於 `jobs.build.env` 從 `<environment>-build` 的 `vars.*` 讀取四項公開變數（不讀 `secrets.*`、不加入 `check_release_environment.py` 必填清單，保持未設定環境可建置並於前端 fail-closed）；`build_publish_sign_attest` 支援 `shift 3` / `"$@"`，僅 `web` 建置傳入四項 `--build-arg`，`api`／`worker`／`scheduler`、預建映像重用（`EXISTING_COUNT=4`）、Cosign 簽章／驗證與 SBOM attestation 維持不變。
   - `product_ops/deployment/deploy_cloud_run_waji.sh`：僅於 `build_publish_sign "Web"` 附加同四項 `--build-arg`（未設定時為空字串，無硬編供應者）。
2. **Live 圖磚條款可見性**：
   - `apps/web/features/operator/network/HeatZoneMap.tsx`：新增 `safeExternalHttpUrl`（僅放行 `http:`／`https:`）；`map-boundary-config` 改用 `safeTermsUrl`；僅於 `liveTiles && safeTermsUrl` 時在可見的 `heat-zone-map-status` 顯示 `<a data-testid="heat-zone-map-terms-link">圖磚條款</a>`（離線／fixture／Package 10 模式零 DOM 變化，不更動 `findAreasPanel.module.css`）。
   - `apps/web/features/operator/network/heatZoneMap.module.css`：為 `.mapCaption a` 補 `pointer-events: auto` 與底線樣式。
3. **明確可選取的唯讀 Live 地圖與地址搜尋 smoke**：
   - `tests/e2e/live/playwright.live.config.ts`：預設維持 `business-ui.live.ts`；僅在明確指定 `ODP_LIVE_UI_SUITE=network-map` 時選取 `network-map.live.ts`；其他未知值 fail-closed 拋錯。保留 `workers: 1`、`retries: 0`、`trace/screenshot/video: "off"`、無 `webServer`、無 `extraHTTPHeaders`。
   - `tests/e2e/live/network-map.live.ts`：純唯讀、零請求攔截、零 fixture。驗證 Find Areas 地圖就緒、live 圖磚 HTTP 200（`image/*` 或 `application/octet-stream`）、可見來源標示、可見條款連結（`heat-zone-map-terms-link`）、`map-boundary-config` 附加狀態、`POST /api/v1/operator/network-listings/geocode/search` 結果或 502/503/504 fail-closed 狀態、圖磚/設定不可用狀態，並斷言未發出任何非搜尋寫入（例如 `/geocode/adopt`）。
   - `tests/e2e/live/business-ui.live.ts` 契約完全未變更；`tests/e2e/e2e-network-find-areas-api-binding.spec.ts` 未增刪測項（canonical `130 tests in 18 files` 維持不變）。
4. **回歸測試**：
   - `tests/ops/test_cloud_run_live_deployment.py`
   - `tests/ops/test_deploy_workflow_contract.py`
   - `tests/e2e/test_live_business_journeys.py`
   - `apps/web/features/operator/network/__tests__/HeatZoneMap.geometry-refresh.test.tsx`

## 交回 `#2193`（`#135`／`#136`）可執行 staging 命令與收據要求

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
# 1) Ready smoke（staging 已設定公開四項變數並核准部署後執行）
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
- 每次執行之 UTC `started_at`／`finished_at`、`exit_code`、遮蔽後完整命令與輸出 SHA-256 digest
- 去識別化地址搜尋結果摘要（是否取得座標／信心／correlation ID；不得含憑證、cookie、token、個人資料）
- 確認未啟用任何替代供應者／mock／fallback，且 `staging` 正式部署仍由具名人類於 GitHub environment 核准並由 Product Validation 覆核回貼 `#135`、`#136`

## 隔離驗證結果 vs 仍缺的實際 staging 證據

| 項目 | 狀態與收據 | 證據界線 |
| --- | --- | --- |
| `infra/docker/web.Dockerfile` 含四項設定建置（`odp-web-map-isolated:configured`） | 通過，digest `sha256:5c3d2e5f197a92519fa595e24483d2e588fce8cea81002a498438119dff4559d`；四項值（含空白 attribution）與 `heat-zone-map-terms-link` 均編譯入 `apps/web/.next/static/chunks/` 且存在於 runner `env` | 隔離本機合成值；非真實供應者端點 |
| `infra/docker/web.Dockerfile` 缺件建置（`odp-web-map-isolated:missing`） | 通過，digest `sha256:3a5643566556b62e713989f97ba024389c76a4ca459b74081925025937843475`；四項測試值皆不存在於 chunks，runner `env` 四項皆空字串 | 證明無預設值或硬編供應者 fallback |
| 合成 Docker + Chromium `configured_healthy` | 通過（exit `0`，`2026-12-27T08:01:47Z`–`08:03:59Z`，`132.845s`，output SHA-256 `eac0ff6aafd155e3939574e24b02bfa0241bef735c30acab7d141c7beecd89b8`）；`tile_requests=18`、`geocode_search_requests=1`、`geocode_adopt_requests=0`；驗證可見來源標示與可見 `heat-zone-map-terms-link` | 本機 loopback `pgserver` + 合成 HTTP server；非 staging LIVE |
| 合成 Docker + Chromium `configured_outage` | 通過（exit `0`，`2026-12-27T08:03:59Z`–`08:06:00Z`，`120.175s`，output SHA-256 `eab1a8d12dad8c66551bc8bb17a245d9723300cab79b7c30038fef2de77f4ce8`）；`tile_requests=13`（503 → `Map tile boundary error`）、`geocode_search_requests=1`（503 → `ODP-GEOCODER-UNAVAILABLE`）、`geocode_adopt_requests=0` | 同上，合成 503 |
| 合成 Docker + Chromium `default_business_ui_isolation` | 通過（exit `0`，`2026-12-27T08:06:00Z`–`08:06:30Z`，`30.165s`，output SHA-256 `939167b5d39a8c3e133e634c72be11cf3277003a930df747e8bbda671198c8ba`）；`tile_requests=0`、`geocode_search_requests=0`、`geocode_adopt_requests=0` | 證明預設呼叫不觸發地圖／搜尋 |
| 合成 Docker + Chromium `missing_config` | 通過（exit `0`，`2026-12-27T08:06:33Z`–`08:07:04Z`，`30.582s`，output SHA-256 `e14d9b429959b287d66af02c744f949dfaedf2ec879ac5d4cd062a62b7c07f30`）；`tile_requests=0`（`Live tile provider 未設定`）、`geocode_search_requests=1`（503）、`geocode_adopt_requests=0` | 同上，缺件拒絕 |
| Playwright 選擇隔離與 canonical 盤點 | 通過：`--list` 預設僅 `business-ui.live.ts`、`ODP_LIVE_UI_SUITE=network-map` 僅 `network-map.live.ts`、無效值 exit 1 fail-closed；`--project=chromium` 維持 `Total: 130 tests in 18 files` | 本地 CLI 檢查 |
| `HeatZoneMap.geometry-refresh.test.tsx` | 通過（`13 passed`，含 live 可見條款連結、`javascript:` 拒絕、離線模式不渲染） | 單元測試 |
| `ruff check` / `check_code_boundaries.py` | 通過（`All checks passed!` / 1784 檔無 drift） | 靜態檢查 |
| `test_cloud_run_live_deployment.py -k public_map`、`test_live_business_journeys.py` 聚焦測試 | 通過（`7 passed`；`4 passed` 修正註解誤判後重跑綠燈） | 離線回歸 |
| `test_deploy_workflow_contract.py`、`test_bluegreen_release.py`、`test_web_release_manifest_binding.py`、`test_acceptance_coverage.py` | 通過（exit `0`，`466` 項全數通過） | 離線回歸（原 `task-139` 因未修假 `gcloud` 格式中止，改以修正後此組完整執行 + 上列 `-k public_map` 驗收） |
| 真實 `staging-build` 四項 GitHub 環境變數、真實供應者圖磚／geocoder 端點、異機部署、具名人類 UAT/GO | **仍缺（不在本卡範圍）** | 須由 Platform/Ops、QA 與 Product Validation 於核准部署後補齊 |

（臨時 Docker 映像 `odp-web-map-isolated:configured`／`missing` 與 `test-results/` 均已於驗證後清理。）
