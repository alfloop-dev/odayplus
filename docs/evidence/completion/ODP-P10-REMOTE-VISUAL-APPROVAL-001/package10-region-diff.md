# Package 10 原稿與營運後台逐區差異表及 VDC-001～004 本機實測（ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-9）

## 1. 任務範圍、基準核對與非宣稱聲明

- **子卡**：`ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-9`（獨立開發文件交付，僅新增本檔案；未新增 Python 檔，未修改產品程式、測試、設定、收據或原卡）。
- **原卡與接回位置**：`ODP-P10-REMOTE-VISUAL-APPROVAL-001`（目前狀態維持 `blocked`；原候選 PR #2037 不動）。
- **分支與基準**：`task/ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-9`，基準 commit `95fca5528a`（已驗證包含 `53c45e9411`，即 PR #2082 `ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-8`）。
- **重複工作預檢（已完成）**：
  - `origin/dev` 上 `docs/evidence/completion/ODP-P10-REMOTE-VISUAL-APPROVAL-001/package10-region-diff.md` 不存在（僅既有 `generated-visual-receipt.json` 與 `generated-visual-receipt.md`）。
  - 開啟中 PR（#2104、#2070、#2037、#1950、#1891）與進行中任務皆無相同差異表工作。
- **明確非宣稱**：
  - **未執行 `verify_automated`**，**未宣稱 F11、tier0、tier1 或 tier2 任何項目通過**。
  - **未連線 Staging 或正式環境**、未部署、未觸發任何 GitHub workflow。
  - 本機隔離環境擷取一律標示 **`LOCAL`**，**不能代替 Staging 驗收**。
  - 本文件與提交不含任何截圖、帳號密碼、token、cookie、邀請連結或個資；所有截圖與暫存腳本僅存於 worker scratch 目錄。
  - 本卡未修改任何產品程式或測試。

---

## 2. 輸入雜湊核對、擷取環境與重產指令

### 2.1 Package 10 原稿基線

| 項目 | 值 |
|---|---|
| 原稿 HTML 路徑 | `docs_archive/00_source_zips/operator_console/r7-20260720-package-10/extracted/Oday Plus Operator Console.dc.html` |
| SHA-256（已實測核對） | `cc4e6ae97462bc99b1c2353c792cb3bec40d51a6c5efcfde165e5f47105e661d`（與任務要求完全相符） |
| 擷取方式 | 本機 Python HTTP server 唯讀提供該 `extracted/` 目錄；Headless Chromium（`chromium-1228`）以 route fulfill 從本機 `node_modules` 供應 `react@18.3.1` / `react-dom@18.3.1` UMD（阻擋所有外部 CDN 請求），於 `390×900`、`1024×900`、`1440×900` 擷取。 |
| 原稿角色切換 | 依原稿 `this.ALLOW`（line 3018）：`ops` 僅含 `today`/`ops`/`govern`；`mkt`（行銷經理）解鎖 `growth`；`netmgr`（展店主管）解鎖 `network` 與 `#intake/IN-3003`。 |

| 原稿截圖檔名（未入庫） | 寬度 | `scrollW / innerW` | 溢位 | TopNav 高度 | SHA-256 |
|---|---:|---:|---:|---:|---|
| `proto_operator_390px.png` | 390 | `492 / 390` | `+102px` | `127px` | `6fbd3f6e4aa38270f777ed381432b7cdf312c1b8cb2eab2b7b81c2070c7dadea` |
| `proto_operator_1024px.png` | 1024 | `1024 / 1024` | `0px` | `91px` | `749f0d54d9924e7486226cbca1f731b7b701ab35b3ac937253f40258983cb67b` |
| `proto_operator_1440px.png` | 1440 | `1440 / 1440` | `0px` | `53px` | `286c2b54b63eaa059064fc9afd107d071db71ced4a1ff5abcc96c3121f2de7e0` |
| `proto_store_390px.png` | 390 | `680 / 390` | `+290px` | `127px` | `4cf5a8fdb880357b67f7c1119bcf6e650888be7a6e40a6d785aaa3cd4cf3f140` |
| `proto_store_1024px.png` | 1024 | `1024 / 1024` | `0px` | `91px` | `e3809ee384b90e85f2958d343281b8d456a6753fb8027acc4bb4482ad29b02db` |
| `proto_store_1440px.png` | 1440 | `1440 / 1440` | `0px` | `53px` | `38213a7fd34d8df2dfc4e58df76a7397be9bc61c22555f2daa9f29c31408b321` |
| `proto_growth_390px.png` | 390 | `620 / 390` | `+230px` | `127px` | `abb170d71ab925bf8aa86ec95ffaf576e981473bd913528fdb80eddc9494e728` |
| `proto_growth_1024px.png` | 1024 | `1024 / 1024` | `0px` | `91px` | `525d9953c5c8d5d7aaddef36aacf5e457494b9297fbe8f0fa3966b1d54645f06` |
| `proto_growth_1440px.png` | 1440 | `1440 / 1440` | `0px` | `53px` | `8790efbd2be60a957dae8da4c6efff09e3bbc4fc6ad2ecb07c118f600feb1ce4` |
| `proto_network-radar_390px.png` | 390 | `492 / 390` | `+102px` | `127px` | `af68d6c9e42237050ed9f8105655decc2ef6210c06bbdb7d1ddf29f7d96422e0` |
| `proto_network-radar_1024px.png` | 1024 | `1024 / 1024` | `0px` | `91px` | `3a05a62f09a562c43bf1458dfa3e43852b02fd13f6d6cfa6baa5ec5c93133875` |
| `proto_network-radar_1440px.png` | 1440 | `1440 / 1440` | `0px` | `53px` | `ab47eaf2359c1998bc6c4249872c6866abb92bfb21ef1392fd03b0915bdd2cd4` |
| `proto_govern_390px.png` | 390 | `586 / 390` | `+196px` | `127px` | `c4510fb31630b5d06cb0c9e055561b19a47d8254edad6246884aef4589c0d83b` |
| `proto_govern_1024px.png` | 1024 | `1024 / 1024` | `0px` | `91px` | `91c89a41cb7fd1932072218162d442ef1d30788a2e3c6e8fdd4aba9ee885261d` |
| `proto_govern_1440px.png` | 1440 | `1440 / 1440` | `0px` | `53px` | `169407802d6daf19198332df6c55c98825fa205988fc352908e0dec03512c777` |
| `proto_intake-detail_390px.png` | 390 | `492 / 390` | `+102px` | `127px` | `f49e63094a86f63aca1b3d910a09b37b209d15b02abcaebd9a2f97094aa79ccb` |
| `proto_intake-detail_1024px.png` | 1024 | `1024 / 1024` | `0px` | `91px` | `de5a09c7e3e188784fceab4bf0dff1fabf5063867c33faece78a5babe9be766c` |
| `proto_intake-detail_1440px.png` | 1440 | `1440 / 1440` | `0px` | `53px` | `539b723340fca2f3d3ee5623be7586465acfa1b837ab6c3d1fe28ccfff8d9c33` |

> 重產原稿截圖指令（於 repo 根目錄、`npm ci` 完成後）：
> ```bash
> .venv/bin/python -m http.server 18123 --bind 127.0.0.1 \
>   --directory "docs_archive/00_source_zips/operator_console/r7-20260720-package-10/extracted" &
> PLAYWRIGHT_BROWSERS_PATH=/home/lupin/.cache/ms-playwright \
>   PROTO_PORT=18123 PROTO_OUT_DIR="$ORCH_SCRATCH_DIR/proto-captures" \
>   node "$ORCH_SCRATCH_DIR/scripts/capture_prototype.mjs"
> ```
> 備註：原稿未設獨立 `tab=listings` 畫面（`物件雷達` 即為對應原稿畫面）。

### 2.2 Staging 唯讀截圖（Staging #1432，期望 SHA `c5ace8df081bad585bdd837aecd5b87a5a8dd274`）

- **目錄**：`/home/lupin/odayplus/.odp_data/release/full-uat-current-dev-20261203/dec20-vm-chromium-visual-and-uat/staging-p10-business/`
- **唯讀驗證**：作業前後皆以 `sha256sum` 核對全數 21 檔，與 [`generated-visual-receipt.md`](generated-visual-receipt.md) 第 6 節完全一致（**0 mismatch**，前後 `diff -u` 為空）。
- **重要環境事實**：
  - `release_identity` HTTP **504**（`WEB_API_UPSTREAM_TIMEOUT`），故 `api_release_sha: null`、`web_release_sha: null`（實際部署版本未經讀回確認）。
  - `bootstrap_check` HTTP 200，`allowedWorkspaces: ["today", "store", "growth", "network", "govern"]`（非平台管理員營運角色 `stg-p10-ops-tqckx0`）。
  - `network-radar` 與 `network-listings` 共 6 個 slot（390/1024/1440）皆受 `/api/v1/operator/network-scoring` **HTTP 503** 影響，**不得判為相符**。
  - `/intake/:intakeId` 因 `discovered_intake_case.links` 為空，**Staging 缺件（0 張截圖）**。

### 2.3 LOCAL 本機隔離截圖（`origin/dev` `95fca5528a`，一律標示 **`LOCAL`**）

- **環境 A（6 條 `/operator*` 路由）**：
  - API：`apps.api.oday_api.main:app` 綁定 `127.0.0.1:18099`。
  - Web：`npm run dev --workspace=@oday-plus/web -- -p 13100`，`ODP_DATA_BINDING_MODE=fixture`、`ODP_DEPLOY_ENV=e2e`、`ODP_E2E_MODE=true`、`ODP_PRODUCT_MODE=poc`（虛構資料，無外網、非 Staging）。
  - **角色分工（皆非平台管理員）**：依 `apps/web/features/operator/navigation.tsx:64-95`，fixture 模式下 `ops-lead` 僅允許 `["today", "store", "govern"]`（與原稿一致）。
    - `operator`、`store`、`govern`：`ops-lead`（營運主管）。
    - `growth`：`marketing-manager`（行銷經理）。
    - `network-radar`、`network-listings`：`expansion-manager`（展店經理）。
    - （另附記錄：在 `ops-lead` 下直開 `?ws=growth` 或 `?ws=network&tab=radar` 會安全退回 `Today`。）
  - **備註**：本機 `fixture/e2e` 未登入 cookie session 模式下，背景檢查 `GET /auth/session` 會回 HTTP 401（`console_errors` 來自此項，**無任何 `network-scoring` 503**）。
  - **退役端點實測**：`POST /api/v1/operator/network-listings/intake/submit` 在 `95fca5528a` 回傳 **HTTP 422** `LEGACY_URL_CREATE_RETIRED: use POST /api/v1/canonical-intakes with an explicit reason and scope`（`modules/opsboard/application/network_listings.py:2723`）。
- **環境 B（`/intake/:intakeId`）**：
  - 暫存 Docker 容器 `postgis/postgis:16-3.5`（綁定 `127.0.0.1:15432`，DB `odp_score_browser_dev9`，作業結束已移除）。
  - API：repo 既有 `tests.support.intake_score_browser_server:app`（`127.0.0.1:38299`，`ODP_SCORE_BROWSER_MODE=isolated-synthetic`），透過 `POST /_synthetic/scenarios` 建立 `retained_history: "possible-match"` 虛構案例（`intake_id: e9d0f0e0-d38e-45a7-a987-91c6153a626b`）。
  - Web：`127.0.0.1:38300`（`expansion-manager` 非管理員角色）。

| LOCAL 截圖檔名（未入庫） | 來源角色 | 寬度 | `scrollW / innerW` | 無標籤按鈕 | SHA-256 |
|---|---|---:|---:|---:|---|
| `local_operator_390px.png` | `ops-lead` | 390 | `390 / 390` | 0 | `5a56332e1ea8439f7bd2230d480a1e14f124aea48bd479655938624e9c1d26a9` |
| `local_operator_1024px.png` | `ops-lead` | 1024 | `1024 / 1024` | 0 | `0604fbf240971eabb6e181b9eb91992d1637de4e9095f8e038acf3440fccfa07` |
| `local_operator_1440px.png` | `ops-lead` | 1440 | `1440 / 1440` | 0 | `63043a6b350788efb010f9b748f20a5f17932960f13903e1f416190efa99f022` |
| `local_store_390px.png` | `ops-lead` | 390 | `390 / 390` | 0 | `7b1b868f9ca130eb55a2a3f48f20211f12ae8c7b066a41682961d34778cde440` |
| `local_store_1024px.png` | `ops-lead` | 1024 | `1024 / 1024` | 0 | `94938cc71d2a006ff74f80e51a0de728fa1d6e89b18e78c2b5a6504a1b03bb2e` |
| `local_store_1440px.png` | `ops-lead` | 1440 | `1440 / 1440` | 0 | `037c825a09cd0da492cee3f4f95f705eed61220f26dfe6e8450c20c4665ca029` |
| `local_growth_marketing-manager_390px.png` | `marketing-manager` | 390 | `390 / 390` | 0 | `50d79b6485e32592815b99f2332c388cf55ddff02e36cbb07eb06a3f8fc6c761` |
| `local_growth_marketing-manager_1024px.png` | `marketing-manager` | 1024 | `1024 / 1024` | 0 | `99144e6ca323781f86ce5886055f132ffc069a7a2666826980c50c1f91ac6723` |
| `local_growth_marketing-manager_1440px.png` | `marketing-manager` | 1440 | `1440 / 1440` | 0 | `8495882d2aab91cd053893606f2b0f14f8e0c599927630ec40a2f674bec39982` |
| `local_network-radar_expansion-manager_390px.png` | `expansion-manager` | 390 | `390 / 390` | 0 | `e6d459ce3777c5905fa915dbcc65fe77183262f185c36a38c4af68c192bcf9a3` |
| `local_network-radar_expansion-manager_1024px.png` | `expansion-manager` | 1024 | `1024 / 1024` | 0 | `913832dba72010b4aaec48e5c45b0c8c747e23e576e0023d8ac53c3b31415d91` |
| `local_network-radar_expansion-manager_1440px.png` | `expansion-manager` | 1440 | `1440 / 1440` | 0 | `23ced13357fd463f9fa73f5dee25ed28ed0cd7d01ac01607e617e9c95d4eaeaf` |
| `local_network-listings_expansion-manager_390px.png` | `expansion-manager` | 390 | `390 / 390` | 0 | `e6d459ce3777c5905fa915dbcc65fe77183262f185c36a38c4af68c192bcf9a3` |
| `local_network-listings_expansion-manager_1024px.png` | `expansion-manager` | 1024 | `1024 / 1024` | 0 | `913832dba72010b4aaec48e5c45b0c8c747e23e576e0023d8ac53c3b31415d91` |
| `local_network-listings_expansion-manager_1440px.png` | `expansion-manager` | 1440 | `1440 / 1440` | 0 | `23ced13357fd463f9fa73f5dee25ed28ed0cd7d01ac01607e617e9c95d4eaeaf` |
| `local_govern_390px.png` | `ops-lead` | 390 | `390 / 390` | 0 | `9d8b35e74770cf306da413b5bb618c2c03cd0caf3efa619c0c415d4101badcbc` |
| `local_govern_1024px.png` | `ops-lead` | 1024 | `1024 / 1024` | 0 | `e642158792620b007b78c20a77de60d8ba77e07d6842cc701edccacf761b2146` |
| `local_govern_1440px.png` | `ops-lead` | 1440 | `1440 / 1440` | 0 | `c747eaaf7435e411f663e47ca50bdbbf35a59cb26f4b4d790ce48746539ec9f5` |
| `local_intake-detail_390px.png` | `expansion-manager` | 390 | `390 / 390` | 0 | `af926227a6c2f0d732af56fb91e742dcc70635ec027064239dc4fe9fef7617e0` |
| `local_intake-detail_1024px.png` | `expansion-manager` | 1024 | `1024 / 1024` | 0 | `866a9bfd3a1830d817d71207e4867b621198858bdb4ca5d5399011dc3f8f0a87` |
| `local_intake-detail_1440px.png` | `expansion-manager` | 1440 | `1440 / 1440` | 0 | `1be0c5a1631910d3c9a538381aed7a2cb607a84b73945b413e89c9f87ed26459` |

> 重產 `LOCAL` 截圖指令（皆在隔離 loopback port 執行）：
> - 環境 A：`.venv/bin/python -m uvicorn apps.api.oday_api.main:app --host 127.0.0.1 --port 18099` + `ODP_API_BASE_URL=http://127.0.0.1:18099 ODP_DATA_BINDING_MODE=fixture ODP_DEPLOY_ENV=e2e ODP_E2E_MODE=true ODP_PRODUCT_MODE=poc npm run dev --workspace=@oday-plus/web -- -p 13100`，執行 `capture_local.mjs` 與 `capture_local_role_routes.mjs`。
> - 環境 B：`docker run -d --rm -e POSTGRES_USER=postgres -e POSTGRES_PASSWORD=<LOCAL_EPHEMERAL_PG_PASS> -e POSTGRES_DB=odp_score_browser_dev9 -p 127.0.0.1:15432:5432 postgis/postgis:16-3.5` + `uvicorn tests.support.intake_score_browser_server:app --port 38299` + Next.js web `--port 38300`，執行 `capture_local_intake.mjs`。

---

## 3. 逐區差異總表（7 條 `REQUIRED_VISUAL_ROUTES` × 3 寬度 × 7 區塊）

> **分類詞彙（嚴格四類）**：`產品缺陷`、`已核准的設計變更`（須附來源文件或 PR，查無依據改列`無法判定`）、`資料不同`、`無法判定`。
> **來源隔離原則**：每一列皆嚴格分開 **Staging（`c5ace8df`，實際 `release-identity` 504 未讀回）** 與 **LOCAL（`95fca5528a` 本機隔離建置）** 兩欄與其 SHA-256，不混為同一結論。

### 3.1 共通頂部導覽與橫幅（所有路由皆適用，390 / 1024 / 1440）

| 寬度 | 區塊 | 原稿（`cc4e6ae9`） | Staging（`c5ace8df`）差異與分類 | LOCAL（`95fca5528a`）差異與分類 | 判定依據 |
|---|---|---|---|---|---|
| 1440 | 導覽列 | `Top Navigation`（53px 單列）：`POC DEMO · R7`、5 頁籤（未授權加 `限`）、搜尋框（無 `⌘K`）、`通知 4`、`待核准 4`（無 `任務中心`）、角色選單、獨立 `登出` | **Staging**：`STAGING` badge、`⌘K` 按鈕、`任務中心 2`、登出收進角色選單。**分類**：環境 badge／登出收納為 `已核准的設計變更`；新增 `任務中心` 為 `無法判定` | **LOCAL**：`E2E` badge、`⌘K` 按鈕、`任務中心`、登出收進角色選單；53px 單列。**分類**：環境 badge／登出收納為 `已核准的設計變更`；新增 `任務中心` 為 `無法判定` | PR #1432（`aa3705ec5a` / `a3c45875cd`、`f75cf5fafe`）明確記載環境 badge 取代 POC badge、登出／管理後台收進使用者選單、桌面單列 53px；未查獲 `任務中心` 單獨核准文件 |
| 1024 | 導覽列 | 91px 兩列換行；整頁 `0px` 溢位 | **Staging**：brand+nav 同列、actions 折行（0px 溢位）。**分類**：`已核准的設計變更` | **LOCAL**：同上（0px 溢位）。**分類**：`已核准的設計變更` | PR #1432（`operator.module.css:2362-2383`）`<=1240px` 統一 reflow |
| 390 | 導覽列 | `127px` 高；整頁寬 `492–680px`（`+102～+290px` 水平溢位），第 5 頁籤與右側動作被推出畫面 | **Staging**：整頁 `0px` 溢位，但 `.workspaceNav` 內第 5 頁籤 `治理稽核 GOVERN` 於 `scrollLeft=0` 被右緣裁切（顯示 `治理 / GOVE`）。**分類**：`已核准的設計變更`（附可發現性提醒） | **LOCAL**：整頁 `0px` 溢位，`nav` 內寬 `366px` / 內容 `404px`，第 5 頁籤 `L=339.6..R=415.6`（裁切 `37.6px`）；鍵盤聚焦後 `onFocus` 自動捲至 `scrollLeft=38`（`visibleAfterFocus=true`）。**分類**：`已核准的設計變更`（整頁無溢位滿足 VDC-002；第 5 頁籤可捲動與聚焦顯現，見第 4.1 節） | PR #1432（`operator.module.css:2376-2381`）與 `OperatorConsole.tsx:1435-1445`（`ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-2`） |
| 全寬度 | 橫幅／地標 | 黃底 `POC Demo` 橫幅 + `重設示範資料`（原稿無 landmark） | **Staging**：綠點 `Live API 目前顯示的是經驗證的正式營運資料。` + `重設視角`。**分類**：文案為 `資料不同`；landmark 結構見 LOCAL | **LOCAL**：`Local fixture mode`（環境 A）／`開發／驗收 API 資料`（環境 B）；axe 掃出 `.operator_pocBanner`（`OperatorConsole.tsx:1606-1615`）位於 `<header>` 與 `<main>` 之外，觸發 `region`（moderate: 2 nodes）。**分類**：`產品缺陷` | WCAG 2.2 AA / REVIEW_003 `VDC-003`（所有內容須位於 landmark 內）；詳見第 6 節 D-05 |
| 全寬度 | 導覽列文字對比 | 深藍底 `#181E38` 配小字 `#7A83AC` | **Staging**：視覺外觀相近，未在該次 run 執行 axe 對比度掃描。**分類**：`無法判定` | **LOCAL**：axe 掃出 `color-contrast`（serious），包含 `.workspaceNavItem small`（`#7a83ac`、`operator.module.css:172`）與 `.pocBannerAction`（`#9a7a2a`、`operator.module.css:811`）。**分類**：`產品缺陷` | REVIEW_003 `VDC-003` 明確要求通過 WCAG 2.2 AA 對比度（4.5:1）；詳見第 6 節 D-04 |

---

### 3.2 路由 1：`/operator`（`Today 今日工作`）

- **Staging 截圖 SHA-256**：390 `7f701251840986d437468bcdea7d87be87313f1950f275c8bc8dc35a9f6e3458` ｜ 1024 `877735f53fe3f588b64614d0ed8fb274f1f0688330daaaac818d10792bd2efab` ｜ 1440 `8761c94d45e704ddec13e82d37d179ece179298bc034a67fd7b4a0026268a337`
- **LOCAL 截圖 SHA-256**：390 `5a56332e1ea8439f7bd2230d480a1e14f124aea48bd479655938624e9c1d26a9` ｜ 1024 `0604fbf240971eabb6e181b9eb91992d1637de4e9095f8e038acf3440fccfa07` ｜ 1440 `63043a6b350788efb010f9b748f20a5f17932960f13903e1f416190efa99f022`

| 區塊 | 寬度 | 原稿區塊（`Today 今日工作`） | Staging `c5ace8df` 結果與分類 | LOCAL `95fca5528a` 結果與分類 | 判定依據 |
|---|---|---|---|---|---|
| 標題列 | 390/1024/1440 | `晚安，林承翰 — 營運主管`、12 門市、日期、`Demo 視角` | 顯示 `早安，營運主管 — 營運主管`、0 stores、`目前視角：營運主管`。分類：`資料不同` | 顯示 `早安，林承翰 — 營運主管`、12 門市、fixture 日期。分類：`資料不同` | 帳號／資料集與時段問候語不同 |
| 篩選 | 390/1024/1440 | 無獨立篩選列（僅 6 張 KPI 卡導向） | 同原稿無獨立篩選列。分類：無差異 | 同原稿無獨立篩選列。分類：無差異 | 實測截圖核對 |
| 清單（KPI + 今天最需要處理） | 390/1024/1440 | 6 張 KPI 卡 + 6 筆中文 mock Issue（含狀態 pill、Owner、前往按鈕） | 6 張 KPI 卡皆為 `0`；清單顯示 2 筆 `external-fetch:listing.partner_feed:blocked:...` 英文標題，`listing...` badge 截斷。分類：`資料不同`（內容）；長 ID badge 截斷為 `無法判定` | 6 張 KPI 卡（部分 `—` 顯示「資料尚未備妥」誠實缺值）+ 6 筆 fixture 項目（含 `SLA 1h`、`New`、`Draft`、`Review`）。分類：`資料不同` | 實測截圖比對；未見 badge 截斷規格核准 |
| 詳情（右側三卡） | 390/1024/1440 | `需要你決策`、`門市風險快照`（12 門市示意圖）、`最近動態 AUDIT FEED` | 含 `需要你決策`（空）、`門市風險快照`（0 門市）、`最近動態 AUDIT FEED`（6 筆登入／權限稽核）。分類：`資料不同` | 含 `需要你決策`（4 筆英文 pending 卡）與 `門市風險快照`（4 門市散點圖）。分類：`資料不同` | 實測截圖比對 |
| 對話框 | 390/1024/1440 | `Notifications`、`Role Switch Menu` | 未在該次截圖開啟（不宣稱）。分類：`無法判定` | 實測 `⌘K` Command Palette 開啟與 Escape 關閉後焦點正確返回 trigger（`cmdFocusReturned=true`）。分類：通過焦點返回（無新增缺陷） | Step 4A 互動實測 |
| 操作按鈕 | 390/1024/1440 | `進行核准 →`、`完成 Triage →`、`重設示範資料` | 顯示 `前往處理 →`、`重設視角`；`vdc_003` 該次全流程記 `unlabeledButtons: 1`（未附 selector）。分類：`無法判定`（詳見第 4.2 節） | 顯示 `前往處理 →`、`Open Govern →`、`重設視角`；**0 個無標籤按鈕**；axe `color-contrast`（12–28 nodes）。分類：`產品缺陷`（對比度，D-04） | Step 4A DOM 稽核與 axe |

---

### 3.3 路由 2：`/operator?ws=store`（`Store Ops 門市營運`）

- **Staging 截圖 SHA-256**：390 `4fb161e2b8a163d305649ca0889ec17a5e6a6568ff82e28b7e371d89d8cb13e9` ｜ 1024 `d5598119aa97ee026314d63c65819c08f4d99c640ae850ddaa48597b209f5f3e` ｜ 1440 `16f15b4e0bf4db1a997ab6c2e17c24ec50e1bc797873efc280a70d7aa9b22f0a`
- **LOCAL 截圖 SHA-256**：390 `7b1b868f9ca130eb55a2a3f48f20211f12ae8c7b066a41682961d34778cde440` ｜ 1024 `94938cc71d2a006ff74f80e51a0de728fa1d6e89b18e78c2b5a6504a1b03bb2e` ｜ 1440 `037c825a09cd0da492cee3f4f95f705eed61220f26dfe6e8450c20c4665ca029`

| 區塊 | 寬度 | 原稿區塊（`Store Ops 門市營運`） | Staging `c5ace8df` 結果與分類 | LOCAL `95fca5528a` 結果與分類 | 判定依據 |
|---|---|---|---|---|---|
| 標題列／全店四燈摘要 | 390/1024/1440 | `門市營運` 標題 + 四燈卡（3/8/14/52）+ 主要異常來源長條 + `TREND vs 昨日` | 渲染 `尚無資料 / 目前沒有營運資料` empty gate（Staging #1432 無門市資料），**未見四燈摘要**。分類：`資料不同` | 渲染完整四燈卡（0/0/0/0 + `另有 3 家指標資料未取得`）、來源長條、`TREND · API SNAPSHOT`；axe 掃出 `<i aria-label="...%">` 觸發 **`aria-prohibited-attr`（serious: 4 nodes）**。分類：缺值顯示為 `資料不同`；`<i aria-label>` 為 **`產品缺陷`**（D-02） | `DesignAlignedWorkspaces.tsx:1363` |
| 篩選 | 390/1024/1440 | 快速篩選 6 鈕 + 搜尋框 + 狀態/來源 chips | 空資料 gate 無篩選列。分類：`資料不同` | 6 顆快速篩選鈕 + 搜尋框 + 狀態/來源 chips 皆齊備，390px 自動折行無溢位。分類：無重大版面缺陷 | 實測截圖核對 |
| 清單 | 390/1024/1440 | 左欄 300px Issue 列表（中文 mock） | 空資料 gate 無清單。分類：`資料不同` | 左欄 Issue 列表完整呈現（英文 fixture 標題 + 中文標籤 + `4135h 23m overdue`）。分類：`資料不同` | 實測截圖核對 |
| 詳情（8 階段 stepper + 證據融合） | 390/1024/1440 | 中欄標題、8 階段 stepper、門市資訊條、證據融合 6 卡 | 空資料 gate 無詳情。分類：`資料不同` | 完整 8 階段 stepper、門市條（不可用誠實缺值）、證據融合卡（`影像內容不可用`）；390px axe 掃出 `.progress` `<ol>` 觸發 **`scrollable-region-focusable`（serious: 1 node）**。分類：缺值為 `資料不同`；stepper 可捲動未可聚焦為 **`產品缺陷`**（D-03） | `DesignAlignedWorkspaces.tsx:1522` |
| 對話框 | 390/1024/1440 | Triage / Assign / Create Action / Outcome Review / Escalate / Camera Purpose / Reply Review / Transfer / Field Report Drawer | 空資料 gate 無對話框觸發入口。分類：`無法判定` | 既有 `operator-store-ops-parity.spec.ts` 已包含於 `55 passed` 結果（第 5 節）。分類：見第 5 節 | Step 5.4 |
| 操作按鈕 | 390/1024/1440 | 右欄 `ACTION RAIL`（`完成 Triage`、`升級`）+ `AUDIT TIMELINE` | 空資料 gate 僅 `重新載入`、`技術資訊`。分類：`資料不同` | 右欄 `ACTION RAIL`（`完成 Triage`、`回覆審查`、`更多動作`）+ `AUDIT TIMELINE`；`unlabeled=0`；axe `color-contrast`（30–35 nodes）。分類：按鈕結構相近；對比度為 `產品缺陷`（D-04） | Step 4A 稽核 |

---

### 3.4 路由 3：`/operator?ws=growth`（`Growth 營收成長`）

- **Staging 截圖 SHA-256**：390 `e35f8d0e21cef9fad85611c5897fcfd201b4d887691d3fa5007913b88bea2014` ｜ 1024 `cd35a87ea151429f5b3eacf061be9ebb92039fcb097d45d8ee1e5c774f7cc660` ｜ 1440 `5bde9c927a4ef396e82c362b4058d92cb80675a81a0f508efb6f6b793e81c9e8`
- **LOCAL 截圖 SHA-256**（`marketing-manager` 非管理員角色）：390 `50d79b6485e32592815b99f2332c388cf55ddff02e36cbb07eb06a3f8fc6c761` ｜ 1024 `99144e6ca323781f86ce5886055f132ffc069a7a2666826980c50c1f91ac6723` ｜ 1440 `8495882d2aab91cd053893606f2b0f14f8e0c599927630ec40a2f674bec39982`

| 區塊 | 寬度 | 原稿區塊（`Growth 營收成長`） | Staging `c5ace8df` 結果與分類 | LOCAL `95fca5528a` 結果與分類 | 判定依據 |
|---|---|---|---|---|---|
| 標題列 | 390/1024/1440 | `營收成長` 標題與副標 | 渲染 `尚無資料 / 目前沒有營運資料` empty gate。分類：`資料不同` | 顯示 `營收成長` + 副標 + `FRESH · 2026-07-09 14:20 · model growth-uplift-v1.4.0`，但以 `<div className={g.headerTitle}>` 呈現而非 `<h1>`，axe 掃出 `page-has-heading-one`（moderate: 1）。分類：`產品缺陷`（D-06） | `GrowthWorkspace.tsx:323` |
| 建立入口（3 卡） | 390/1024/1440 | `建立離峰促銷`、`建立會員召回`、`建立 PriceOps 測試` | 空資料 gate 未顯示。分類：`資料不同` | 3 張卡片文案與結構完整對應，390px 自動單欄堆疊無溢位。分類：相符（LOCAL，不代表 Staging） | 實測截圖核對 |
| 篩選與子頁籤 | 390/1024/1440 | 3 頁籤（`活動與機會`、`會員分群`、`PriceOps 定價`）+ 左欄類型/狀態篩選 | 空資料 gate 未顯示。分類：`資料不同` | 3 頁籤 + `+ 新增 Growth Action` + 類型/狀態篩選完整對應。分類：相符（LOCAL） | 實測截圖核對 |
| 清單（活動卡） | 390/1024/1440 | 洗衣業 mock 活動卡（`GRW-201`、`GRW-202`...） | 空資料 gate 未顯示。分類：`資料不同` | 顯示 fixture 餐飲活動（`都會晚餐套餐調價活動`、`宵夜外送費試點活動`、`未提供百分比`），**且 `<Link aria-selected>` 觸發 axe `aria-allowed-attr`（CRITICAL: 5 nodes）**。分類：文案差異為 `資料不同`；`aria-selected` 置於 `<a>` 為 **`產品缺陷`**（D-01） | `GrowthWorkspace.tsx:787-795` |
| 詳情（右欄） | 390/1024/1440 | 8 階段 stepper + AI 建議 + 指標 + 衝突檢查 | 空資料 gate 未顯示。分類：`資料不同` | 結構對應完整（`待判定成效`、8 階段 stepper、`AI 建議`、`PriceOps 來源 rec-9001`、Audit）。分類：`資料不同` | 實測截圖核對 |
| 對話框 | 390/1024/1440 | `Dialog Growth Draft Builder`、`Dialog Growth Outcome` | 空資料 gate 無觸發入口。分類：`無法判定` | 既有 parity spec（`operator-growth-builder-parity`、`operator-growth-outcome-parity`）已跑；`growth-selection-parity` 於 1024/390 逾時失敗（見第 5 節）。分類：`無法判定`（待釐清 5s 逾時） | Step 5.4 |
| 操作按鈕 | 390/1024/1440 | `建立活動草稿` | 空資料 gate 僅 `重新載入`、`技術資訊`。分類：`資料不同` | 顯示 `判斷成效`、`重新整理判定`；`unlabeled=0`；axe `color-contrast`（22–23 nodes）。分類：按鈕名稱完整；對比度為 `產品缺陷`（D-04） | Step 4A 稽核 |

---

### 3.5 路由 4：`/operator?ws=network&tab=radar`（`Network 展店與店網 — 物件雷達`）

> [!WARNING]
> **Staging #1432 本路由全 3 寬度（slots 9–11）皆發生 `/api/v1/operator/network-scoring` HTTP 503（各 1 筆 console error），嚴禁判為「相符」。**

- **Staging 截圖 SHA-256（受 503 影響）**：390 `3b2ce98dc109aaba7d1569022526e6810d349050d31c911d47fcc61e90f84d05` ｜ 1024 `8dd73bde8d0b09b29ce319f507d586b92ba44663f8d6d9ca960394f764036f3c` ｜ 1440 `e2a7e476b8e0ae87149bead7a6687f66ca85711bf16eef729755ac22ff8b6ef5`
- **LOCAL 截圖 SHA-256**（`expansion-manager` 非管理員角色，無 503）：390 `e6d459ce3777c5905fa915dbcc65fe77183262f185c36a38c4af68c192bcf9a3` ｜ 1024 `913832dba72010b4aaec48e5c45b0c8c747e23e576e0023d8ac53c3b31415d91` ｜ 1440 `23ced13357fd463f9fa73f5dee25ed28ed0cd7d01ac01607e617e9c95d4eaeaf`

| 區塊 | 寬度 | 原稿區塊（`Network 物件雷達` / `URL 收件佇列`） | Staging `c5ace8df`（**受 503 影響**） | LOCAL `95fca5528a`（`expansion-manager`） | 判定依據 |
|---|---|---|---|---|---|
| 標題列 + Stepper | 390/1024/1440 | `展店與店網` + 4 KPI + 6 步 Expansion Flow Stepper | **受 `network-scoring` 503 影響**，6 步全顯示 `未確認` 與黃色提示；不得判相符。分類：`產品缺陷`（503，見原卡外部阻塞） | 標題使用 `<h2>展店與店網</h2>` 而非 `<h1>`（axe `page-has-heading-one` moderate: 1）；6 步誠實顯示 `HZ-01` / `L-2024` / `缺資料`。分類：`<h2>` 為 **`產品缺陷`**（D-06） | `NetworkFindAreasWorkspace.tsx:2987`；`generated-visual-receipt.md` 第 4.1 節 |
| 子頁籤 | 390/1024/1440 | **7** 個頁籤（無 `空間治理 Merge & Split`） | **受 503 影響**；另多第 8 頁籤 `空間治理 Merge & Split`。分類：`已核准的設計變更`（第 8 頁籤，仍須重驗 503） | 含第 8 頁籤 `空間治理 Merge & Split`（`NETWORK_TAB_IDS` 含 `composition`）。分類：`已核准的設計變更`（`1e37cf996e` `ODP-HZ006-MERGE-SPLIT-IMPLEMENTATION-001`） | `networkUrlState.ts:3-12` 與 git commit `1e37cf996e` |
| 篩選 | 390/1024/1440 | 單列 7 顆 pill 篩選鈕（`全部` / `需覆核` / ...） | **受 503 影響**；顯示 `來源篩選` + 英文 **`All zones`**。分類：英文未中文化為 **`產品缺陷`**（D-09）+ Staging 503 | `Listing Inbox 收件匣 UX-SCR-EXP-003` 上方 5 顆 tab + 下方 14 個搜尋／下拉／日期篩選在 1440px 折成 **4 列**（較原稿單列高很多）。分類：`無法判定`（是否為核准的篩選擴充布局尚未查得設計簽核） | `ListingRadarPanel.tsx:237` |
| 清單／空狀態 | 390/1024/1440 | `IN-3001..IN-3010` 列表 + 下方來源政策卡 | **受 503 影響**；顯示 `權限不足 — URL 收件佇列僅開放展店角色` 及英文 **`No listings match the selected filter`**、**`No listing selected`**。分類：503 與權限角色差異 + 英文未中文化 **`產品缺陷`**（D-09） | 顯示 fail-closed 提醒（無正式登入 session 不能寫入）；下方來源政策卡 **`.toneBadge`（「已連接」）缺少 `white-space: nowrap; flex: none;` 導致斷成兩行 `已連 / 接`**。分類：`產品缺陷`（D-08） | `ListingRadarPanel.tsx:205,362,430`、`networkFindAreas.module.css:1175-1182` |
| 詳情／對話框 | 390/1024/1440 | `Dialog 從網址新增物件`、`Intake 狀態矩陣` | **受 503 影響**；未開啟對話框。分類：`無法判定` | `+ 從網址新增物件` 在無法驗證正式收件資格時正確禁用（fail-closed）；`收件狀態矩陣` 可用。分類：安全限制符合規範（對話框互動需 native session，見第 5 節 `未知`） | Step 4A 實測 |
| 操作按鈕 | 390/1024/1440 | `+ 從網址新增物件`、`狀態矩陣`、各列動作 | **受 503 影響**；另有 `選取收件／比對案件`。分類：`無法判定` | `unlabeled=0`；axe `color-contrast`（33–39 nodes）。分類：對比度 **`產品缺陷`**（D-04）；另註本機未登入 fixture 模式下 `/auth/session` 重複回 401（41 次） | Step 4A 稽核 |

---

### 3.6 路由 5：`/operator?ws=network&tab=listings`（`tab=listings` aliases to `tab=radar`）

> [!WARNING]
> **Staging #1432 本路由全 3 寬度（slots 12–14）同樣受 `/api/v1/operator/network-scoring` HTTP 503 影響（各 1 筆 console error），嚴禁判為「相符」。**

- **Staging 截圖 SHA-256（受 503 影響）**：390 `e3a023d4c32fa6ce3bd19b9b9834adf0c505878a0817fba16a64edb962a64192` ｜ 1024 `8dd73bde8d0b09b29ce319f507d586b92ba44663f8d6d9ca960394f764036f3c` ｜ 1440 `e2a7e476b8e0ae87149bead7a6687f66ca85711bf16eef729755ac22ff8b6ef5`
- **LOCAL 截圖 SHA-256**（`expansion-manager`，無 503）：390 `e6d459ce3777c5905fa915dbcc65fe77183262f185c36a38c4af68c192bcf9a3` ｜ 1024 `913832dba72010b4aaec48e5c45b0c8c747e23e576e0023d8ac53c3b31415d91` ｜ 1440 `23ced13357fd463f9fa73f5dee25ed28ed0cd7d01ac01607e617e9c95d4eaeaf`

| 區塊 | 寬度 | 原稿對應 | Staging `c5ace8df`（**受 503 影響**） | LOCAL `95fca5528a`（`expansion-manager`） | 判定依據 |
|---|---|---|---|---|---|
| 全部 7 區塊（導覽／標題列／篩選／清單／詳情／對話框／操作按鈕） | 390/1024/1440 | 原稿無獨立 `listings` 路由，對應 `Network 物件雷達` | 與 `tab=radar` 完全相同表面（1024/1440 SHA-256 位元組相同），**同受 `network-scoring` 503 影響**，不得判為相符；所有子區塊缺陷與 3.5 相同。分類：別名機制為 `已核准的設計變更`；Staging 畫面狀態因 503 為 **`產品缺陷`（外部阻塞）** | 與 `tab=radar` 呈現完全相同位元組（3 寬度 SHA-256 全同）；URL reload 後仍保留 `tab=listings`（`preserved=true`）；子區塊缺陷同 3.5（D-04、D-06、D-08）。分類：別名機制為 `已核准的設計變更` | PR #2008（`5b16f8c19a` / `0c5064977d`）、`apps/web/features/operator/network/networkUrlState.ts:22`、`check_product_grade_ci_gates.py:45-50` |

---

### 3.7 路由 6：`/operator?ws=govern`（`Govern 治理稽核`）

- **Staging 截圖 SHA-256**：390 `e15bf3dbcef819d9246191d52ecdd048a01e69fc3b8eb6d0e48b6fb8c43867de` ｜ 1024 `909cb109b2f82b5f8193bf43c9fdf26e5d01bec71a7536c0c240b0ebdf3625c0` ｜ 1440 `cf4a79007c6328284bdcfa48c073d9c8c7693b1019ef5da18a383c378daf723c`
- **LOCAL 截圖 SHA-256**：390 `9d8b35e74770cf306da413b5bb618c2c03cd0caf3efa619c0c415d4101badcbc` ｜ 1024 `e642158792620b007b78c20a77de60d8ba77e07d6842cc701edccacf761b2146` ｜ 1440 `c747eaaf7435e411f663e47ca50bdbbf35a59cb26f4b4d790ce48746539ec9f5`

| 區塊 | 寬度 | 原稿區塊（`Govern 治理稽核`） | Staging `c5ace8df` 結果與分類 | LOCAL `95fca5528a` 結果與分類 | 判定依據 |
|---|---|---|---|---|---|
| 標題列 | 390/1024/1440 | `治理稽核` + 副標 | 顯示 `治理稽核` + 副標（`<h1>` 正常）。分類：相符（結構） | 顯示 `治理稽核` + 副標（`GovernanceWorkspace.tsx:1193` 為 `<h1>`）。分類：相符（結構） | 實測截圖核對 |
| 篩選／頁籤 | 390/1024/1440 | `核准中心 4`、`Decision Log`、`Audit Trail` | 3 頁籤齊備，0 件待核准。分類：`資料不同` | 3 頁籤齊備，4 件待核准。分類：`資料不同` | 實測截圖核對 |
| 清單 | 390/1024/1440 | 左欄 4 筆中文核准卡片（`APR-501..504`） | 顯示 `目前沒有核准請求`（空狀態）。分類：`資料不同` | 4 筆 fixture 核准卡片（`ap-store-1042` 等英文標題 + 中文風險標籤）。分類：`資料不同` | 實測截圖核對 |
| 詳情 | 390/1024/1440 | 右欄核准詳情、`隨附證據` chips、`決策理由` textarea | 顯示 `目前沒有核准請求`（空狀態）。分類：`資料不同` | 右欄結構完整，但標題 `<h3 className={styles.detailTitle}>` 跳過 `<h2>` 觸發 axe **`heading-order`（moderate: 1）**。分類：`產品缺陷`（D-07） | `GovernanceWorkspace.tsx:1288` |
| 對話框 | 390/1024/1440 | （無獨立 modal） | 不適用。分類：無差異 | 既有 `operator-governance-command-parity.spec.ts` 已跑於第 5.4 節。分類：見第 5.4 節 | Step 5.4 |
| 操作按鈕 | 390/1024/1440 | `核准`、`退回修改`、`駁回` | 空狀態無按鈕。分類：`資料不同` | `核准`、`退回修改`、`駁回` 三鈕色彩與順序一致；`unlabeled=0`；axe `color-contrast`（14 nodes）。分類：對比度 **`產品缺陷`**（D-04） | Step 4A 稽核 |

---

### 3.8 路由 7：`/intake/:intakeId`（`Intake 收件處理詳情頁`）

> [!IMPORTANT]
> **本路由在 Staging #1432 無可讀案件（`discovered_intake_case.links` 為空），屬 `Staging 缺件`。以下僅列 `LOCAL`（`95fca5528a` + 暫存 PG `possible-match` 合成案例）結果，不可代替 Staging 驗收。**

- **Staging 截圖**：**`Staging 缺件`（0 張）**
- **LOCAL 截圖 SHA-256**（`expansion-manager`，合成案例 `e9d0f0e0-d38e-45a7-a987-91c6153a626b`）：390 `af926227a6c2f0d732af56fb91e742dcc70635ec027064239dc4fe9fef7617e0` ｜ 1024 `866a9bfd3a1830d817d71207e4867b621198858bdb4ca5d5399011dc3f8f0a87` ｜ 1440 `1be0c5a1631910d3c9a538381aed7a2cb607a84b73945b413e89c9f87ed26459`

| 區塊 | 寬度 | 原稿區塊（`Intake 收件處理詳情頁`） | Staging `c5ace8df` | LOCAL `95fca5528a`（環境 B，**`LOCAL`**） | 判定依據 |
|---|---|---|---|---|---|
| 標題列 | 390/1024/1440 | `← 返回物件雷達`、durable URL、狀態 badge、ETag/版本 | **Staging 缺件** | `← 返回收件匣`、`收件處理詳情 Intake Processing Detail`、durable URL `/intake/<id>?...`、狀態 `待人工覆核`、`疑似重複`、`已核准擷取`、`版本 v1`、`重新整理`。分類：無缺陷（`intake-detail-dialog` axe 0 違規） | Step 4B 實測 |
| 篩選／送件摘要 | 390/1024/1440 | 5 欄 meta grid（來源／送件人／送出時間／Owner／HeatZone） | **Staging 缺件** | `送件摘要 SUBMISSION SUMMARY` 顯示完整 URL、來源政策、時間、缺值標示 `UNAVAILABLE`；1024px 自動折行無溢位。分類：缺值顯示誠實一致（`資料不同`） | Step 4B 實測 |
| 清單／時序 | 390/1024/1440 | 7 階段水平 stepper | **Staging 缺件** | `階段時序與執行歷程 STAGE TIMELINE`（7 階段，帶文字標記不單靠顏色）。分類：相符（LOCAL） | Step 4B 實測 |
| 詳情（比較與 WORM） | 390/1024/1440 | `SOURCE EVIDENCE` + `WORM EVIDENCE`（11 欄）+ 比較表 | **Staging 缺件** | 含 `來源政策與 WORM 證據` + `資安遮罩` checkbox；1024/1440px 顯示 `compare-table-grid`；390px 隱藏橫向比較並顯示 `intake-desktop-required` 提醒（`desktopReq=true, compare=false`），**0px 整頁溢位**。分類：符合 VDC-002（LOCAL） | Step 4B 實測與 VDC-002 測試 |
| 對話框（轉交／暫停） | 390/1024/1440 | 原稿**單一** `Dialog 轉交／暫停`（**有 VDC-001 反轉缺陷**：Transfer 誤含恢復時間、Pause 缺恢復時間） | **Staging 缺件** | 拆為獨立 `Dialog 轉交收件`（`TransferIntakeDialog.tsx`）與 `Dialog 暫停 SLA`（`PauseSlaDialog.tsx`）；現場實測開啟 `暫停 SLA` 確認含必填原因 + 必填可編輯恢復時間（無轉交對象）。分類：**`已核准的設計變更`**（修正原稿缺陷） | `REVIEW_003` VDC-001；`check_product_grade_ci_gates.py:58-61` |
| 操作按鈕 | 390/1024/1440 | `轉交`、`暫停 SLA` | **Staging 缺件** | 本 retained 案例為 `UNASSIGNED`，現場顯示 `暫停 SLA (Pause)`（無 `轉交` 按鈕）；**0 個無標籤按鈕**。分類：符合狀態控制顯示條件（Transfer 現場互動因無 assigned PG 案例列 `未知`） | Step 4B 實測 |

---

## 4. 已知問題在最新 `dev`（`95fca5528a`）之重驗結果

### 4.1 390px 頂部導覽第 5 個頁籤裁切

- **Staging `c5ace8df` 現象**：`operator_390px.png` 等截圖中第 5 頁籤 `治理稽核 GOVERN` 右側被裁切（僅見 `治理 / GOVE`）。
- **最新 `dev`（`95fca5528a`）實測結果**：
  - **裁切現象仍存在（刻意設計）**：`nav` 容器 `clientWidth = 366px`、`scrollWidth = 404px`（溢出容器寬度 `38px`）。
  - Tab 0–3 座標：`今日工作 [12, 88]`、`門市營運 [90, 168.6]`、`營收成長 [170.6, 246.6]`、`展店與店網 [248.6, 337.6]`。
  - **Tab 4（`治理稽核 Govern`）座標**：`scrollLeft = 0` 時為 `[339.6, 415.6]`（超過 `navRight = 378` **37.6px**、超過 viewport 390 **25.6px**）。
  - **整頁溢位**：`0px`（`390 / 390`），無違反 VDC-002。
  - **鍵盤聚焦自動捲動重驗**（`network-radar` 390px，React hydration 後）：聚焦 Tab 4 時 `OperatorConsole.tsx:1435-1445` 的 `onFocus` 正確將 `nav.scrollLeft` 捲至 `38`，Tab 4 座標變為 `[301.6, 377.6]`（**`visibleAfterFocus = true`**）。
- **判定**：**`已核准的設計變更`**（PR #1432 `aa3705ec5a`、`operator.module.css:2376-2381` 明確設定 `<=1240px` 允許導覽列內部水平捲動；`ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-2` 補上聚焦自動捲入）。**建議（非阻塞）**：視覺上可考慮加上右側漸層捲動提示，避免觸控用戶以為僅有 4 個頁籤。

### 4.2 `vdc_003` 記錄之 `unlabeledButtons: 1`

- **Staging `c5ace8df` 現象**：`staging-business-visual-audit.json` 的 `vdc.vdc_003_a11y_keyboard.unlabeledButtons` 記為 `1`（但原 JSON 未記錄 selector 或 outerHTML）。
- **最新 `dev`（`95fca5528a`）實測結果**：
  - **動態 DOM 全清查（21 張 + 1 張 `expansion-manager` 截圖，涵蓋全 7 條路由 × 3 寬度）**：檢查所有 `<button>` 與 `[role="button"]` 之 `aria-label`、`aria-labelledby`、`textContent`、`img[alt]`、`svg title`、`title`，結果為 **全數 `0` 個無標籤按鈕**。
  - **靜態原始碼掃描**：`apps/web/features/operator/**/*.tsx`、`apps/web/src/**/*.tsx`、`packages/ui/src/**/*.tsx` 皆 **0** 筆無標籤 `<button>`。
- **判定**：在最新 `dev`（`95fca5528a`）上**未重現**；因 Staging 稽核檔未保存該 1 筆節點的 selector，**無法判定** Staging 當時的具體節點（不猜測為已修好，須於下次 Staging 重拍時連同 selector 一併確認）。

---

## 5. VDC-001～004 本機實測結果與 VDC-005 缺項清單

### 5.1 既有測試執行總表（未修改任何測試或設定）

| 對應 VDC | 實際執行指令 | Exit | Passed | Failed | Skipped / Did not run | 備註 |
|---|---|---:|---:|---:|---:|---|
| **VDC-001** | `npm run test --workspace=@oday-plus/web -- features/operator/network/intake/__tests__/AssignmentSlaSummary.test.tsx features/operator/network/intake/__tests__/Package10VisualP1.test.tsx` | `0` | **29** | 0 | 0 | `AssignmentSlaSummary.test.tsx` 25 + `Package10VisualP1.test.tsx` 4（32.03s） |
| **VDC-002** | `ODP_SCORE_BROWSER_API_URL=http://127.0.0.1:38299 ODP_SCORE_BROWSER_WEB_URL=http://127.0.0.1:38300 ODP_PLAYWRIGHT_API_HEALTH_URL=http://127.0.0.1:38299/_synthetic/health ODP_PLAYWRIGHT_REUSE_EXISTING=1 OPSBOARD_PORT=38300 ODP_API_PORT=38299 PLAYWRIGHT_BROWSERS_PATH=/home/lupin/.cache/ms-playwright npx playwright test tests/e2e/operator-assisted-listing-intake-mobile.spec.ts --workers=1 --retries=0` | `0` | **4** | 0 | 0 | 暫存 Docker `postgis/postgis:16-3.5` + `intake_score_browser_server`（37.4s） |
| **VDC-003** | 同上環境執行 `tests/e2e/operator-assisted-listing-intake-a11y.spec.ts --workers=1 --retries=0` | `1` | 0 | **1** | **5**（did not run） | Test 1 為 `canonical native:`，需 `ODP_NATIVE_BROWSER_SCENARIO_FILE`；`mode: "serial"` 中止後續 5 項（含 2 個 axe retained test，詳列 `未知`） |
| **VDC-002/003** | `OPSBOARD_PORT=13102 ODP_API_PORT=18102 PLAYWRIGHT_BROWSERS_PATH=/home/lupin/.cache/ms-playwright npx playwright test tests/e2e/operator-shell-layout.spec.ts --workers=1 --retries=0` | `1` | **20** | **1** | 0 | 20 項跨工作台 header 幾何、390px popover、focus ring、Store/Network 390px 全通過；唯一失敗為第 21 項 `canonical native:`（需 `ODP_NATIVE_BROWSER_SCENARIO_FILE`） |
| **VDC-004** | `OPSBOARD_PORT=13101 ODP_API_PORT=18101 ODP_API_BASE_URL=http://127.0.0.1:18101 PLAYWRIGHT_BROWSERS_PATH=/home/lupin/.cache/ms-playwright INTAKE_URL_EVIDENCE_DIR="$ORCH_SCRATCH_DIR/vdc-logs/intake-url" npx playwright test --config=tests/visual/operator-intake-url.config.ts` | `1` | 0 | **3** | 0 | 1440/1024/390 全在 line 57-58 失敗：`POST /api/v1/operator/network-listings/intake/submit` 回 HTTP 422 `LEGACY_URL_CREATE_RETIRED`（既存測試腳本尚未遷至 canonical submit；詳見 D-10） |
| **Visual Parity** | `OPSBOARD_PORT=13103 ODP_API_PORT=18103 PLAYWRIGHT_BROWSERS_PATH=/home/lupin/.cache/ms-playwright npx playwright test --config=tests/visual/operator-store-ops-parity.config.ts` | `1` | **55** | **3** | 0 | 3 項失敗皆為 5s 預設 `toBeVisible` 逾時：`operator-growth-selection-parity` @1024/@390 與 `operator-network-review-parity` wait dialog @1440（同檔 1440 / 1024 / 390 其他案通過） |

### 5.2 各項 VDC 本機步驟與實際輸出

- **VDC-001（Transfer / Pause 分支與控制分離）**：
  1. 原稿重驗：`capture_prototype.mjs` 開啟 `IN-3003` 之 Transfer 對話框，實測出現 **`恢復時間`**；Pause 對話框**缺少 `恢復時間`**（重現 Review 003 所述原稿缺陷）。
  2. 元件測試（Vitest）：`AssignmentSlaSummary.test.tsx` **25 passed**，驗證 `TransferIntakeDialog` 僅含目標與 handoff note、`PauseSlaDialog` 僅含原因與必填空白可編輯恢復時間，以及 409 conflict draft 保留與新版本重送。
  3. 瀏覽器實測（環境 B `/intake/<id>`）：`暫停 SLA (Pause)` 對話框開啟成功，`hasResumeInput: true`，文字含 `核准暫停原因（必填）` 與 `預計恢復時間（必填 — 可編輯）`，無轉交對象欄位。
  4. **未知項**：本 retained 案例為 `UNASSIGNED`（無 `asg-btn-transfer`），因此真實 PG + native password session 下之 Transfer 對話框互動、409 衝突重送與 WORM receipt 產出列為 **`未知`**。

- **VDC-002（390px 無整頁水平溢位）**：
  1. 既有測試 `operator-assisted-listing-intake-mobile.spec.ts`：**4 passed**（390 queue、390 detail + `intake-desktop-required`、1024 tablet 折疊、1440 desktop 並排比較）。
  2. 既有測試 `operator-shell-layout.spec.ts`：20 項幾何測試通過（含 390px popover 不超出 viewport、Store/Network 390px）。
  3. 自訂擷取量測：全數 **21 張 LOCAL 截圖（7 路由 × 390/1024/1440）**皆為 **`overflow = 0px`**（原稿 390px 為 `+102px`～`+290px`）。

- **VDC-003（WCAG 2.2 AA 焦點、對比度、地標、title/lang）**：
  1. `capture_local.mjs` 互動實測：`Tab` 導覽焦點外框為 `3px solid rgba(79, 141, 247, 0.35)`；`⌘K` Command Palette 開啟後按 `Escape` 關閉，焦點正確返回 trigger（`cmdFocusReturned: true`）。
  2. 全站 `@axe-core/playwright` 掃描實測：
     - `intake-detail-dialog`（`/intake/:intakeId`）：**0 違規**。
     - `Today` / `Store Ops` / `Growth` / `Network` / `Govern`：偵測到 **`aria-allowed-attr`（critical）**、**`aria-prohibited-attr`（serious）**、**`scrollable-region-focusable`（serious）**、**`color-contrast`（serious: 12–39 nodes）**、**`page-has-heading-one`（moderate）**、**`heading-order`（moderate）**、**`region`（moderate）**（完整清單見第 6 節）。
  3. **未知項**：`operator-assisted-listing-intake-a11y.spec.ts` 的 6 項（含 native password session 下 `Add URL` 對話框 Escape 焦點返回、`prefers-reduced-motion` 及兩個 serial 後續 axe scan）因缺少 `ODP_NATIVE_BROWSER_SCENARIO_FILE`，列為 **`未知`**。

- **VDC-004（Inbox 篩選、排序、視圖、詳情區段由 URL 還原）**：
  1. 既有測試 `operator-intake-url.config.ts`：3 項全在 `POST /api/v1/operator/network-listings/intake/submit` 回 HTTP 422（退役端點）處中止（見 D-10）。
  2. 補充現場瀏覽器實測（環境 B populated PG inbox/detail）：
     - 直開 `?ws=network&tab=radar&heatZoneId=&savedView=needsReview&intakeStage=NEEDS_REVIEW&pageSize=25&extra=a&extra=b&source=shell-context` → reload 後保留 `intakeStage=NEEDS_REVIEW`、`pageSize=25`。
     - 切換地圖檢視 → URL 寫入 `viewMode=map` → reload 顯示地圖面板 → `goBack` 回清單表格 → `goForward` 回地圖面板。
     - 開啟詳情並點選比對證據區段 → URL 寫入 `section=identity`，保留重複無關參數 `extra=a&extra=b` 與 `source=shell-context` → reload / `goBack` 正確還原。
     - 舊式 `#intake/<id>` hash 自動正規化為 `?ws=network&tab=radar&heatZoneId=&selected=<id>&dialog=detail`。
     - `tab=listings` reload 後保留 `tab=listings`（`preserved=true`）。
  3. **未知項**：fresh-context 分享連結與 `ambiguous-id` 拒絕流程未在本次取代腳本內重跑（原本由被 422 阻斷的 `operator-intake-url-parity.spec.ts` 覆蓋），列為 **`未知`**。

### 5.3 VDC-005 缺少的審查結論與 release SHA（不代填任何核准）

- **缺少的跨領域正式簽核**（須針對 Package 10 hash `cc4e6ae9...` 與實際實作 UI commit 記錄 `APPROVED` / `APPROVED_WITH_CONDITIONS` / `CHANGES_REQUESTED`）：
  - System Design：尚未記錄
  - Frontend：尚未記錄
  - Accessibility：尚未記錄
  - QA（最終視覺與回歸結論）：尚未記錄
  - Claude 正式遠端視覺驗收結論：尚未記錄
- **缺少的 release SHA 讀回與候選對齊**：
  - Staging #1432 `/api/v1/platform/release-identity` 回 HTTP **504**（`WEB_API_UPSTREAM_TIMEOUT`），`api_release_sha` 與 `web_release_sha` 皆為 **`null`**。
  - `docs/evidence/gates/RELEASE_GATE_REGISTRY.json` 的 `release.candidate_sha` 為 `f2a97f4308908d14b8d3217841381b8abeb0e7b0`，與 Staging 受測 `c5ace8df081bad585bdd837aecd5b87a5a8dd274` 及本機基準 `95fca5528a` 皆不同。
  - `docs/evidence/PRODUCT_RELEASE_GO_NO_GO.md` `Decision status:` 仍為 `conditional go ...`，`Final decision recorded` 仍為 `pending-human`。

---

## 6. 已確認產品缺陷清單（供 Supervisor 分派，本卡未修改程式）

| ID | 嚴重度 | 檔案與行號 | 缺陷描述 | 最小重現 |
|---|---|---|---|---|
| **D-01** | **Critical** | `apps/web/features/operator/GrowthWorkspace.tsx:787-795` | `<Link>`（`<a>`）元素直接掛載 `aria-selected`，觸發 axe `aria-allowed-attr`（5 nodes） | 以 `marketing-manager` 開啟 `/operator?ws=growth`（任一寬度），執行 `@axe-core/playwright` 掃描 |
| **D-02** | **Serious** | `apps/web/features/operator/DesignAlignedWorkspaces.tsx:1363` | 來源分布長條的 `<i aria-label="...%">` 無適當 role，觸發 axe `aria-prohibited-attr`（4 nodes） | 以 `ops-lead` 開啟 `/operator?ws=store`，執行 axe 掃描 |
| **D-03** | **Serious** | `apps/web/features/operator/DesignAlignedWorkspaces.tsx:1522` | 390px 下 8 階段 `<ol className={styles.progress}>` 可水平捲動但無 `tabIndex`，觸發 axe `scrollable-region-focusable`（1 node） | 以 `ops-lead` 於 `390×900` 開啟 `/operator?ws=store`，執行 axe 掃描 |
| **D-04** | **Serious** | `apps/web/features/operator/operator.module.css:172, 413, 811`（及相關工作台 CSS） | 多處小字／次要按鈕未達 WCAG 2.2 AA 4.5:1 對比度（Today 12–28、Store 30–35、Growth 22–23、Network 33–39、Govern 14 nodes），含 `.workspaceNavItem small`（`#7a83ac`）與 `.pocBannerAction`（`#9a7a2a`） | 任一工作台執行 `@axe-core/playwright` `color-contrast` 規則 |
| **D-05** | **Moderate** | `apps/web/features/operator/OperatorConsole.tsx:1606-1615` | `.pocBanner` `<div>` 置於 `<header>` 與 `<main>` 之外，全站觸發 axe `region`（2 nodes） | 任一工作台執行 axe `region` 規則 |
| **D-06** | **Moderate** | `apps/web/features/operator/GrowthWorkspace.tsx:323`、`apps/web/features/operator/NetworkFindAreasWorkspace.tsx:2987` | `Growth` 使用 `<div>`、`Network` 使用 `<h2>` 而非 `<h1>`，觸發 axe `page-has-heading-one`（1 node） | 開啟 `/operator?ws=growth` 或 `/operator?ws=network&tab=radar` 執行 axe 掃描 |
| **D-07** | **Moderate** | `apps/web/features/operator/GovernanceWorkspace.tsx:1288` | 核准詳情標題使用 `<h3>`（跳過 `<h2>`），觸發 axe `heading-order`（1 node） | 以 `ops-lead` 開啟 `/operator?ws=govern`（有核准案件時）執行 axe 掃描 |
| **D-08** | **Minor (Visual)** | `apps/web/features/operator/networkFindAreas.module.css:1175-1182` | `.toneBadge` 缺 `white-space: nowrap; flex: none;`，在來源名稱較長時把「已連接」折成兩行（`已連 / 接`） | 以 `expansion-manager` 於 `1440×900` 開啟 `/operator?ws=network&tab=radar` 檢視下方來源政策卡 |
| **D-09** | **Minor (i18n)** | `apps/web/features/operator/network/ListingRadarPanel.tsx:237, 362, 430` | 繁體中文介面混出英文硬編碼字串：`"All zones"`、`"No listings match the selected filter"`、`"No listing selected"` | 檢視 Staging `network-radar_1440px.png` 或無篩選結果之 `ListingRadarPanel` |
| **D-10** | **Test Drift** | `tests/visual/operator-intake-url-parity.spec.ts:57` | 既有視覺測試仍呼叫已退役的 `POST /api/v1/operator/network-listings/intake/submit`（回 422 `LEGACY_URL_CREATE_RETIRED`），3/3 案例無法跑完 | 執行 `ODP_API_BASE_URL=http://127.0.0.1:18101 npx playwright test --config=tests/visual/operator-intake-url.config.ts` |

---

## 7. 接回方式與獨立審查清單（Claude2）

### 7.1 合併後接回原卡 `ODP-P10-REMOTE-VISUAL-APPROVAL-001`

1. 原卡維持 `blocked`，PR #2037 不動。
2. 在原卡記錄本子卡 PR 編號、核准 head SHA 與合併 SHA。
3. 將第 6 節缺陷清單（D-01～D-10）交由 Supervisor 決定修正分工（優先處理 critical D-01、serious D-02～D-04 與 D-10 測試遷移）。
4. 以下外部條件仍須另行完成，本子卡不代行：
   - Staging `/api/v1/operator/network-scoring` HTTP 503 根因排查（PR #2082 已加入原因代碼 log）與 6 個 slot 重拍。
   - Staging `release-identity`（web / api release SHA）讀回對齊。
   - Staging 提供至少 1 筆非管理員可讀 `/intake/:intakeId` 案件補拍 3 個 slot。
   - Staging 重拍時連同 `unlabeledButtons` selector 一併確認。
   - Claude 的正式遠端視覺驗收結論與 VDC-005 各領域簽核。

### 7.2 獨立審查者（`Claude2`）建議抽查清單

- [ ] 核對本檔案未包含任何截圖、帳密、token、cookie 或個資，且僅新增此單一 `.md` 檔。
- [ ] 自行抽查至少 3 條路由（建議：`/operator`、`/operator?ws=growth`、`/operator?ws=network&tab=radar` 或 `/intake/:intakeId`）核對 `file:line` 與差異分類。
- [ ] 確認 `radar` / `listings` 的 Staging 截圖未判為「相符」，且 `/intake/:intakeId` 標明 Staging 缺件。
- [ ] 確認 VDC-005 未代填任何核准，且全文未宣稱 `verify_automated`、F11 或任一 tier 通過。
- [ ] 重跑至少一組 VDC 測試（例如 Vitest VDC-001 或 Docker PG VDC-002）。
