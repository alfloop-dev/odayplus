# 遠端視覺稽核擷取工具操作手冊

本工具（`delivery_toolchain/e2e/capture_visual_audit.mjs`）用於登入目標營運後台、擷取必要路由與寬度的截圖，並產生可直接交給 `delivery_toolchain/e2e/build_visual_approval_receipt.py` 消費的原始稽核 JSON（預設檔名 `staging-business-visual-audit.json`）。

- 關聯任務：`DEV-FIX-3F344776F177BD21`（工具開發與本機虛構資料驗證）
- 接回主卡：`ODP-P10-REMOTE-VISUAL-APPROVAL-001`（PR `#2037` 不動；Staging 實際重拍、版本讀回、可讀 intake 案件確認、VDC-005 與正式視覺結論仍屬原卡）
- 路由與寬度單一來源：直接自 `delivery_toolchain/e2e/check_product_grade_ci_gates.py` 讀取 `REQUIRED_VISUAL_ROUTES`、`REQUIRED_VISUAL_VIEWPORTS` 與 `DATA_DEPENDENT_VISUAL_ROUTES`，不另存第二份清單。

## 前置需求

- Node.js >= 20、既有 `@playwright/test` 與 Chromium 瀏覽器
- Python 3（讀取 `check_product_grade_ci_gates.py` 契約常數與執行收據腳本）
- 安裝方式（沿用既有 bootstrap，不新增套件）：

```bash
make product-e2e-bootstrap
# 或僅安裝既有 lockfile 與 Chromium：
npm ci && npx playwright install chromium
uv run python delivery_toolchain/e2e/check_chromium_prerequisites.py
```

## 環境變數

| 變數名稱 | 必填 | 說明 |
| --- | --- | --- |
| `ODP_VISUAL_AUDIT_USERNAME` | 是 | 透過 `/login` 正式表單登入的帳號；禁止經命令列參數傳入 |
| `ODP_VISUAL_AUDIT_PASSWORD` | 是 | 透過 `/login` 正式表單登入的密碼；禁止經命令列參數傳入 |

安全規則：

- 帳號密碼不會寫入 stdout、stderr、錯誤訊息、原始稽核 JSON（含遞迴遮蔽 `release_identity.body` 等 JSON 回應內容）或收據 JSON。
- 工具明確拒絕 `--username`、`--password`、`--roles` 等命令列參數，也不接受含內嵌帳密的 `--base-url`。
- 只讀防護會在送出 `/login` 表單**前**即啟用，僅放行一次同源 `POST /login` 與所有 `GET`、`HEAD`、`OPTIONS` 請求；登入落地頁載入或後續畫面擷取期間若出現任何寫入請求，會立即攔截（不送達伺服器）並失敗退出（exit `3`，不寫入檔案）。
- 角色一律取自登入後的伺服器回應 `GET /api/v1/auth/principal`；`/login` 登入表單完成後會先導向並載入預設落地頁（例如 `/operator`），一旦讀回角色含 `platform_admin`，工具立即拒絕（exit `4`），不再探測後續端點、不擷取任何視覺路由、不產生稽核 JSON 與截圖。
- 可讀 intake 案件探索會直接查詢唯讀清單端點（`GET /api/v1/intakes?page_size=25` 與 `GET /api/v1/canonical-intakes?page_size=25`），不再只依賴 `<a href>`；若清單讀取失敗則明確失敗退出（exit `3`），絕不記為空清單或誤發 N/A 豁免。探索結果會保留案件來源：正式（`canonical`）案件以 `/intake/<id>?intakeKind=canonical` 擷取，舊版（`operator`）案件維持 `/intake/<id>`；兩者同時存在時優先選取正式案件，且 DOM 補充來源不得將正式案件降級加回無參數 `/intake/<id>` 連結。
- 每個畫面皆以兩階段導覽（先等待 `domcontentloaded` 取得文件回應，逾時或無回應即明確失敗退出，避免沿用前一頁內容），並核對最終網址仍屬預期 origin 與路由；若 session 失效被導回 `/login` 立即失敗退出（exit `3`）。
- 發生橫向溢出時，全頁截圖會裁切至 viewport 寬度（確保 PNG 寬度與 viewport 一致），同時完整保留 `scroll_width`、`overflow_px` 與 `has_horizontal_overflow: true`，以便 `build_visual_approval_receipt.py` 產生 `automated_rejected` 收據。

## 執行指令

`--base-url` 與 `--expected-sha` 皆為必填，**不設預設遠端網址或預設版本 SHA**。

```bash
export ODP_VISUAL_AUDIT_USERNAME="<帳號>"
export ODP_VISUAL_AUDIT_PASSWORD="<密碼>"

# 1. 擷取原始稽核 JSON 與全寬度截圖
node delivery_toolchain/e2e/capture_visual_audit.mjs \
  --base-url "https://<目標網址>" \
  --expected-sha "<40碼小寫commit-sha>" \
  --output-dir "<輸出目錄>" \
  --environment "staging"

# 2. 不經人工修改，直接交給既有收據腳本產生 tier1 收據
uv run python delivery_toolchain/e2e/build_visual_approval_receipt.py \
  --audit "<輸出目錄>/staging-business-visual-audit.json" \
  --output "<輸出目錄>/tier1-visual-approval-receipt.json"
```

可選參數：

- `--audit-file <name>`：預設 `staging-business-visual-audit.json`（僅接受單純檔名，不得含路徑分隔符號）。
- `--environment <label>`：記錄於 `environment` 欄位，預設 `unspecified`（本機驗證須標示為 `local-synthetic`）。
- `--timeout-ms <int>`：預設 `30000`。
- `--settle-ms <int>`：畫面載入後額外等待毫秒數，預設 `300`。
- `--print-contract`：只輸出從 `check_product_grade_ci_gates.py` 載入的路由與寬度契約 JSON，不啟動瀏覽器。

退出碼：

- `0`：成功寫入原始稽核 JSON 與截圖
- `2`：參數、環境變數或契約讀取錯誤（不寫入檔案）
- `3`：登入失敗、主體驗證失敗或擷取過程異常（清除部分截圖且不寫入稽核 JSON）
- `4`：登入帳號具 `platform_admin` 角色，已拒絕執行（不寫入檔案）

## 輸出位置與欄位契約

輸出位於 `--output-dir`：

- `<output-dir>/staging-business-visual-audit.json`：原始稽核紀錄
- `<output-dir>/<route_key>_<width>px.png`：各路由在 `390`、`1024`、`1440` 寬度下的全頁截圖（PNG 寬度與 viewport 一致；若偵測到可讀 `/intake/<id>` 案件會補拍 3 張，共 21 張；否則為 18 張）

主要欄位：

- `expected_release_sha`：命令列傳入的 40 碼目標 SHA
- `release_identity`：對 `GET /api/v1/platform/release-identity` 的實際 `status`、`body`（已遞迴執行憑證遮蔽）、`duration_ms` 及可選 `correlation_id`
- `vdc.vdc_005_version_check`：僅在 `release_identity.status == 200` 且欄位為 40 碼 hex 時填入 `api_release_sha` / `web_release_sha`，否則保持 `null`（絕不以 `expected_release_sha` 代填）
- `business_account`：`ok`、伺服器回傳的 `username`（取自 `account_id`，若與環境變數憑證重疊則改為 SHA-256 摘要）與 `roles`
- `bootstrap_check`：`GET /api/v1/operator/bootstrap` 的實際 `status`、`duration_ms` 與可選 `correlation_id`
- `production_fixture_count` / `fixture_marker_hits` / `fixture_scan`：實際掃描 API JSON 與頁面 DOM 的結果並保留命中內容；若未執行任何掃描則 `production_fixture_count` 為 `null`（絕不預設填 `0`）
- `discovered_intake_case`：`links`（含來源對應查詢字串，正式案件為 `/intake/<id>?intakeKind=canonical`）、`cases`（各筆 `case_id`、`source`、`route_path`、`link`、`discovered_via`）、`selected_case_id`、`selected_source`（`canonical` / `operator` / `null`）、`selected_route_path`、`scanned_routes`、`sources`（記錄各唯讀清單端點的 `source`、狀態、耗時與筆數）
- `slots`：每個畫面的 `route_key`、`route_path`、`width_px`、`png_width`、`file_name`、`sha256`、`final_url`、`scroll_width`、`inner_width`、`overflow_px`、`has_horizontal_overflow`、`console_errors`、`http_errors`（含 `method`、`path`、`url`、`status` 與 4xx/5xx 回應攜帶的 `correlation_id`，供追查如 `network_scoring_unavailable` 之伺服器日誌）

## 測試與 CI 實跑責任

```bash
# 完整測試（含真實 Chromium 與本機虛構服務；缺少 Chromium 會直接失敗，絕不略過）
uv run pytest -v tests/e2e/test_visual_audit_capture.py

# 無 Chromium 環境之單元測試（模擬 product-lint-unit）
uv run pytest -v -m "not requires_live_env" tests/e2e/test_visual_audit_capture.py
```

CI 工作說明：

- `product-lint-unit` 與 `orchestrator-shard` **不**安裝 Chromium，僅執行無標記的單元測試（`@pytest.mark.requires_live_env` 之 Chromium 案例會被 marker filter 排除，並非以 `skip` 偽裝通過）。
- 負責實跑 Chromium 的 CI 工作為 **`product-e2e-gate`**（該工作已執行 `make product-e2e-bootstrap` 並安裝 Chromium）。
- 本卡 `DEV-FIX-3F344776F177BD21` 的 `owned_paths` 不包含 `.github/workflows/ci.yml`，因此尚未在 `product-e2e-gate` 中自動新增此測試步驟；需於後續含 `.github/workflows/ci.yml` 範圍的變更接線。目前由開發者與獨立審查者在本機執行完整 Chromium 測試並附通過／失敗／略過數。

## 不可代替的人工判讀

本工具與收據腳本僅完成自動化擷取與契約檢核，**不可**代替以下項目：

1. 視覺美感、版面階層、字體排版、對比與繁中語意完整性的人工審閱
2. 真實業務資料正確性與跨角色權限體驗確認
3. `tier2` 正式環境 GO/NO-GO 人工簽核
4. `ODP-P10-REMOTE-VISUAL-APPROVAL-001` 的實際 Staging 重拍、版本讀回、可讀 intake 案件確認、VDC-005 與 `F11` 正式視覺結論

## 接回 `ODP-P10-REMOTE-VISUAL-APPROVAL-001`

本卡合併後，在 `ODP-P10-REMOTE-VISUAL-APPROVAL-001` 記錄：

- 本卡 PR 編號
- 核准 head SHA
- 合併至 `dev` 的 SHA
- 上述「執行指令」供含修正的 Staging 版本重拍使用

`ODP-P10-REMOTE-VISUAL-APPROVAL-001` 維持 `blocked`，PR `#2037` 不動。
