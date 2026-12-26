# SiteScore 啟用條件核對與交接

- 任務：`ODP-SITESCORE-ACTIVATION-READINESS-261227`，接手 `ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001` 的 `dev-prerequisites.md` §4.5、§6.1
- 原作者 Claude（`1c184d13be`、`71eb37c937`），目前負責人 Antigravity3（併入 `origin/dev` `c072343bb8` 與第三輪修正），獨立審查 Codex；核對時間 2026-12-26，程式基準 `c072343bb8`
- 性質：離線核對與交接。測試全用合成資料。本卡沒有登入環境、查詢資料庫、簽核、啟用模型或建立決策
- 第二輪修正 PR #2192 的退回事項：完整模擬核准的測試（第 3 節）、讀回入口與一致性（4.1、4.2）、PG16 標記與 Gate 2 的分界（4.3）、governance 指令與 scope（4.4）
- 第三輪修正 PR #2192 的退回事項：補齊 §4.4 `writes.decision`（`action` 與 `body.action` 相等）及 `writes.export_evidence_package` 必驗欄位（`body.contents`、`body.reason`、`body.dateFrom`、`body.dateTo`、`body.format`），將 `--output` 改為 `"$ODP_LIVE_BUSINESS_JOURNEY_RECEIPT"`，並以既有 `parse_scope`／`journey_scope` 離線驗證合成 scope

## 1. 結論

**SiteScore 維持停用，governance 仍未完成。** 兩個啟用條件都沒有證據：

1. 沒有現行的合格標記數。唯一的收據是 2026-07-25 的 0 筆，資料時點過舊，當時的判定規則也已改過。
2. 沒有獨立標記主管的核准，也沒有指名由誰核准。

目前也**沒有可直接執行的唯讀入口**能取得新的標記數（4.1）。

另有一件事需要負責人決定：Dev 只有模擬資料，而啟用條件要求真實標記（第 5 節）。

## 2. 實證核對

### 2.1 已驗

| 項目 | 結果 | 依據 |
| --- | --- | --- |
| Dev 目前停用 SiteScore | `available=false`、`governedDisabled=true`、`DATA_CONTRACT_NOT_MATURE` | Deploy Dev run `52002455963`，部署 `d31407a43f`，產物 `17935023507` 的 `cloud-run-smoke.json` |
| Dev 回報的標記數來源 | 0／0，`observedAt` 2026-07-25T15:20:00Z，`inventoryVersion` `pg16-production-model-inventory-2026-07-25-v1` | 同上。這是程式內附收據的內容，不是這次部署的讀數 |
| 兩租戶已完成的 SiteScore 決策 | `d4fe5181` 0、`e34f2117` 0（`counted`） | 同產物的 `acceptance-prerequisite-counts.json`，2026-12-26T20:48:58Z，SHA-256 `a850af2423e312cc162cd2e26c4ced8380a00b6c9d65588ad701c0a28703d6d4`，已下載重算相符 |
| 門檻 | 200 | `production_contracts.py` 與 `MODEL_SPECS["sitescore"].minimum_rows` 一致 |

### 2.2 缺件

| 需要的證據 | 現況 |
| --- | --- |
| PG16 `model_ready.candidate_site_view` 現行合格標記數 ≥ 200 | **缺**，現值未知，不是 0 |
| 同一次讀數的 view 版本、安裝檔 SHA-256 與資料時點 | **缺** |
| 可證明唯讀、能一次讀出上述彙總的既有入口 | **缺**，見 4.1 |
| 標記是真實資料的證明 | **缺** |
| 具名的標記主管及其核准 | **缺**。既有交接包只寫 `Human/Ops`，`evidence_owner` 為 `UNVERIFIED` |
| 已登錄並通過驗證的 SiteScore 候選模型 | **沒有找到證據**；由 `ODP-PRODUCTION-MODEL-REGISTRY-001` 負責，目前 `todo` |
| Gate 2 要求的 M6／M12、預測來源、區間與誤差驗證 | **缺**，全部未驗，見 4.3 |
| 模型放行核准與回退版本 | **缺** |
| 兩租戶各一筆正式決策 | **缺**（0／0） |
| 兩租戶各一筆待核准的 `approval_id`、具名核准的 `approval_ref`、已核准的 governance scope | **缺**，沒有找到紀錄，見 4.4 |

### 2.3 不可沿用

| 項目 | 原因 |
| --- | --- |
| 2026-07-25 的 0 筆 | 之後 `candidate_site_view` 的 SQL 改過日結來源與資料可用時間的判定，版本名稱卻仍是 `candidate-site-view-v2`。它不能代表現況，也不能證明現在仍是 0 |
| ForecastOps 的 1,303 筆、交易或訂單筆數 | 不是 SiteScore 標記 |
| 兩租戶決策數 0／0 | 計算的是業務決策，不是標記 |
| `sitescore_gate2_receipt.json` 的 0 筆 | 原因是 `NO_SOURCE_INVENTORY`，表示沒有讀到來源 |
| Dev 模擬資料、本卡的合成測試 | 負責人 2026-12-01 的決定只允許用於 DEV 候選 |

## 3. 判讀收據時要注意

以下是現行程式的行為。本卡以測試或程式核對確認，沒有修改產品程式。

| 行為 | 影響 |
| --- | --- |
| 收據的 `eligible_count` 只看 view 的合格旗標；`observed_count` 才是合格且有標記的筆數 | 兩者都要 ≥ 200，不能只看 `eligible_count` |
| view 版本不符時不會查資料列，但仍可產生收據：記下實際版本，筆數寫 0 | 先核對 `view_version`；不符時的 0 是「沒有計算」 |
| 載入時不檢查收據的時間，也不比對預期版本 | 過期與不同版本須由審查者看 `observed_at`、`view_version` 判定 |
| `auto_seeded` 不是 `false` 就拒絕載入；但產生器一律寫 `false`，也沒有資料來源欄位 | **自行標明為合成的收據會被擋下；從資料庫讀到的模擬資料不會被辨識。** 真實性必須由標記主管確認 |
| 收據與 inventory 輸出都不含 view 安裝檔 SHA-256 | SQL 改過而版本名稱沒改時，兩者的輸出完全相同，分不出來 |
| 收據達到 200 甚至 10,000 筆，SiteScore 仍停用 | 解除停用一定要另做經審查的程式變更 |
| `promote` 只檢查模型放行核准，不檢查標記主管核准，也不因候選標為 `SIMULATED` 而拒絕 | 兩份核准要由審查者分別核對；標記核准目前沒有機器可讀的格式或檢查 |
| `FULL` 只檢查有沒有填回退版本，不核對該版本是否存在或已核准（`product_ops/modeling/release.py:710`、`modules/learninghub/application/release.py:2640`） | 審查者須自行確認回退版本真實、已核准且可用 |
| 模型放行核准沒有到期欄位或時效檢查 | 審查者須核對 `approved_at` 與模型版本 |

測試在 `tests/models/test_model_ready_receipt.py`：

| 情境 | 結果 |
| --- | --- |
| 199 筆 | 未達門檻，不可訓練 |
| 200 筆 | 達到筆數門檻；收據仍不會啟用 SiteScore |
| 旗標合格 200、實際有標記 199 | 未達門檻 |
| 200 筆，但品質只量到 199 筆或完全未量 | 不可訓練 |
| 200 筆，但沒有核准、未決、自己核准、版本不符、角色不符或缺回退版本 | 拒絕放行 |
| **完整模擬**：200 筆、已登錄並通過驗證的候選、綁定同版本的獨立 `FULL` 核准、已核准的回退版本 | 在隔離的記憶體登錄庫放行成功；SiteScore 仍停用，也沒有 production 模型名稱 |
| 同上，但拿前一版的核准放行新版，或沒有回退版本 | 拒絕放行，production 別名不變 |
| 標明為合成的 200 筆收據 | 拒絕載入 |
| 收據檔、SiteScore 項目或必要欄位缺失 | 拒絕 |
| 舊時點、版本名稱含 `SIMULATED` 的收據 | 可以載入，但仍停用，且時點與名稱保留在證據中 |
| 不同 view 版本 | 不查資料列，照實記下該版本，筆數為 0 |
| 相同 view 版本、不同安裝檔 SHA-256 | 收據與 inventory 輸出完全相同，須另外核對雜湊 |
| 合成 `governance` 交接 scope（經既有 `parse_scope`、`journey_scope`） | 欄位齊備時離線接受且 SiteScore 仍停用；缺 `contents`／`reason`／`dateFrom`／`dateTo`／`format`、非 `json` 格式、時窗倒置、`writes.decision.action` 與 `body.action` 不相等，或誤用 `foreign` 取代 `foreign_records` 時，均於寫入前拒絕 |

完整模擬只證明既有放行檢查可以走完，不是 SiteScore 的核准。測試沿用 `tests/integration/` 既有的登錄庫 fixture，標記主管核准不在其中，因為 `promote` 目前不檢查它。

## 4. 接回順序

各步沿用既有入口，不新增審批機制。前一步沒有證據就不做下一步。

| 步驟 | 負責角色 | 要求 | 完成證據 |
| --- | --- | --- | --- |
| 1. 指名標記主管 | 專案負責人 | 不可是標記提供者、模型訓練者或放行申請人 | 具名紀錄 |
| 2. 讀回標記數 | 有資料庫讀取授權的操作人 | **目前無法執行**：先補唯讀入口（4.1），並符合同一快照的要求（4.2） | 同一快照的收據、inventory 欄位與 view 安裝檔 SHA-256 |
| 3. 標記核准 | 步驟 1 的標記主管 | 核對真實性、90 日成熟度、來源與時點。Gate 2 的項目另計（4.3） | 綁定步驟 2 收據雜湊與安裝檔 SHA-256 的具名核准 |
| 4. 訓練與登錄 | `ODP-PRODUCTION-MODEL-REGISTRY-001` | 既有 `train`，`--data-origin` 照實填寫 | 模型版本、資料雜湊、指標與模型卡 |
| 5. 模型放行核准 | `model-review-board` 或 `model-risk-owner`，不可是申請人 | 具名核准須綁定模型版本。先以 `SHADOW` 驗證；執行環境只使用 production 別名，所以之後還要一份 `FULL` 核准，並附已核准的回退版本。第一版沒有先前的 production 可回退，核准人須在核准中寫明回退方式 | 核准檔與放行紀錄 |
| 6. 解除停用 | `sitescore-platform-team`，另由獨立審查者審查 | 更新內附收據、`production_contracts.py`、`check_live_e2e_gate.py` 的 `GOVERNED_DISABLED_SERVICES` 及相關測試 | 已合併的 PR |
| 7. 部署後驗證 | 部署負責人 | SiteScore 顯示 `available=true` 且綁定步驟 5 的版本；`governedDisabled=false`；live gate 通過 | 同一 SHA 的部署產物 |
| 8. 兩租戶各一筆決策 | 各租戶的業務人員 | 見 4.4 | 計數收據兩租戶都 ≥ 1 |
| 9. 回到原卡 | `ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001` | 依 4.4 備妥已核准的 scope，執行 governance | 原卡的驗收收據 |

**步驟 6、7 的先後：** live gate 不允許停用中的服務有 production 別名，而解除停用後沒有別名也會失敗。模型別名與解除停用的版本要安排在同一次上線。

### 4.1 讀回入口：目前是缺件

以下入口都查過，沒有一個可以直接交給操作人執行：

| 既有入口 | 不能用的原因 |
| --- | --- |
| `python -m product_ops.modeling.release inventory` | 說明寫 `without mutation`，但 `release.py:1146` 以預設值建立 `PostgresEngine`，啟動時會執行 `apply_runtime_migration`。資料庫沒有目前的 fingerprint 時，會寫入 DDL 與 migration 紀錄 |
| `python -m product_ops.modeling.model_ready_receipt generate` | 經 `models/model_ready/storage.py:166` 建立連線，問題相同 |
| `python -m product_ops.modeling.install_views inventory` | 不套用 migration，但只數前置資料，自己也註明不是合格標記數 |
| `python -m product_ops.modeling.sitescore_outcome_benchmark` | 沒有設為唯讀交易；讀出逐筆資料，不是彙總；預設輸出會覆寫已簽入的 Gate 2 收據 |
| Dev 部署的 `acceptance_prerequisite_counts` | 交易確實唯讀，但只數管理員、受邀帳號與決策，沒有標記數 |

**在補上入口之前，不要對任何環境執行前兩個指令。**

建議的補法是擴充最後一項，不另建入口。`cloud_run_job_entrypoint.py` 的 `_read_only_transaction` 已使用 `REPEATABLE READ`、`READ ONLY`，且不套用 migration。在同一個交易內加讀 4.2 的欄位即可；讀不到時照現行規則標為 `unknown`，不可寫成 0。要注意：

- 這條交易的單一查詢上限是 10 秒，標記統計可能超時。
- migration 工作只在 staging、production 的 `full` 設定安裝 model-ready view，不在 Dev 安裝。Dev 的 view 是否存在、是哪一版，目前未知。

這需要修改產品程式，不在本卡範圍，已列入第 5 節。

### 4.2 同一來源與時點的核對

收據、inventory 與安裝檔雜湊若分三次讀取，不能證明是同一份資料。**只接受同一個 `REPEATABLE READ READ ONLY` 交易讀出的結果**，並逐項核對：

| 核對項目 | 必須符合 |
| --- | --- |
| 資料庫與交易 | 記下 `current_database()`、`current_user` 與交易時間；`transaction_read_only` 為 `on` |
| 部署版本 | 部署計數收據的 `release_sha` 是目前部署的 SHA。model-ready 收據本身沒有這個欄位 |
| view 版本 | 收據 `view_version` ＝ inventory `contract_version` ＝ `MODEL_SPECS["sitescore"].expected_view_version` |
| view 內容 | `model_ready.view_contracts.installer_sha256` ＝ 該部署 SHA 中 `product_ops/modeling/sql/model_ready_views.sql` 的 SHA-256。基準 `c072343bb8` 為 `b57c67786a4f28fac238820800a50145f1209b7ee0c5f401126095d33d61899f` |
| 契約狀態 | inventory `contract_trainable` 為 `true`、`blocked_reason` 為空 |
| 筆數 | 收據 `eligible_count` ＝ inventory `eligible_row_count`；收據 `observed_count` ＝ inventory `labeled_row_count`；兩組都 ≥ 200 |
| 品質 | inventory `quality_measured_row_count` ≥ 200 |
| 時點 | 收據 `observed_at` 就是上述交易時間；`temporal_min`、`temporal_max` 有值並附上 |
| 收據完整性 | 以 `compute_receipt_sha256` 重算，與 `integrity.content_sha256` 相同 |

**任一項缺少、不符或為 `unknown`，整份讀回作廢，SiteScore 維持停用。** 不可只換掉不符的那一項，也不可把兩次讀取拼成一份；要在新的交易重讀全部欄位。安裝檔雜湊之後若改變，先前的讀回與標記核准都失效。

### 4.3 PG16 訓練標記與 Gate 2 是兩件事

| | PG16 訓練標記（本卡的停用條件） | Gate 2（`intake_packet.md` 的交接包） |
| --- | --- | --- |
| 內容 | ≥ 200 筆 90 日已實現淨營收標記，加上獨立標記主管核准 | 下表全部項目 |
| 依據 | `production_contracts.py` 的 `activation_gate` | `docs/evidence/models/sitescore/human-data-gate/`、`models/sitescore/opening_outcome.py` |
| 權責 | 停用契約屬 `sitescore-platform-team`；標記主管尚未指名 | 真實結果資料屬 Human/Ops（`ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001`）；預測來源屬工程（`ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001`） |

**200 筆 90 日標記通過，不代表 Gate 2 通過；反之亦然。** 步驟 3 的標記核准不能當成 Gate 2 的證據。Gate 2 目前為 `FAIL_CLOSED`，以下各項都沒有驗證：

| Gate 2 另外要求 | 現況 |
| --- | --- |
| M6、M12 已實現營收與覆蓋率 ≥ 70% | **未驗**；現行 view 只有 90 日營收，沒有 M6／M12 營收欄位 |
| 受治理的預測，並綁定模型版本、資料快照與產物來源（prediction lineage） | **未驗**；收據的配對預測為 0 |
| 預測覆蓋率 ≥ 70% | **未驗** |
| 預測區間上下界覆蓋率 ≥ 70%、P80 覆蓋率 ≥ 70% | **未驗**；現行 view 沒有區間欄位 |
| 90 日、M6、M12 的標準化誤差各 ≤ 0.25，且不得以實際值充當預測 | **未驗** |
| 資料快照 ID 與 SHA-256、成熟母體雜湊、具名證據負責人、截止時點 | **未驗** |

Gate 2 報表的判讀由 `ODP-SITESCORE-GATE2-REPORT-261227` 處理，本卡不改。

### 4.4 決策與 governance 如何接回原卡

**步驟 8：兩租戶各一筆已完成的決策**

- 在 `d4fe5181` 與 `e34f2117` 各走一次正式流程：評分、`POST /decisions` 送審、`POST /decisions/{id}/decision` 決定。
- 送審人與決定人必須不同。`expansion_user` 可送審；`site_reviewer` 或 `executive` 可決定。
- `APPROVED` 或 `REJECTED` 都算完成。核准還需要開啟 `high_risk.sitescore.approve`；它預設關閉，須雙人核准。
- 不可直接寫入資料庫湊數。

**步驟 9：scope 必須先核准再執行。** 使用原卡既有的 `odp.live-business-journey-scope`（`schema_version` 2）。由具名的人核准後填入 `authorized_by` 與 `authorization_ref`，並綁定這次部署的 `release_sha` 與 `manifest_digest`；換版就要重新核准。`journeys.governance` 需要：

| 欄位 | 內容 | 現況 |
| --- | --- | --- |
| `tenant_id`／`foreign_tenant_id` | `d4fe5181-da2c-5438-bd12-230036ea6f59`／`e34f2117-de4b-478c-82fd-13c4ef428d42` | 已知 |
| `records.evidence_decision_id` | 主租戶步驟 8 **已完成**的決策 ID | 缺 |
| `foreign_records.evidence_decision_id` | 另一租戶步驟 8 **已完成**的決策 ID，不可與主租戶相同 | 缺 |
| `records.approval_id` | 主租戶 governance 清單中狀態為 `pending` 的核准 ID。執行時會真的被決定，不可用步驟 8 的決策 ID 代替 | 缺 |
| `foreign_records.approval_id` | 另一租戶的待核准 ID，不可與主租戶相同；用來驗證跨租戶會被拒絕。程式不會證明它存在，須附該租戶自己的讀取結果 | 缺 |
| `approval_ref` | 具名業務核准的紀錄編號，涵蓋上述四個 ID 與下列動作 | 缺 |
| `actors`、`account_ids` | `primary`、`exporter`、`foreign_exporter`、`denied` 各一個不同帳號 | 缺，見原卡 `dev-prerequisites.md` 4.4 |
| `writes.decision` | `action` 為 `approve`、`return` 或 `reject`；`body.action` **必須等於 `writes.decision.action`**（`live_business_journeys.py:6191–6210`）；`body.reason` 必填且為去頭尾空白的非空字串（`return`／`reject` 至少 10 字，`:6272–6280`、`:6317–6328`）；選填 `body.actorName` 若提供，須等於 `account_ids.primary` | 待核准 |
| `writes.export_evidence_package` | `action` 為 `export`；以下必驗欄位由 `_governance_export_body_problems` 檢查（`live_business_journeys.py:6281–6285`、`:3329–3402`）：`body.modules` 為 `["SiteScore"]`；`body.decisionId` 去頭尾空白非空且等於 `records.evidence_decision_id`；`body.expectedDecisionVersion` 為嚴格整數 ≥ 1（該決策版本）；`body.contents` 為非空不重複子集合（可選 `decision_log`／`Decision Log`、`audit`／`Audit Trail`）；`body.reason` 為去頭尾空白的非空匯出理由；`body.dateFrom`、`body.dateTo` 為合法去頭尾空白的 ISO-8601 日期（`YYYY-MM-DD`）或時間戳，且 `dateFrom <= dateTo`；`body.format` 去頭尾空白後須為 `json`（不分大小寫）。選填欄位僅限 `programLabel`（去頭尾空白非空字串）、`expectedDocumentSha256`（64 位小寫 hex）、`retentionPolicy`（僅限 `"audit-5y"`）；其他未知或授權欄位一律拒絕 | 待核准 |

欄位名稱是 `foreign_records`。驗收程式註解與規格中的 `foreign.` 只是內部縮寫，寫進 scope 不會被讀取（`live_business_journeys.py:6156`）。

**指令**（由原卡執行；本卡沒有執行）：

```bash
python3 delivery_toolchain/e2e/live_business_journeys.py \
  --journey governance --evidence-class SIMULATED \
  --api-url "$ODP_LIVE_E2E_API_URL" --web-url "$ODP_LIVE_E2E_WEB_URL" \
  --release-manifest "$ODP_RELEASE_MANIFEST_PATH" \
  --expected-sha "$ODAY_RELEASE_SHA" \
  --expected-manifest-digest "$ODP_RELEASE_MANIFEST_DIGEST" \
  --scope "$ODP_LIVE_JOURNEY_SCOPE_PATH" \
  --output "$ODP_LIVE_BUSINESS_JOURNEY_RECEIPT"
```

- `ODP_LIVE_BUSINESS_JOURNEY_RECEIPT` 須指向專用的 SIMULATED 收據路徑（不可指向 LIVE 預設路徑或既有非 SIMULATED 檔案，見 `_simulated_output_conflict`），或省略 `--output` 以使用預設 SIMULATED 收據路徑。
- scope 內的 `evidence_class` 也必須是 `SIMULATED`，否則程式拒絕執行。SIMULATED 收據不能當成 LIVE 驗收。
- 帳號密碼只放在既有的環境變數，不寫進 scope、指令或收據。
- 缺任何一項時，程式在寫入前就停止。

## 5. 交回 Supervisor

| 事項 | 需要誰 |
| --- | --- |
| 指名 SiteScore 標記主管（步驟 1） | 專案負責人 |
| 決定 governance 要等真實標記，還是另行核准以模擬資料在 Dev 啟用 SiteScore。現行條件不允許後者 | 專案負責人 |
| 另開工程卡，依 4.1 擴充既有的唯讀計數收據，並輸出 4.2 的欄位。**這是步驟 2 的前提** | Supervisor |
| 入口上線後，指派有授權的人讀回並依 4.2 核對 | Supervisor |
| 核准 governance scope，並提供 `approval_ref` 與兩租戶的待核准 ID（4.4） | 專案負責人；由原卡接回 |
| 讓 `promote` 檢查標記主管核准 | 已有卡：`ODP-SITESCORE-LABEL-PROMOTION-GATE-261227` |

其他五組流程不依賴 SiteScore 決策，不受本卡影響。
