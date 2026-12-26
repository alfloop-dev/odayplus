# Package 10 視覺收據重產與核對紀錄（ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-6）

## 1. 任務範圍、原卡與接回位置

- **子卡**：`ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-6`（只新增本目錄下 `generated-visual-receipt.json` 與 `generated-visual-receipt.md` 兩個證據檔；不改腳本、驗證器、測試、產品程式、`docs/audits/code-boundary-inventory.csv` 或原卡）。
- **原卡與接回位置**：`ODP-P10-REMOTE-VISUAL-APPROVAL-001`（目前狀態 `blocked`；原候選 PR #2037 保留原交付與外部驗收）。本子卡合併後，由原卡引用 [`generated-visual-receipt.json`](generated-visual-receipt.json) 取代原本手填的 `tier1-visual-approval-receipt.json` 作為該次 Staging #1432（`c5ace8df081bad585bdd837aecd5b87a5a8dd274`）稽核紀錄的機器重產依據。
- **驗收結論**：
  - **tier1 結論：`automated_rejected`（未通過）**
  - **tier2 結論：未通過**
  - **未執行 `verify_automated`**，未宣稱 tier1 或 tier2 通過；未寫入帳號密碼、邀請 token、cookie 或任何個資。
  - **唯讀保護**：輸入目錄 `/home/lupin/odayplus/.odp_data/release/full-uat-current-dev-20261203/dec20-vm-chromium-visual-and-uat/staging-p10-business/` 全程唯讀未修改，執行前後 21 個檔案清單與 SHA-256 完全一致（`diff -u` 為空）。

> **重要說明**：`generated-visual-receipt.json` 由 `origin/dev` 的 `delivery_toolchain/e2e/build_visual_approval_receipt.py` 原始輸出並位元組原樣複製，**未經任何手動編輯**。因腳本強制截圖必須位於輸出收據同一目錄下（第 190 行 `image_path.is_relative_to(output_dir)`），本報告同時記錄「直接輸出到 repo 目標路徑遭拒絕（exit 2）」與「於暫存目錄複製 18 張經 SHA-256 核驗的截圖並讀取真實稽核 JSON 產生（exit 1）」兩次執行紀錄。因此 JSON 內 `inputs.screenshot_dir` 如實保留暫存目錄路徑，而 `inputs.audit.path` 直接指向真實唯讀稽核檔。

## 2. 腳本版本與完整執行指令

| 項目 | 值 |
|---|---|
| `origin/dev` / `HEAD` commit | `3fd26158f0ce283a8df35ce363ad19abe352c884` |
| 收據產生器 | `delivery_toolchain/e2e/build_visual_approval_receipt.py`（來源 commit `ec76b35d1adfe5e1ecfcf4c4ae036b5c8d53be8d`，PR #2048） |
| 收據產生器 SHA-256 | `01b6fe9edf5a45d0a596ba7f863d5dc83bb26a1d61cb81163448f52c38393ea8` |
| 驗證器 | `delivery_toolchain/e2e/check_product_grade_ci_gates.py`（最後修改 `0c5064977d1d3f7b1ce4d07ac4de6a15cb6e30f5`） |
| 驗證器 SHA-256 | `410f8f714793aa56ae218f06022efd8e89dc01b83100d73116e1d84b72e9f5ac` |
| Package 10 HTML SHA-256 | `cc4e6ae97462bc99b1c2353c792cb3bec40d51a6c5efcfde165e5f47105e661d` |
| Python 版本 | `Python 3.12.14`（`.venv/bin/python`） |
| 唯讀輸入目錄 | `/home/lupin/odayplus/.odp_data/release/full-uat-current-dev-20261203/dec20-vm-chromium-visual-and-uat/staging-p10-business` |
| 唯讀暫存截圖目錄（執行後已清除） | `/home/lupin/odayplus/.orchestrator/worker-runtime/scratch/antigravity2-20261222T192145Z-e4a1f712/p10-receipt-stage` |

### 2.1 直接執行指令（依設計拒絕，exit 2，未寫出檔案）

```bash
.venv/bin/python delivery_toolchain/e2e/build_visual_approval_receipt.py \
  --audit /home/lupin/odayplus/.odp_data/release/full-uat-current-dev-20261203/dec20-vm-chromium-visual-and-uat/staging-p10-business/staging-business-visual-audit.json \
  --screenshot-dir /home/lupin/odayplus/.odp_data/release/full-uat-current-dev-20261203/dec20-vm-chromium-visual-and-uat/staging-p10-business \
  --output docs/evidence/completion/ODP-P10-REMOTE-VISUAL-APPROVAL-001/generated-visual-receipt.json
```

- **Exit code**：`2`（`EXIT_INVALID_INPUT`）
- **Stderr**：`build_visual_approval_receipt: refused, no receipt written: audit.slots[0] screenshot must sit inside the receipt directory`
- **輸出檔是否建立**：否（依腳本設計不寫出檔案）

### 2.2 唯讀暫存截圖目錄產生指令（exit 1，`automated_rejected`）

先將 `staging-business-visual-audit.json` 內 18 個 slot 列出的 PNG（不含 `admin_1440px.png`、`staging-business-visual-audit.json`、`tier1-visual-approval-receipt.json`）複製到 `$STAGE_DIR`，逐一確認來源、副本與稽核 JSON 內 `sha256` 三方完全一致後，執行：

```bash
.venv/bin/python delivery_toolchain/e2e/build_visual_approval_receipt.py \
  --audit /home/lupin/odayplus/.odp_data/release/full-uat-current-dev-20261203/dec20-vm-chromium-visual-and-uat/staging-p10-business/staging-business-visual-audit.json \
  --screenshot-dir /home/lupin/odayplus/.orchestrator/worker-runtime/scratch/antigravity2-20261222T192145Z-e4a1f712/p10-receipt-stage \
  --output /home/lupin/odayplus/.orchestrator/worker-runtime/scratch/antigravity2-20261222T192145Z-e4a1f712/p10-receipt-stage/generated-visual-receipt.json
```

- **Exit code**：`1`（`EXIT_REJECTED`）
- **Stdout**：

```text
build_visual_approval_receipt: automated_rejected -> /home/lupin/odayplus/.orchestrator/worker-runtime/scratch/antigravity2-20261222T192145Z-e4a1f712/p10-receipt-stage/generated-visual-receipt.json
  defect: /operator?ws=network&tab=radar @390 recorded 1 console error(s)
  defect: /operator?ws=network&tab=radar @1024 recorded 1 console error(s)
  defect: /operator?ws=network&tab=radar @1440 recorded 1 console error(s)
  defect: /operator?ws=network&tab=listings @390 recorded 1 console error(s)
  defect: /operator?ws=network&tab=listings @1024 recorded 1 console error(s)
  defect: /operator?ws=network&tab=listings @1440 recorded 1 console error(s)
  defect: api_release_sha is unobserved in the release-identity response
  defect: web_release_sha is unobserved in the release-identity response
```

- 隨後原樣複製 `$STAGE_DIR/generated-visual-receipt.json` 至 `docs/evidence/completion/ODP-P10-REMOTE-VISUAL-APPROVAL-001/generated-visual-receipt.json`，兩檔 SHA-256 皆為 `4348461135db73cec61473fb0a427c3c3aa273a1c549407fbe1d0266830f64e2`。

## 3. 新舊收據差異表

比較對象：舊手填 `$SRC/tier1-visual-approval-receipt.json`（SHA-256 `8390be3a2065581508172207780f286764466a9370cd18904c0939c6951b124b`）vs 新腳本產出 `generated-visual-receipt.json`（SHA-256 `4348461135db73cec61473fb0a427c3c3aa273a1c549407fbe1d0266830f64e2`）。

| 欄位 | 舊手填收據 | 新腳本產出收據 | 說明 |
|---|---|---|---|
| `status` | `"automated_approved"` | `"automated_rejected"` | 反映真實 8 項缺陷 |
| `automated_checks.console_errors` | `0` | `6` | 舊收據漏記 slots 9–14 共 6 筆 console error |
| `automated_checks.authenticated_business_role` | `true` | `true` | 非平台管理員營運角色登入與 bootstrap HTTP 200 |
| `automated_checks.horizontal_overflow_count` | `0` | `0` | 18 個 slot 皆無水平捲動溢位 |
| `api_release_sha` | `"c5ace8df081bad585bdd837aecd5b87a5a8dd274"` | `null` | 原始 `release_identity` 回 504，`vdc_005` 為 `null` |
| `web_release_sha` | `"c5ace8df081bad585bdd837aecd5b87a5a8dd274"` | `null` | 原始 `release_identity` 回 504，`vdc_005` 為 `null` |
| `release_identity_observation` | （無） | `{"http_status": 504, "error_code": "WEB_API_UPSTREAM_TIMEOUT", "api_release_sha": "unobserved", "web_release_sha": "unobserved"}` | 新增：保留原始觀測狀態 |
| `screenshots[0..17].release_sha` | `"c5ace8df081bad585bdd837aecd5b87a5a8dd274"` | `null` | 無觀測到的雙端一致 SHA，不綁定截圖至 candidate |
| `screenshots[9..14]` 錯誤明細 | （無欄位） | 各含 `console_error_count: 1`、`console_errors`（HTTP 503）、`http_errors`（`network-scoring` 503） | 新增每 slot 錯誤、溢位明細欄位 |
| `defects` | （無） | 8 筆缺陷清單 | 新增：6 筆 console error + 2 筆 release SHA unobserved |
| `generator` / `inputs` / `audit_recorded_at_utc` / `audit_environment` / `audit_base_url` | （無） | 由腳本自動寫入 | 新增：可追溯來源檔案與 SHA-256 |
| `na_routes[0].reason` | `"0 readable intake cases in Staging #1432"` | `"raw audit discovered_intake_case.links is empty: 0 readable intake cases"` | 改由稽核 JSON 欄位直接推導 |
| `aliased_route_note` | `"Per apps/web/features/operator/network/networkUrlState.ts, tab=listings aliases directly to tab=radar."` | （移除） | 腳本不輸出手寫註記 |

## 4. Slots 9–14（6 筆 Console Error）與 VDC-005（null SHA）核對

### 4.1 Slots 9–14 核對（與原始 `staging-business-visual-audit.json` 完全一致）

6 個 slot 皆記錄：
- `console_errors`: `["Failed to load resource: the server responded with a status of 503 ()"]`
- `http_errors`: `[{"status": 503, "url": "https://console-staging.oday-plus.com.tw/api/v1/operator/network-scoring"}]`
- `release_sha`: `null`

| Slot | Route | Viewport | PNG 檔名 | PNG SHA-256 | Console Error 筆數 |
|---|---|---|---|---|---|
| 9 | `/operator?ws=network&tab=radar` | 390 | `network-radar_390px.png` | `3b2ce98dc109aaba7d1569022526e6810d349050d31c911d47fcc61e90f84d05` | 1 |
| 10 | `/operator?ws=network&tab=radar` | 1024 | `network-radar_1024px.png` | `8dd73bde8d0b09b29ce319f507d586b92ba44663f8d6d9ca960394f764036f3c` | 1 |
| 11 | `/operator?ws=network&tab=radar` | 1440 | `network-radar_1440px.png` | `e2a7e476b8e0ae87149bead7a6687f66ca85711bf16eef729755ac22ff8b6ef5` | 1 |
| 12 | `/operator?ws=network&tab=listings` | 390 | `network-listings_390px.png` | `e3a023d4c32fa6ce3bd19b9b9834adf0c505878a0817fba16a64edb962a64192` | 1 |
| 13 | `/operator?ws=network&tab=listings` | 1024 | `network-listings_1024px.png` | `8dd73bde8d0b09b29ce319f507d586b92ba44663f8d6d9ca960394f764036f3c` | 1 |
| 14 | `/operator?ws=network&tab=listings` | 1440 | `network-listings_1440px.png` | `e2a7e476b8e0ae87149bead7a6687f66ca85711bf16eef729755ac22ff8b6ef5` | 1 |

其餘 12 個 slot（`0..8` 與 `15..17`）之 `console_error_count` 皆為 `0`、`console_errors` 與 `http_errors` 皆為 `[]`、`release_sha` 皆為 `null`。總計 `automated_checks.console_errors = 6`。

### 4.2 VDC-005 與 `release_identity` 核對

- 原始 `release_identity`：`status: 504`、`body.error.code: "WEB_API_UPSTREAM_TIMEOUT"`、`retryable: true`。
- 原始 `vdc.vdc_005_version_check`：`expected_sha: "c5ace8df081bad585bdd837aecd5b87a5a8dd274"`、`api_release_sha: null`、`web_release_sha: null`、`release_profile: null`。
- 新收據輸出：`api_release_sha: null`、`web_release_sha: null`、`release_identity_observation: {"http_status": 504, "error_code": "WEB_API_UPSTREAM_TIMEOUT", "api_release_sha": "unobserved", "web_release_sha": "unobserved"}`，與原始紀錄完全一致。

## 5. `check_product_grade_ci_gates.py` 驗證結果

### 5.1 `validate_remote_visual_approval(..., expected_release_sha="c5ace8df081bad585bdd837aecd5b87a5a8dd274")`

| 案例 | Tier | 錯誤數 | 說明 |
|---|---|---:|---|
| Case A：新收據與 18 張同雜湊 PNG 同目錄（`$STAGE_DIR`） | `tier1` | 21 | 0 筆缺圖／雜湊／PNG 錯誤；真實攔截 status、`web_release_sha`、`api_release_sha` 與 18 筆 screenshot `release_sha` |
| Case A：新收據與 18 張同雜湊 PNG 同目錄（`$STAGE_DIR`） | `tier2` | 24 | 上述 21 筆 + 禁止 `na_routes`、缺 `/intake/:intakeId` 路由與配對 |
| Case B：repo 內單獨 `generated-visual-receipt.json` | `tier1` | 39 | Case A 的 21 筆 + 18 筆 `original screenshot is missing`（PNG 未入 repo） |
| Case B：repo 內單獨 `generated-visual-receipt.json` | `tier2` | 42 | Case A 的 24 筆 + 18 筆 `original screenshot is missing` |
| Case C：對照組 — 舊手填 `tier1-visual-approval-receipt.json` | `tier1` | 0 | 舊收據偽填 clean 值導致誤放行 |
| Case C：對照組 — 舊手填 `tier1-visual-approval-receipt.json` | `tier2` | 4 | `status`、`na_routes`、missing route、missing pair |

**Case A（`tier1`，21 筆）實際錯誤原文**：
- `remote visual approval status must be approved or automated_approved`
- `remote visual web_release_sha must match release_sha`
- `remote visual api_release_sha must match release_sha`
- `remote visual screenshots[0..17] release_sha must match the canonical release candidate`（共 18 筆）

**Case A（`tier2`，24 筆）實際錯誤原文**：
- `remote visual approval status must be approved`
- `remote visual web_release_sha must match release_sha`
- `remote visual api_release_sha must match release_sha`
- `na_routes are not permitted for tier2 production visual approval`
- `remote visual run is missing a required route`
- `remote visual screenshots[0..17] release_sha must match the canonical release candidate`（共 18 筆）
- `remote visual screenshots are missing a required route/viewport pair`

**Case B（repo 內單獨 JSON，`tier1` 39 筆 / `tier2` 42 筆）**：除 Case A 全部錯誤外，`screenshots[0..17]` 各自多出一筆 `remote visual screenshots[i] original screenshot is missing`。

### 5.2 CLI 驗證（預設路徑 `docs/evidence/operator_console_r7_remote_visual_approval.json`）

> 註：目前 `docs/evidence/gates/RELEASE_GATE_REGISTRY.json` 的 `release.candidate_sha` 為 `f2a97f4308908d14b8d3217841381b8abeb0e7b0`，與本次 Staging #1432 受測 SHA `c5ace8df081bad585bdd837aecd5b87a5a8dd274` 不同。

1. `.venv/bin/python delivery_toolchain/e2e/check_product_grade_ci_gates.py --require-go --report --tier tier1` — **Exit code `1`**
   - `[SKIP] Tier tier1 non-production check does not require Production GO/NO-GO human signoff.`
   - `[FAIL] Package 10 authenticated remote visual approval is incomplete:`
     - `remote visual approval artifact is missing`
2. `.venv/bin/python delivery_toolchain/e2e/check_product_grade_ci_gates.py --require-go --report --tier tier2` — **Exit code `1`**
   - `[FAIL] PRODUCT_RELEASE_GO_NO_GO.md does not authorize release: decision status is 'conditional go for deterministic product E2E and E2E backup/restore proof; remote staging rollout remains conditional on environment configuration', not an unconditional GO.`
   - `[FAIL] Package 10 authenticated remote visual approval is incomplete:`
     - `remote visual approval artifact is missing`

（其餘項目：Package 10 ZIP SHA `d1583a00...`、HTML SHA `cc4e6ae9...`、40 個 screen labels 皆 `[PASS]`。）

## 6. 輸入檔、原始目錄與輸出檔 SHA-256（執行前後不變）

### 6.1 產出檔

| 檔案 | SHA-256 |
|---|---|
| `docs/evidence/completion/ODP-P10-REMOTE-VISUAL-APPROVAL-001/generated-visual-receipt.json` | `4348461135db73cec61473fb0a427c3c3aa273a1c549407fbe1d0266830f64e2` |

### 6.2 唯讀輸入目錄全 21 檔（執行前後 `diff -u` 為空）

| 檔名 | 執行前 SHA-256 | 執行後 SHA-256 | 狀態 |
|---|---|---|---|
| `staging-business-visual-audit.json` | `02a2c15bda9d7fe967367999ad523e0c31f1e9a1a7cf225191f8727f8c9dbea9` | `02a2c15bda9d7fe967367999ad523e0c31f1e9a1a7cf225191f8727f8c9dbea9` | 不變 |
| `tier1-visual-approval-receipt.json` | `8390be3a2065581508172207780f286764466a9370cd18904c0939c6951b124b` | `8390be3a2065581508172207780f286764466a9370cd18904c0939c6951b124b` | 不變 |
| `admin_1440px.png` | `ce1da450e8c849b07cfc0df40686500920d3d9d2c3a99de06fd80042eb2b0cbc` | `ce1da450e8c849b07cfc0df40686500920d3d9d2c3a99de06fd80042eb2b0cbc` | 不變 |
| `govern_1024px.png` | `909cb109b2f82b5f8193bf43c9fdf26e5d01bec71a7536c0c240b0ebdf3625c0` | `909cb109b2f82b5f8193bf43c9fdf26e5d01bec71a7536c0c240b0ebdf3625c0` | 不變 |
| `govern_1440px.png` | `cf4a79007c6328284bdcfa48c073d9c8c7693b1019ef5da18a383c378daf723c` | `cf4a79007c6328284bdcfa48c073d9c8c7693b1019ef5da18a383c378daf723c` | 不變 |
| `govern_390px.png` | `e15bf3dbcef819d9246191d52ecdd048a01e69fc3b8eb6d0e48b6fb8c43867de` | `e15bf3dbcef819d9246191d52ecdd048a01e69fc3b8eb6d0e48b6fb8c43867de` | 不變 |
| `growth_1024px.png` | `cd35a87ea151429f5b3eacf061be9ebb92039fcb097d45d8ee1e5c774f7cc660` | `cd35a87ea151429f5b3eacf061be9ebb92039fcb097d45d8ee1e5c774f7cc660` | 不變 |
| `growth_1440px.png` | `5bde9c927a4ef396e82c362b4058d92cb80675a81a0f508efb6f6b793e81c9e8` | `5bde9c927a4ef396e82c362b4058d92cb80675a81a0f508efb6f6b793e81c9e8` | 不變 |
| `growth_390px.png` | `e35f8d0e21cef9fad85611c5897fcfd201b4d887691d3fa5007913b88bea2014` | `e35f8d0e21cef9fad85611c5897fcfd201b4d887691d3fa5007913b88bea2014` | 不變 |
| `network-listings_1024px.png` | `8dd73bde8d0b09b29ce319f507d586b92ba44663f8d6d9ca960394f764036f3c` | `8dd73bde8d0b09b29ce319f507d586b92ba44663f8d6d9ca960394f764036f3c` | 不變 |
| `network-listings_1440px.png` | `e2a7e476b8e0ae87149bead7a6687f66ca85711bf16eef729755ac22ff8b6ef5` | `e2a7e476b8e0ae87149bead7a6687f66ca85711bf16eef729755ac22ff8b6ef5` | 不變 |
| `network-listings_390px.png` | `e3a023d4c32fa6ce3bd19b9b9834adf0c505878a0817fba16a64edb962a64192` | `e3a023d4c32fa6ce3bd19b9b9834adf0c505878a0817fba16a64edb962a64192` | 不變 |
| `network-radar_1024px.png` | `8dd73bde8d0b09b29ce319f507d586b92ba44663f8d6d9ca960394f764036f3c` | `8dd73bde8d0b09b29ce319f507d586b92ba44663f8d6d9ca960394f764036f3c` | 不變 |
| `network-radar_1440px.png` | `e2a7e476b8e0ae87149bead7a6687f66ca85711bf16eef729755ac22ff8b6ef5` | `e2a7e476b8e0ae87149bead7a6687f66ca85711bf16eef729755ac22ff8b6ef5` | 不變 |
| `network-radar_390px.png` | `3b2ce98dc109aaba7d1569022526e6810d349050d31c911d47fcc61e90f84d05` | `3b2ce98dc109aaba7d1569022526e6810d349050d31c911d47fcc61e90f84d05` | 不變 |
| `operator_1024px.png` | `877735f53fe3f588b64614d0ed8fb274f1f0688330daaaac818d10792bd2efab` | `877735f53fe3f588b64614d0ed8fb274f1f0688330daaaac818d10792bd2efab` | 不變 |
| `operator_1440px.png` | `8761c94d45e704ddec13e82d37d179ece179298bc034a67fd7b4a0026268a337` | `8761c94d45e704ddec13e82d37d179ece179298bc034a67fd7b4a0026268a337` | 不變 |
| `operator_390px.png` | `7f701251840986d437468bcdea7d87be87313f1950f275c8bc8dc35a9f6e3458` | `7f701251840986d437468bcdea7d87be87313f1950f275c8bc8dc35a9f6e3458` | 不變 |
| `store_1024px.png` | `d5598119aa97ee026314d63c65819c08f4d99c640ae850ddaa48597b209f5f3e` | `d5598119aa97ee026314d63c65819c08f4d99c640ae850ddaa48597b209f5f3e` | 不變 |
| `store_1440px.png` | `16f15b4e0bf4db1a997ab6c2e17c24ec50e1bc797873efc280a70d7aa9b22f0a` | `16f15b4e0bf4db1a997ab6c2e17c24ec50e1bc797873efc280a70d7aa9b22f0a` | 不變 |
| `store_390px.png` | `4fb161e2b8a163d305649ca0889ec17a5e6a6568ff82e28b7e371d89d8cb13e9` | `4fb161e2b8a163d305649ca0889ec17a5e6a6568ff82e28b7e371d89d8cb13e9` | 不變 |

## 7. 仍缺的外部條件（由原卡 `ODP-P10-REMOTE-VISUAL-APPROVAL-001` 等待）

1. **`/api/v1/operator/network-scoring` HTTP 503**：slots 9–14（`?tab=radar` 與 `?tab=listings` × 390/1024/1440）各產生 1 筆 console error；需修好後重拍 6 個 slot，或由 Human/Ops 書面裁定。
2. **`/api/v1/platform/release-identity` HTTP 504（`WEB_API_UPSTREAM_TIMEOUT`）**：`vdc_005` 的 `web_release_sha` 與 `api_release_sha` 皆為 `null`；需以非管理員帳號重新取得一致的 web/api release SHA，或附 web/api Cloud Run revision 原始輸出。
3. **`/intake/:intakeId` 無可讀案件**：Staging #1432 `discovered_intake_case.links` 為空（缺 3 個 slot）；tier2 不允許 `na_routes`，需 Human/Ops 提供可讀 intake 補拍或裁定。
4. **Package 10 原稿逐區差異表與 VDC-001～005 人工判讀**：含既有觀察項目（390px 頂部導覽第 5 個 tab 被裁切、`vdc_003` 有 1 個 unlabeled button、目錄中另含 `admin_1440px.png`）。
5. **獨立審查者／Human/Ops 之 tier2 正式核准與候選對齊**：目前 `RELEASE_GATE_REGISTRY.json` 的 `candidate_sha` 為 `f2a97f4308908d14b8d3217841381b8abeb0e7b0`，與本次受測 `c5ace8df081bad585bdd837aecd5b87a5a8dd274` 不同，`PRODUCT_RELEASE_GO_NO_GO.md` 亦尚非無條件 GO。
6. **原卡作廢欄位清理**：原卡先前已被審查者宣告作廢的 `automated_verification=passed/tier1` 欄位仍待 Orchestrator/Human 清除。
