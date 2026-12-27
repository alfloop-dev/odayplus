# SiteScore 啟用條件核對與交接

- 任務：`ODP-SITESCORE-ACTIVATION-READINESS-261227`，接手 `ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001` 的 `dev-prerequisites.md` §4.5、§6.1
- 原作者 Claude（`1c184d13be`、`71eb37c937`），前負責人 Antigravity3（第三輪修正 `5e86f5f577`、第四輪修正 `f2999ef645`），目前負責人 Antigravity2（PR #2192 第四輪退回後由自動重派接手，第五／六輪修正），獨立審查 Codex；核對時間 2026-12-27，程式基準 `bf683659d7`
- 性質：離線核對與交接。測試全用合成資料。本卡沒有登入環境、查詢資料庫、簽核、啟用模型或建立決策
- 第二輪修正 PR #2192 的退回事項：完整模擬核准的測試（第 3 節）、讀回入口與一致性（4.1、4.2）、PG16 標記與 Gate 2 的分界（4.3）、governance 指令與 scope（4.4）
- 第三輪修正 PR #2192 的退回事項：補齊 §4.4 `writes.decision`（`action` 與 `body.action` 相等）及 `writes.export_evidence_package` 必驗欄位（`body.contents`、`body.reason`、`body.dateFrom`、`body.dateTo`、`body.format`），將 `--output` 改為 `"$ODP_LIVE_BUSINESS_JOURNEY_RECEIPT"`，並以既有 `parse_scope`／`journey_scope` 離線驗證合成 scope
- 第四輪修正 PR #2192 的退回事項：補齊 §4.4 步驟 8 正式入口（`sitescore.py` 原生 API 與 Network UI `network_reviews.py`）之 `If-Actor-Match`／`expected_actor_subject_id`／`expected_tenant_id`、送審冪等鍵、保留報告、有效 reviewer group、摘要、決策 `expected_version`、職責分離與兩租戶各自終態讀回；補齊 §4.4 步驟 9 治理執行前 `GET /api/v1/audit/evidence/sources` 與歷史讀回之封閉條件（唯一來源、雙租戶隔離、候選、正整數版本、64 位小寫十六進位摘要、期間涵蓋於 `[dateFrom, dateTo]`）；新增兩組沿既有入口執行的離線正反例測試（第 3 節）；查明舊版 `5e86f5f577` 之 PR #2192 CI 狀態（三個 GitHub Actions workflow attempt 1 全數成功：`CI` run `52026660764` 29 jobs 成功、1 job 略過 [`Request automatic dev release after checks`]，無失敗 job；`EMGI consumer repository boundary` run `52026660675` 成功；`Tooling scope review gate` run `52026660794` 成功。當時唯一的 1 項失敗是 GitHub Commit Status `task-review-gate` [status ID `62616351970`、`62617053231`，`"Review rejected or reopened. Task status is in_progress"`]，屬第三輪退修重開看板狀態所致，並非 CI job 失敗）。舊版宣告驗證收據 `cfbfe36fdcf6a7d2`（exit 0、182.413 秒）僅適用 `5e86f5f577`，保留為歷史紀錄
- 第五輪修正 PR #2192（退回 SHA `f2999ef645`，舊版宣告驗證收據 `bf4dbc00c7feba7d` exit 0、541.213 秒保留為歷史紀錄）：(1) 修正 §4.1、§4.2、§5 之真實標記讀回交接（Dev 僅有模擬資料且 `_emit_acceptance_prerequisite_counts` 僅在 Dev 執行、`model_ready_install` 僅限 staging/production `full`，已授權真實來源／目標環境與擷取路徑交回 Supervisor 與 `ODP-MODEL-READY-RECEIPT-ORIGIN-261227` 決定，並明訂舊收據重讀條件及訓練快照／選取範圍對回核准來源與時點之規則）；(2) 將第 3 節完整模擬改用單一 200 筆合成 `model_ready.candidate_site_view` 經既有 `PostgresModelReadySource` → `build_receipt` → `inventory` → `train(spec=SITESCORE, data_origin="simulated")` → `promote`（移除 ForecastOps `prepare_candidate` 借代），分別揭露已驗的模型放行與未驗的具名標記核准（`ODP-SITESCORE-LABEL-PROMOTION-GATE-261227`），並將首版可執行回退列為放行前缺件（自指僅屬隔離 fixture 限制）；(3) 補齊 §4.4 步驟 8 原生 API（必填 `body.actor`、實際作者仍取已驗證 principal、`APPROVE`／`REJECT` 非空 `reason`、`APPROVE` 對應 `GO` 需完整財務輸入與回收期）與 Network UI（直接接正式 UI 或明列 `submission-context`／`decision-context` 必填欄位、動作條件與讀回）契約與離線正反例測試；(4) 修正 §4.4 步驟 9 匯出人授權為 `dev-prerequisites.md` §4.4 之兩租戶雙角色組合與 `HIGHLY_RESTRICTED` 範圍（單一 `auditor` 或 `compliance_officer` 皆不足），正例改由步驟 8 產生的正式版本 3 決策經 `GeneralSiteScoreExportFactory` + `GeneralSiteScoreEvidencePreview.sources()` 讀回接續 `JourneyRunner.read_record()`
- 第六輪修正 PR #2192（退回 SHA `d8770ca84ea88a362066957e59e5d05ca1f5b719`，舊版宣告驗證收據 `cfcd415970936b2b` exit 0、360.203 秒僅適用 `d8770ca84e`，保留為歷史紀錄；併入最新 `origin/dev` `bf683659d7`）：(1) 完整模擬改用一致的 `observed_at = 2026-10-17T00:00:00Z` 與強制成熟度截止／半開 SQL 界線的 `_TemporalSiteScoreQueryClient`（200 筆成熟＋5 筆逾期未成熟排除；`2026-01-01` 舊收據保留為獨立反例）；(2) §4、§4.2 明確分開核准的半開查詢區間 `[bounds.start, bounds.end)` 與實際資料閉區間 `[temporal_min, temporal_max]`、補 `query_sha256` 僅綁參數無法證明可變 view 內容之反例與快照內容對照要求，明訂真實來源 `release_sha` 須取目標環境部署／安裝證據，並將真實資料訓練負責人與授權交回 Supervisor／專案負責人（`ODP-PRODUCTION-MODEL-REGISTRY-001` 僅獲准 `SIMULATED` Dev 候選）；(3) §4.4 步驟 8 交回兩租戶各自兩位合格人員與候選／listing 授權範圍（`dev-prerequisites.md:184–195` 僅列一位外租戶匯出身分），並校準 `APPROVE`/`GO` 之 `economics_assessment`（`status == "available"`）條件與 Network UI 空白 Header 錯誤碼；(4) §4.4 步驟 9 釐清 `governance` 清單 `pending` 可能含他模組 canonical 投影（仍會被 `POST /api/v1/operator/governance/decisions` 以 `409` 拒絕）、交回確認 `primary` 具 `intervention:APPROVE`（單一 `executive` 無此權限），並校準 `sources` 最低分類為 `CONFIDENTIAL` 及 `create` 為 v1 稽核事件、`decision.history` 從 v2 `submit` 起算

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
| 可證明唯讀、已授權真實來源／目標環境且能一次讀出上述彙總的既有擷取入口 | **缺（待 Supervisor 與 `ODP-MODEL-READY-RECEIPT-ORIGIN-261227` 決定）**，見 4.1 |
| 標記是真實資料的證明 | **缺** |
| 具名的標記主管及其核准 | **缺**。既有交接包只寫 `Human/Ops`，`evidence_owner` 為 `UNVERIFIED` |
| 已登錄並通過驗證的 SiteScore 候選模型 | **沒有找到證據**；`ODP-PRODUCTION-MODEL-REGISTRY-001`（`todo`）僅獲准訓練與登錄 `SIMULATED` Dev 候選（原卡 `dev-prerequisites.md:243–245`），真實資料訓練負責人與授權仍缺，交回 Supervisor／專案負責人確認 |
| Gate 2 要求的 M6／M12、預測來源、區間與誤差驗證 | **缺**，全部未驗，見 4.3 |
| 模型放行核准與首版可執行回退候選／機制 | **缺**。首版 `FULL` 前尚無先前已核准的 `PREVIOUS_PRODUCTION` 別名可執行實際 `ROLLBACK`（見第 3 節、步驟 5） |
| 兩租戶各一筆正式決策 | **缺**（0／0）；亦缺兩租戶各自兩位具 `CONFIDENTIAL`、選定入口模組範圍與候選／listing 授權之合格送審與獨立決定人員（原卡 `dev-prerequisites.md:184–195` 僅為外租戶列一位待指派匯出身分），見 4.4 |
| 兩租戶各一筆待核准的 `approval_id`、具名核准的 `approval_ref`、已核准的 governance scope | **缺**，沒有找到紀錄；主租戶 `records.approval_id` 須為可經 `POST /api/v1/operator/governance/decisions` 決定的 `pending` 項目（不得為他模組 canonical 投影），且 `primary` 須具 `intervention:APPROVE`（單一 `executive` 無此權限），見 4.4 |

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
| `FULL` 只檢查有沒有填回退版本字串，不核對該版本是否存在或已核准（`product_ops/modeling/release.py:710`、`modules/learninghub/application/release.py:2640`）；且既有 `product_ops/modeling/README.md:175–177` 規定首版可進 `SHADOW`，不得未備已核准回退候選就直接 `FULL`。實際 `ROLLBACK` 另要求不同、未封鎖且已核准的 `PREVIOUS_PRODUCTION` 別名，而第一版 `FULL` 不會設定該別名（`modules/learninghub/application/release.py:975–1009, 1026–1034`） | 首版可執行回退屬於**放行前缺件**。隔離測試中以自指 `sim-1` 通過 `FULL` 字串檢查只是 fixture 限制，**不能**視為首版 `FULL` 或實際回退已驗；審查者須另確認正式首版回退方案與不同之已核准回退版本 |
| 模型放行核准沒有到期欄位或時效檢查 | 審查者須核對 `approved_at` 與模型版本 |

測試在 `tests/models/test_model_ready_receipt.py`：

| 情境 | 結果 |
| --- | --- |
| 199 筆 | 未達門檻，不可訓練 |
| 200 筆 | 達到筆數門檻；收據仍不會啟用 SiteScore |
| 旗標合格 200、實際有標記 199 | 未達門檻 |
| 200 筆，但品質只量到 199 筆或完全未量 | 不可訓練 |
| 200 筆，但沒有核准、未決、自己核准、版本不符、角色不符或缺回退版本 | 拒絕放行 |
| **完整模擬（單一 SiteScore 合成訓練證據）**：同一份 205 筆合成 `model_ready.candidate_site_view`（`candidate-site-view-v2`、`realized_90d_net_revenue`）配合 `observed_at = 2026-10-17T00:00:00Z` 與強制成熟度截止（`label_maturity_time <= observed_at`）及半開 SQL 區間（`bounds.start <= opened_on < bounds.end`）的 `_TemporalSiteScoreQueryClient`，流經 `PostgresModelReadySource` → `build_receipt` → `inventory` → `train(spec=SITESCORE, data_origin="simulated")` → `promote`（核准時間亦對齊 `2026-10-17T00:00:00Z`） | 驗證時點一致性與截止排除：提前一日（`2026-10-16`）僅 199 筆成熟不可訓練；於 `2026-10-17` 恰計入 200 筆成熟列（`2026-01-01..2026-07-19`）並排除 5 筆逾期未成熟列（`2026-07-20..2026-07-24`）。實證半開查詢 `[temporal_min, temporal_max)`（`[2026-01-01, 2026-07-19)`）會漏掉最後一天跌至 199 筆並遭 `train` 拒絕，較寬上界仍只載入 200 筆成熟列；改以 `[2026-01-01, 2026-07-20)`（`temporal_max + 1 day`）完成訓練與快照對齊。舊 `2026-01-01` 收據案例保留為獨立反例。另驗證 SiteScore 候選快照與來源／版本對齊（`candidate-site-view-v2`、`sitescore-realized-90d-net-revenue-v1`、`SIMULATED`，未使用 ForecastOps `prepare_candidate`／`w4_revenue`）、`SHADOW` 首版放行成功、`FULL` 無回退目標被拒，以及 SiteScore 仍維持停用；並實證首版以自指 `sim-1` 寫入 `FULL` 不會設定 `PREVIOUS_PRODUCTION`，實際 `ROLLBACK` 會失敗（`rollback requires the approved previous production version`）。`sim-2` 僅在有不同已核准回退目標 `sim-1` 時完成 `FULL` 與 `PREVIOUS_PRODUCTION` 綁定 |
| 相同來源版本、相同半開查詢區間但內容遭變動 | `PostgresModelReadySource.load` 回傳完全相同的 `query_sha256` 而 `rows` 不同，證實 `query_sha256` 只綁查詢參數、無法證明可變 view 的同一批資料內容 |
| 同上，但拿前一版的核准放行新版，或沒有回退版本 | 拒絕放行，production 別名不變 |
| 標明為合成的 200 筆收據 | 拒絕載入 |
| 收據檔、SiteScore 項目或必要欄位缺失 | 拒絕 |
| 舊時點、版本名稱含 `SIMULATED` 的收據 | 可以載入，但仍停用，且時點與名稱保留在證據中 |
| 不同 view 版本 | 不查資料列，照實記下該版本，筆數為 0 |
| 相同 view 版本、不同安裝檔 SHA-256 | 收據與 inventory 輸出完全相同，須另外核對雜湊 |
| 合成 `governance` 交接 scope（經既有 `parse_scope`、`journey_scope`） | 欄位齊備時離線接受且 SiteScore 仍停用；缺 `contents`／`reason`／`dateFrom`／`dateTo`／`format`、非 `json` 格式、時窗倒置、`writes.decision.action` 與 `body.action` 不相等，或誤用 `foreign` 取代 `foreign_records` 時，均於寫入前拒絕 |
| 步驟 8 正式原生 API（`apps/api/app/routes/sitescore.py` + `NetworkReviewService`，隔離 SQLite、兩合成租戶） | 正例：兩租戶依序送審（`201`、冪等重播 `idempotentReplay=true`）→ 不同決策者決定（主租戶 `APPROVED`、另一租戶 `REJECTED`，`version=3`；故意傳入偽造 `body.actor` 時，實際寫入 `history[-1].actor` 仍為已驗證 `principal.subject_id`）→ 各租戶 `GET /api/v1/sitescore/decisions/{id}` 讀回終態（跨租戶 `404`），SiteScore 仍停用；另驗僅具 `economics_assessment={"status": "available"}`（無舊版財務欄位）之保留報告可通過 `APPROVE`/`GO`。反例：缺或空 `body.actor`（`422`）、`APPROVE`／`REJECT` 空白 `reason`（`409`）、缺 `available` `economics_assessment` 與完整財務輸入／回收期卻送 `APPROVE`/`GO`（`409`）、缺或不符 `If-Actor-Match`／`expected_actor_subject_id`／`expected_tenant_id`（`409 ACTOR_CONTEXT_CONFLICT`）、缺或衝突 `Idempotency-Key`、空白 `submission_summary`、無效 `reviewer_group_id`、缺或錯 `expected_version`、同人自決 SoD（`403`）、缺保留報告（`409 IMMUTABLE_RETAINED_REPORT_REQUIRED`）及跨租戶報告／決策操作（`404`）均於寫入前拒絕；owner 層級另驗 `INTERNAL` 分類（含 HTTP `x-clearance: INTERNAL` → `403`）、模組範圍不符（`operator_console` vs `sitescore`）及候選／listing 超出 `region_ids` 範圍皆被拒 |
| 步驟 8 正式 Network UI 綁定入口（`apps/api/app/routes/operator_modules/network_reviews.py`，同一 `NetworkReviewService`） | 正例：`submission-context` → `submit` → 獨立決策者 `decision-context`（確認 `canDecide=true` 與 6 個 `target` 綁定欄位）→ `POST .../decision`（帶齊 `If-Match: W/"2"`、`If-Actor-Match`、`Idempotency-Key`、6 個 `target` 欄位、`reason` ≥ 10 字、`overrideAck=true`）→ `version=3`，兩端（`GET /api/v1/operator/network-reviews` 與 `GET /api/v1/sitescore/decisions/{id}`）讀回終態一致。反例：缺前置頭或純空白 `Idempotency-Key`（`428 DECISION_PRECONDITIONS_REQUIRED`）、純空白 `If-Match`（`409 DECISION_VERSION_CONFLICT`）、純空白 `If-Actor-Match`（`409 ACTOR_CONTEXT_CONFLICT`）、`reason` 不足 10 字（`422`）、`WAIT` 缺 `conditions`（`422`）、`RETURN` 缺 `requiredData`（`422`）、覆寫建議未勾 `overrideAck`（`422`）及 `expectedApprovalId` 不符（`409 DECISION_CONTEXT_CONFLICT`）均於寫入前拒絕 |
| 步驟 9 治理前置讀回與決定入口（`GeneralSiteScoreExportFactory` + `GeneralSiteScoreEvidencePreview.sources()` → `JourneyRunner.read_record`；`GET /api/v1/operator/governance/snapshot` + `POST /api/v1/operator/governance/decisions`） | 正例：兩租戶真實步驟 8 產生的版本 3 決策（`decision.history` 為 v2 `submit` → v3 終態，另有恰好 1 筆 v1 `sitescore.decision.v1` `create` 稽核事件）經正式來源 owner 驗證授權（`auditor`+`site_reviewer` 或 `compliance_officer`+`site_reviewer`、`HIGHLY_RESTRICTED` 且 `ledger_observer_coverage.complete=true`；另驗 `CONFIDENTIAL` 可讀 `sources()` 但 ledger `observer_coverage.complete=false`）並讀回 `decision_version == 3`，送入 `JourneyRunner.read_record` 且期間落在 `[dateFrom, dateTo]`（含恰好等於邊界）時通過 `read:governance_history`，SiteScore 仍停用。授權與入口反例：單一 `auditor`、單一 `compliance_officer` 或 `INTERNAL` 等級於 `sources()` 被 `SiteScoreEvidenceDenied` 拒絕；`PENDING_REVIEW` 之 SiteScore 決策投影進 governance snapshot（`status="pending"`）後，呼叫 `POST /api/v1/operator/governance/decisions` 仍回 `409`（須改走其 canonical 入口）；單一 `executive` 無 `intervention:APPROVE`（呼叫回 `403`）。執行器反例：來源缺失／重複、跨租戶決策或租戶欄位洩漏（`tenant-isolation`）、缺 `candidate_id`、非嚴格正整數（`bool`／`0`）或與 `expectedDecisionVersion` 不符之 `decision_version`、非法 `source_digest`、來源期間早於 `dateFrom`／晚於 `dateTo`／起訖倒置，皆於開啟寫入前（`writes_armed=False`、0 筆異動請求）阻斷 |

完整模擬分別揭露兩件事：
- **本測試已驗**：單一 200 筆合成 `model_ready.candidate_site_view` 資料集（`candidate-site-view-v2`、`realized_90d_net_revenue`）可流經既有 `PostgresModelReadySource`、`build_receipt`、`inventory`、`train(spec=SITESCORE, data_origin="simulated")` 與 `promote`；SiteScore 模型放行核准之版本綁定、驗證、backtest、GCS 產物檢查通過且 SiteScore 仍停用。
- **本測試未驗（仍屬放行前缺件）**：(1) **具名獨立標記主管核准**——`promote` 目前不檢查標記核准，也不因候選標為 `SIMULATED` 而拒絕，須沿 `ODP-SITESCORE-LABEL-PROMOTION-GATE-261227` 接回；(2) **首版可執行回退**——第一版 `FULL` 不會設定 `PREVIOUS_PRODUCTION`，實際 `ROLLBACK` 會失敗，測試中以自指 `sim-1` 通過 `FULL` 字串檢查僅為隔離 fixture 限制，不得當成首版 `FULL` 或回退已驗。

## 4. 接回順序

各步沿用既有入口，不新增審批機制。前一步沒有證據就不做下一步。

| 步驟 | 負責角色 | 要求 | 完成證據 |
| --- | --- | --- | --- |
| 1. 指名標記主管 | 專案負責人 | 不可是標記提供者、模型訓練者或放行申請人 | 具名紀錄 |
| 2. 讀回標記數 | 有已授權真實來源讀取權的操作人（待 Supervisor 指派） | **目前無法執行**：先由 Supervisor 與 `ODP-MODEL-READY-RECEIPT-ORIGIN-261227` 決定已授權真實來源／目標環境與唯讀擷取路徑（4.1），並符合同一快照與重讀規則（4.2） | 同一 `REPEATABLE READ READ ONLY` 交易的收據、inventory 欄位、來源憑據與 view 安裝檔 SHA-256 |
| 3. 標記核准 | 步驟 1 的標記主管 | 核對真實性、90 日成熟度、來源與時點。Gate 2 的項目另計（4.3） | 綁定步驟 2 收據雜湊與安裝檔 SHA-256 的具名核准 |
| 4. 訓練與登錄 | **待 Supervisor／專案負責人指派與授權**（既有 `ODP-PRODUCTION-MODEL-REGISTRY-001` 僅獲准訓練與登錄 `SIMULATED` Dev 候選，原卡 `dev-prerequisites.md:243–245`） | 既有 `train`，`--data-origin` 照實填寫；分開核准的半開查詢區間 `[bounds.start, bounds.end)` 與實際資料閉區間 `[temporal_min, temporal_max]`，確認 `label_maturity_time <= observed_at`、對回步驟 2／3 核准來源與安裝檔 SHA-256，並附可驗的來源快照或內容對照，缺件即阻擋（4.2） | 模型版本、目標環境 `release_sha`、`dataset_snapshot_id`／SHA-256、來源快照內容對照、`query_sha256`、指標與模型卡 |
| 5. 模型放行核准 | `model-review-board` 或 `model-risk-owner`，不可是申請人 | 具名核准須綁定模型版本。先以 `SHADOW` 驗證（`product_ops/modeling/README.md:175–177`）；執行環境只使用 production 別名，所以之後還要一份 `FULL` 核准，並附**不同且已核准的可執行回退版本**。第一版沒有先前的 `PREVIOUS_PRODUCTION` 別名，實際 `ROLLBACK` 會失敗（`modules/learninghub/application/release.py:975–1009, 1026–1034`），**首版可執行回退為放行前缺件**；標記核准機器檢核另由 `ODP-SITESCORE-LABEL-PROMOTION-GATE-261227` 接回 | 核准檔、可執行回退方案與放行紀錄 |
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

**在補上已授權的唯讀擷取入口之前，不要對任何環境執行前兩個指令。**

**真實證據接回尚無可用入口（交回 Supervisor 與 `ODP-MODEL-READY-RECEIPT-ORIGIN-261227`）：**

核對 `product_ops/deployment/cloud_run_job_entrypoint.py` 可知，現有部署工作無法靠「擴充 Dev 計數收據」取得真實標記：

- `_emit_acceptance_prerequisite_counts` **僅在 `ODP_DEPLOY_ENV == "dev"` 執行**（`:352–360`），且單一查詢上限 10 秒。
- `_install_model_ready_schema`（`model_ready_install`）**僅在 `ODP_RELEASE_PROFILE == "full"` 且 `ODP_DEPLOY_ENV in {"staging", "production"}` 執行**（`:404–407`），不在 Dev 安裝 `model_ready` view。
- Dev 目前只有模擬資料（`seed-dev-data`），因此擴充 Dev 的計數欄位仍無法取得真實標記。

本卡不開通環境、也不實作新入口。**已授權真實來源／目標環境與唯讀擷取路徑仍待 Supervisor 與既有 `ODP-MODEL-READY-RECEIPT-ORIGIN-261227` 決定**，且任何後續採用的擷取路徑都必須保留三項不變條件：

1. **同交易唯讀**：在單一 `REPEATABLE READ READ ONLY` 交易內讀完所有欄位，不得呼叫 `apply_runtime_migration` 或寫入任何 DDL。
2. **未知即拒**：無法讀取、缺來源憑據、版本不符或逾時一律標為 `unknown` 或拒絕生成，絕不可填入 `0` 充當實測。
3. **合成限制**：不得把模擬資料或 `seed-dev-data` 標成真實資料；負責人 2026-12-01 的決定只允許模擬資料用於 DEV 候選。

### 4.2 同一來源與時點的核對

收據、inventory 與安裝檔雜湊若分三次讀取，不能證明是同一份資料。**只接受同一個 `REPEATABLE READ READ ONLY` 交易讀出的結果**，並逐項核對：

| 核對項目 | 必須符合 |
| --- | --- |
| 資料庫與交易 | 記下 `current_database()`、`current_user` 與交易時間；`transaction_read_only` 為 `on` |
| 部署版本 | 真實來源所在目標環境之部署或安裝證據中的 `release_sha`（Dev 專用 `acceptance-prerequisite-counts.json` 不可替代 staging／production 真實來源證據）。model-ready 收據本身沒有這個欄位 |
| view 版本 | 收據 `view_version` ＝ inventory `contract_version` ＝ `MODEL_SPECS["sitescore"].expected_view_version` |
| view 內容 | `model_ready.view_contracts.installer_sha256` ＝ 該部署 SHA 中 `product_ops/modeling/sql/model_ready_views.sql` 的 SHA-256。基準 `bf683659d7` 為 `b57c67786a4f28fac238820800a50145f1209b7ee0c5f401126095d33d61899f` |
| 契約狀態 | inventory `contract_trainable` 為 `true`、`blocked_reason` 為空 |
| 筆數 | 收據 `eligible_count` ＝ inventory `eligible_row_count`；收據 `observed_count` ＝ inventory `labeled_row_count`；兩組都 ≥ 200 |
| 品質 | inventory `quality_measured_row_count` ≥ 200 |
| 時點 | 收據 `observed_at` 就是上述交易時間；`temporal_min`、`temporal_max` 有值並附上 |
| 收據完整性 | 以 `compute_receipt_sha256` 重算，與 `integrity.content_sha256` 相同 |

**任一項缺少、不符或為 `unknown`，整份讀回作廢，SiteScore 維持停用。** 不可只換掉不符的那一項，也不可把兩次讀取拼成一份；要在新的交易重讀全部欄位。

**何時必須重讀舊收據（舊收據失效與重讀條件）：**

- 2026-07-25 的 v1 收據（`pg16-production-model-inventory-2026-07-25-v1`）只保留為歷史證據，不可沿用、不可自行補寫來源，必須重新取得同一交易的新讀回。
- 符合以下任一條件時，先前收據與其綁定的標記核准立即失效，必須以**新的單一 `REPEATABLE READ READ ONLY` 交易**重讀上表全部欄位：
  1. `product_ops/modeling/sql/model_ready_views.sql` 或 `model_ready.view_contracts.installer_sha256` 改變（即使 `view_version` 仍維持 `candidate-site-view-v2`）。
  2. `view_version` 或 `MODEL_SPECS["sitescore"].expected_view_version` 改變。
  3. 目標環境、資料庫或部署 `release_sha` 改變。
  4. 任一欄位缺失、不符或為 `unknown`。
  5. `integrity.content_sha256` 驗證失敗，或來源憑據無法證實。
  6. 來源資料內容或成熟母體更新，或預計訓練的觀察截止／實際資料閉區間 `[temporal_min, temporal_max]` 異於已核准收據的 `observed_at`／`[temporal_min, temporal_max]`。

**訓練資料快照與選取範圍如何對回獨立主管核准的來源與時點：**

`BoundedModelTrainingRelease.train`（`product_ops/modeling/release.py`）會記錄並封裝 `--start`／`--end`（`DataBounds`）、`--max-rows`、`--data-origin`、`source_relation = model_ready.candidate_site_view`、`query_sha256`、`dataset_snapshot_id`、`dataset_snapshot_sha256`、`row_count` 與 snapshot `time_range`。接回步驟 4／5 時須分開**核准的半開查詢區間**與**實際資料閉區間**，並補齊**同一批來源內容證明**：

- **半開查詢區間 vs 實際資料閉區間（`models/model_ready/storage.py:274–305, 408–419`）**：inventory 的 `temporal_min`、`temporal_max` 是合格且有標記列中**實際開店日 `opened_on` 的最小值與最大值**（閉區間 `[temporal_min, temporal_max]`），而訓練 SQL 使用半開區間 `opened_on >= bounds.start AND opened_on < bounds.end`。**不可把整個半開區間限在 `[temporal_min, temporal_max)`**——恰好 200 筆時會漏掉 `opened_on == temporal_max` 那一天，跌至 199 筆並遭 `train` 拒絕。應分開驗證：
  1. 查詢區間滿足 `bounds.start <= temporal_min` 且 `bounds.end > temporal_max`（例如設 `bounds.end = temporal_max + 1 day` 的 `00:00Z`），確保涵蓋最後一天。
  2. 實際載入列與快照之開店日全數落在閉區間 `[temporal_min, temporal_max]` 內，且所有列皆滿足 `label_maturity_time <= observed_at`（`product_ops/modeling/sql/model_ready_views.sql:1344`）。
- **來源與目標環境版本對齊**：訓練來源的環境／資料庫、目標環境部署／安裝證據提供的 `release_sha`（不可沿用 Dev 專用 `acceptance-prerequisite-counts.json`）、`view_version` 與 `model_ready.view_contracts.installer_sha256` 必須與步驟 2 收據及步驟 3 具名核准完全相同。
- **可驗的來源快照或內容對照（缺件即阻擋）**：後續 `train` 會重新查詢可變的 `model_ready.candidate_site_view`，而 `query_sha256`（`models/model_ready/storage.py:454–465`）**只雜湊查詢參數**（relation、required_columns、bounds、max_rows），**不綁定實際列內容**。因此僅來源版本與邊界相符，不足以證明 `train` 讀到與步驟 2／3 核准同一批資料。接回時必須提出可驗的來源快照或內容對照（對回 `dataset_snapshot_id`、`dataset_snapshot_sha256`、逐列內容摘要與 `row_count`）；缺此證明時一律阻擋放行。
- `--data-origin` 必須照實對應已核准的資料來源類別（真實 vs `SIMULATED`）。目前 `promote` 尚未在程式內強制檢核標記核准與快照綁定，已交由 `ODP-SITESCORE-LABEL-PROMOTION-GATE-261227` 處理。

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

在 `d4fe5181-da2c-5438-bd12-230036ea6f59` 與 `e34f2117-de4b-478c-82fd-13c4ef428d42` 各經正式評分取得該租戶保留報告（retained report）後，走下列任一 production wiring 正式入口（底層共用 `modules/opsboard/application/network_reviews.py` 的 `NetworkReviewService` 與 `network_review_submission.py`）；不可直接寫入資料庫湊數。

**兩租戶人員與候選範圍前提（交回原卡與 Supervisor 補齊）：**

- 依 `modules/opsboard/application/network_review_submission.py:48–76` 與 `modules/opsboard/application/network_reviews.py:1133–1152`，送審與決定除登入身分與租戶外，還同時要求：(1) 權限等級至少 `CONFIDENTIAL`；(2) 選定入口的模組範圍（原生 API 須具 `sitescore`；Network UI 須具 `operator_console`）；(3) 同租戶候選與其連結的 `listing` **皆落在該人員的授權範圍內**；(4) 職責分離（SoD）：每租戶必須是兩位不同的合格人員（一位送審、一位獨立決定）。
- **目前缺口**：原卡 `dev-prerequisites.md:184–195` 僅為外租戶 `e34f2117` 列出一筆待指派的匯出身分（`sim-acc-foreign-exporter-01`），**無法證成外租戶已有兩位合格的步驟 8 人員**，也未證成兩租戶各有授權範圍內的候選、`listing` 與保留報告。這部分交回原卡及 Supervisor／專案負責人指名與開通。

1. **原生 SiteScore API 正式入口**（`apps/api/app/routes/sitescore.py`，前綴 `/api/v1/sitescore`，production wiring 掛載 `review_service_resolver`）
   - 送審 `POST /api/v1/sitescore/decisions`（權限 `sitescore:EXECUTE`，`expansion_user` 可送審）：
     - 登入身分與租戶核對（`sitescore.py:464–466`）：Header `If-Actor-Match` 與 body `expected_actor_subject_id` 皆須等於 `principal.subject_id`，body `expected_tenant_id` 須等於 `principal.tenant_id`；任一缺失或不符皆在寫入前回 `409 ACTOR_CONTEXT_CONFLICT`。
     - 冪等與送審欄位（`network_reviews.py:520–543`、`network_review_submission.py:214–226`）：必填 Header `Idempotency-Key`（缺回 `409 IDEMPOTENCY_KEY_REQUIRED`；同 key 不同 payload 回 `409 IDEMPOTENCY_PAYLOAD_CONFLICT`）；body 必填本租戶保留報告 `report_id`、非空 `created_by`、去空白非空 `submission_summary`（否則 `409 SUBMISSION_SUMMARY_REQUIRED`）、有效 `reviewer_group_id`（須屬 `shared.auth.rbac.ROLE_PERMISSIONS` 具 `sitescore:APPROVE` 之群組：`site_reviewer` 或 `executive`，否則 `409 SERVER_REVIEWER_GROUP_REQUIRED`）。
   - 決定 `POST /api/v1/sitescore/decisions/{decision_id}/decision`（權限 `sitescore:APPROVE`，`site_reviewer` 或 `executive` 可決定）：
     - 登入身分與租戶核對（`sitescore.py:502–504`）：Header `If-Actor-Match` 與 body `expected_actor_subject_id` 須等於 `principal.subject_id`，body `expected_tenant_id` 須等於 `principal.tenant_id`；缺失或不符回 `409 ACTOR_CONTEXT_CONFLICT`。
     - 必填 `body.actor`（`sitescore.py:61–67, 499–508`）：`DecisionPayload.actor` 為 `Field(min_length=1)`，缺失或空字串會回 `422`；但實際寫入稽核與決策歷史的作者仍以已驗證的 `principal.subject_id` 為準，不採用 `body.actor`。
     - 職責分離（`network_reviews.py:1078–1092`）：決策者必須不同於已驗證的送審人（`submitted_by`）與原建立者（`created_by`），否則回 `403 proposer cannot approve own submission`。
     - 理由、財務輸入與動作對應（`shared/workflow/sitescore.py:587–620`、`modules/sitescore/domain/scoring.py:400–416`）：body `action` 須為大寫 `DecisionAction` 值（`APPROVE`、`REJECT` 或 `REQUEST_REVISION`；小寫回 `422`）；`APPROVE` 與 `REJECT` 皆須去空白非空的 `body.reason`（否則 `409`）。`APPROVE` 對應 `network_action = "GO"`、`REJECT` 對應 `"REJECT"`；因此 `APPROVE` 除須開啟 `high_risk.sitescore.approve`（預設關閉，須雙人核准）外，保留報告的 `has_financial_result` 亦須為真——符合以下**任一**條件即可：(a) `economics_assessment` 具 `status == "available"`；或 (b) 具備完整舊版財務欄位（`buildout_capex`、`gross_margin_ratio` ≤ 1、`monthly_rent`）與有效 `payback_period`（`p10 <= p50 <= p90` 且 `p50 == payback_p50_months`）。兩者皆缺回 `409 GO requires the retained report's complete financial inputs and payback`。
     - 版本與保留報告（`network_reviews.py:1144–1161`）：body 必填嚴格正整數 `expected_version` 且須等於現行 `decision.version`（否則 `409 DECISION_VERSION_CONFLICT`）；該決策之不可變保留報告須為 `available`（否則 `409 IMMUTABLE_RETAINED_REPORT_REQUIRED`）。`APPROVED` 或 `REJECTED` 皆算完成。
   - 兩租戶各自終態讀回：各以本租戶登入身分呼叫 `GET /api/v1/sitescore/decisions/{decision_id}`（`sitescore.py:559–572`），確認 `decision_status` 為 `APPROVED` 或 `REJECTED`、記錄實際正整數 `version`（供步驟 9 `expectedDecisionVersion` 核對；正式來源要求 `version >= 3` 且含完整轉移歷史），並確認跨租戶不可讀（回 `404`）。

2. **Network UI 正式入口**（直接操作現行正式 Network UI，或其對應 API `apps/api/app/routes/operator_modules/network_reviews.py:69–106, 150–225`、`modules/opsboard/application/network_reviews.py:563–595, 1190–1257`，前綴 `/api/v1/operator/network-reviews`，同一 `NetworkReviewService` owner；兩個寫入 body 皆為 `extra="forbid"`）：
   - **送審**：先呼叫 `GET /api/v1/operator/network-reviews/candidates/{candidate_id}/submission-context`，再呼叫 `POST /api/v1/operator/network-reviews/candidates/{candidate_id}/submit`：
     - 必填 Header：`If-Actor-Match`（須等於 `principal.subject_id`，否則 `409 ACTOR_CONTEXT_CONFLICT`）、`Idempotency-Key`。
     - 必填 body 欄位（取自 `submission-context` `target` 與呼叫者身分）：`expectedReportId`、`expectedReportVersion`（嚴格正整數）、`expectedLatestReportId`、`expectedLatestReportVersion`（嚴格正整數）、`decisionId`（可為 `null`）、`expectedDecisionVersion`（可為 `null` 或嚴格正整數）、`expectedCandidateReviewId`（可為 `null`）、`expectedCandidateState`、`expectedCandidateDigest`（64 位小寫 hex）、`submissionSummary`（去空白非空）、`reviewerGroupId`（`site_reviewer` 或 `executive`）、`expectedActorSubjectId`、`expectedTenantId`。
   - **決定**：由另一位具 `sitescore:APPROVE` 角色之決策者先呼叫 `GET /api/v1/operator/network-reviews/{review_id}/decision-context?candidateId=<candidate_id>`（確認 `canDecide == true`），再呼叫 `POST /api/v1/operator/network-reviews/{review_id}/decision`：
     - 必填 Header（`apps/api/app/routes/operator_modules/network_reviews.py:171–178`）：`If-Match: W/"<expectedDecisionVersion>"`、`If-Actor-Match`、`Idempotency-Key`。三者任一缺失或空字串，或 **`Idempotency-Key` 為純空白**，回 `428 DECISION_PRECONDITIONS_REQUIRED`；`If-Match`（含純空白）與版本不符回 `409 DECISION_VERSION_CONFLICT`；`If-Actor-Match`（含純空白）與 `principal.subject_id` 不符回 `409 ACTOR_CONTEXT_CONFLICT`。
     - 必填 body 欄位（取自 `decision-context` `target` 與呼叫者身分）：`decision`（`GO`／`WAIT`／`RETURN`／`REJECT`；供步驟 8／9 終態使用者為 `GO`／`WAIT` → `APPROVED` 或 `REJECT` → `REJECTED`，`RETURN` 會退回 `DRAFT`）、`reason`（去空白至少 10 字，否則 `422`）、`expectedCandidateId`、`expectedCandidateDigest`（`^[0-9a-f]{64}$`）、`expectedDecisionVersion`（嚴格正整數）、`expectedReportId`、`expectedReportVersion`（嚴格正整數）、`expectedApprovalId`、`expectedActorSubjectId`、`expectedTenantId`（`target` 任一不符回 `409 DECISION_CONTEXT_CONFLICT`；租戶不符回 `409 TENANT_CONTEXT_CONFLICT`）。
     - 依動作必填條件（`modules/opsboard/application/network_reviews.py:1190–1257`）：`WAIT` 必填非空 `conditions`（否則 `422`）；`RETURN` 必填非空字串清單 `requiredData`（否則 `422`）；覆寫系統建議時 `overrideAck` 必須為 `true`（否則 `422`）；`GO` 另須開啟 `high_risk.sitescore.approve` 且保留報告 `has_financial_result` 為真（`economics_assessment` 為 `available` 或具備完整舊版財務欄位與回收期，`scoring.py:400–416`）。
   - **兩租戶終態讀回**：各以本租戶登入身分呼叫 `GET /api/v1/operator/network-reviews` 與 `GET /api/v1/sitescore/decisions/{decision_id}`（跨租戶 `404`），確認終態並記錄實際正整數 `version`（≥ 3 且具完整轉移歷史）。

**步驟 9：scope 必須先核准再執行。** 使用原卡既有的 `odp.live-business-journey-scope`（`schema_version` 2）。由具名的人核准後填入 `authorized_by` 與 `authorization_ref`，並綁定這次部署的 `release_sha` 與 `manifest_digest`；換版就要重新核准。`journeys.governance` 需要：

| 欄位 | 內容 | 現況 |
| --- | --- | --- |
| `tenant_id`／`foreign_tenant_id` | `d4fe5181-da2c-5438-bd12-230036ea6f59`／`e34f2117-de4b-478c-82fd-13c4ef428d42` | 已知 |
| `records.evidence_decision_id` | 主租戶步驟 8 **已完成**的決策 ID | 缺 |
| `foreign_records.evidence_decision_id` | 另一租戶步驟 8 **已完成**的決策 ID，不可與主租戶相同 | 缺 |
| `records.approval_id` | 主租戶 governance 清單中狀態為 `pending`、**且可由 `POST /api/v1/operator/governance/decisions` 決定**的核准 ID（不可用步驟 8 的決策 ID 代替；清單可能含其他模組持有的 canonical 投影，通過 runner 的 `pending` 讀回後，仍會被既有入口以 `GovernanceConflict` 拒絕，見 `live_business_journeys.py:1510–1517, 1562`、`modules/opsboard/application/governance.py:1012–1019, 1062–1069`） | 缺 |
| `foreign_records.approval_id` | 另一租戶的待核准 ID，不可與主租戶相同；用來驗證跨租戶會被拒絕。程式不會證明它存在，須附該租戶自己的讀取結果 | 缺 |
| `approval_ref` | 具名業務核准的紀錄編號，須明確確認涵蓋上述四個 ID（特別是主租戶同一筆可由 `POST /api/v1/operator/governance/decisions` 決定的待核准項目）與下列動作 | 缺 |
| `actors`、`account_ids` | `primary`、`exporter`、`foreign_exporter`、`denied` 各一個不同帳號。`primary` 須具 `intervention:APPROVE`（`live_business_journeys.py:1516`）；依 `shared/auth/rbac.py:134–138, 172–179`，`operations_manager` 具備此權限，**單一 `executive` 沒有此權限** | 缺，見原卡 `dev-prerequisites.md` 4.4 |
| `writes.decision` | `action` 為 `approve`、`return` 或 `reject`；`body.action` **必須等於 `writes.decision.action`**（`live_business_journeys.py:6191–6210`）；`body.reason` 必填且為去頭尾空白的非空字串（`return`／`reject` 至少 10 字，`:6272–6280`、`:6317–6328`）；選填 `body.actorName` 若提供，須等於 `account_ids.primary` | 待核准 |
| `writes.export_evidence_package` | `action` 為 `export`；以下必驗欄位由 `_governance_export_body_problems` 檢查（`live_business_journeys.py:6281–6285`、`:3329–3402`）：`body.modules` 為 `["SiteScore"]`；`body.decisionId` 去頭尾空白非空且等於 `records.evidence_decision_id`；`body.expectedDecisionVersion` 為嚴格整數 ≥ 1（該決策版本）；`body.contents` 為非空不重複子集合（可選 `decision_log`／`Decision Log`、`audit`／`Audit Trail`）；`body.reason` 為去頭尾空白的非空匯出理由；`body.dateFrom`、`body.dateTo` 為合法去頭尾空白的 ISO-8601 日期（`YYYY-MM-DD`）或時間戳，且 `dateFrom <= dateTo`；`body.format` 去頭尾空白後須為 `json`（不分大小寫）。選填欄位僅限 `programLabel`（去頭尾空白非空字串）、`expectedDocumentSha256`（64 位小寫 hex）、`retentionPolicy`（僅限 `"audit-5y"`）；其他未知或授權欄位一律拒絕 | 待核准 |

欄位名稱是 `foreign_records`。驗收程式註解與規格中的 `foreign.` 只是內部縮寫，寫進 scope 不會被讀取（`live_business_journeys.py:6156`）。

**步驟 9 執行前治理讀回與封閉條件（`read:governance_history`，`live_business_journeys.py:7980–8341`）**

即使 scope 通過 `parse_scope`／`journey_scope`，執行器在開啟任何寫入（`writes_armed`）前，仍會由兩租戶的匯出人（`exporter`、`foreign_exporter`）各自執行以下唯讀前置檢查。**匯出人不可只指派單一 `auditor` 或 `compliance_officer`**：來源 owner `GeneralSiteScoreEvidencePreview._authorize`（`modules/opsboard/audit/application/evidence_general_preview.py:31–39`、`evidence_general_admission.py:48`）同時檢查 `audit:EXPORT`、`operator_console:VIEW`、`sitescore:VIEW`、模組／候選範圍及 `SUPPORTED_CLASSIFICATION`（`CONFIDENTIAL`）；**而 `GET /api/v1/audit/evidence/ledger` 之 `observer_coverage`（`evidence_general_read.py:53, 103–126`）另要求 `HIGHLY_RESTRICTED`（`covers_all_classifications=true`）才能通過步驟 9 前置檢查**；依 `shared/auth/rbac.py:127–132, 163–165, 189–197`，單一 `auditor` 缺 `sitescore:VIEW`，單一 `compliance_officer` 缺 `operator_console:VIEW` 與 `sitescore:VIEW`。請沿原卡 `dev-prerequisites.md` §4.4 既有授權辦理兩租戶匯出帳號（全租戶無範圍限制、不含 `operations_manager`／`executive`／`platform_admin`）：

| 位置 | 租戶 | 必要角色組合（擇一） | 範圍與分類 |
| --- | --- | --- | --- |
| `exporter`（例：`sim-acc-exporter-01`） | `d4fe5181-da2c-5438-bd12-230036ea6f59` | **`auditor` + `site_reviewer`** 或 **`compliance_officer` + `site_reviewer`** | 全租戶（模組／候選軸留空），分類 **`HIGHLY_RESTRICTED`** |
| `foreign_exporter`（例：`sim-acc-foreign-exporter-01`） | `e34f2117-de4b-478c-82fd-13c4ef428d42` | **`auditor` + `site_reviewer`** 或 **`compliance_officer` + `site_reviewer`** | 全租戶（模組／候選軸留空），分類 **`HIGHLY_RESTRICTED`** |

- `GET /api/v1/audit/evidence/sources`（`audit:EXPORT` + `operator_console:VIEW` + `sitescore:VIEW`；端點本身最低分類為 **`CONFIDENTIAL`**，而步驟 9 整體前置檢查因下方 `ledger` 要求仍須指派 **`HIGHLY_RESTRICTED`**）
- `GET /api/v1/audit/evidence/exports`（`audit:VIEW`）
- `GET /api/v1/audit/evidence/ledger`（`audit:EXPORT`）
- `GET /api/v1/operator/governance/evidence-packages`（`operator_console:VIEW`）

任一條件不符即於寫入前阻斷（零筆異動請求送出）：

| 讀回條件 | 必須符合 |
| --- | --- |
| 租戶標記與支援清單 | 各回應不可攜帶異租戶 `tenant_id`；`supported_modules` 為 `["SiteScore"]`、`supported_sections` 為 `["decision_log", "audit"]`；`sources` 必為物件陣列 |
| 各租戶唯一來源 | 主租戶 `sources` 對應 `records.evidence_decision_id` 須恰好 1 筆；另一租戶 `sources` 對應 `foreign_records.evidence_decision_id` 須恰好 1 筆（缺失或重複皆拒） |
| 無跨租戶洩漏 | 主租戶 `sources`／`exports`／`evidence-packages` 不得出現 `foreign_records.evidence_decision_id`；另一租戶不得出現 `records.evidence_decision_id`；兩租戶 `export_id` 不得重疊（失敗分類 `tenant-isolation`） |
| 來源欄位與歷史合法性 | 兩租戶唯一來源皆須具非空 `candidate_id`、嚴格正整數 `decision_version >= 1`（runner 拒絕 `bool`／字串／0／負數；**正式來源 owner `sitescore_evidence.py:273–324, 338–345` 另要求 `decision_version >= 3`：`create` 為 v1 稽核事件 [`sitescore.decision.v1`、`metadata.version == 1`]，`decision.history` 則從 v2 `submit` 起算至終態決定 [`2..decision.version`]，且每筆皆須具恰好一筆對應稽核事件**）、64 位小寫十六進位 `source_digest`（`^[0-9a-f]{64}$`），以及可解析 ISO-8601 且 `period_start <= period_end` |
| 主租戶版本綁定 | 主租戶來源 `decision_version` 須等於 scope 的 `writes.export_evidence_package.body.expectedDecisionVersion` |
| 核准窗口完整涵蓋主來源期間 | scope 核准的 `[dateFrom, dateTo]`（`[from_time, to_time]`）須完整涵蓋主租戶來源期間（`req_from <= period_start <= period_end <= req_to`）；來源期間早於 `dateFrom` 或晚於 `dateTo` 一律在寫入前被拒 |
| Ledger 與既有歷史一致性 | 兩租戶 `GET /api/v1/audit/evidence/ledger` 須回傳本租戶 UUID、非負整數 `tenant_retained_count`、64 位小寫 hex `tenant_retained_digest` 與完整 `observer_coverage`；既有 `exports`／`evidence-packages` 須通過 `evaluate_governance_export_history` |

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
| 決定已授權真實標記來源／目標環境與唯讀擷取路徑（4.1；Dev 僅有模擬資料且 `_emit_acceptance_prerequisite_counts` 僅限 Dev，`model_ready_install` 僅限 staging/production `full`），須保留同交易唯讀、未知即拒、合成限制、4.2 重讀條件與訓練快照對回規則。**這是步驟 2 的前提** | Supervisor 與 `ODP-MODEL-READY-RECEIPT-ORIGIN-261227` |
| 入口確定並上線後，指派有授權的人讀回並依 4.2 核對 | Supervisor |
| 決定並驗證首版可執行回退方案／已核准 `PREVIOUS_PRODUCTION` 別名（第 3 節、步驟 5；第一版 `FULL` 不會設定它且自指不可視為已驗） | Supervisor 與模型放行負責人 |
| 指派並授權步驟 4 真實資料訓練之負責人與來源快照／內容對照機制（既有 `ODP-PRODUCTION-MODEL-REGISTRY-001` 僅獲准 `SIMULATED` Dev 候選；`query_sha256` 僅綁參數無法證成可變 view 內容相同；真實來源 `release_sha` 須取目標環境部署／安裝證據） | Supervisor 與專案負責人 |
| 補齊步驟 8 兩租戶各自兩位合格送審與獨立決定人員（須具 `CONFIDENTIAL`、入口模組範圍 `sitescore` 或 `operator_console` 及授權內之候選／`listing`／保留報告；`dev-prerequisites.md:184–195` 僅為外租戶列一位待指派匯出身分） | Supervisor 與專案負責人；由原卡接回 |
| 核准 governance scope，確認 `approval_ref` 涵蓋同一筆可由 `POST /api/v1/operator/governance/decisions` 決定的 `pending` 項目（非他模組 canonical 投影）、`primary` 具 `intervention:APPROVE`（`operations_manager`，非單一 `executive`），依 `dev-prerequisites.md` §4.4 備妥兩租戶匯出帳號（`auditor`+`site_reviewer` 或 `compliance_officer`+`site_reviewer`、`HIGHLY_RESTRICTED`），並提供兩租戶待核准 ID（4.4） | 專案負責人；由原卡接回 |
| 讓 `promote` 檢查標記主管核准，並將訓練快照／選取範圍綁定回步驟 2／3 核准來源與時點 | 已有卡：`ODP-SITESCORE-LABEL-PROMOTION-GATE-261227` |

其他五組流程不依賴 SiteScore 決策，不受本卡影響。
