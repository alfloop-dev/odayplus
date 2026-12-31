# SiteScore 啟用條件核對與交接

- 任務：`ODP-SITESCORE-ACTIVATION-READINESS-261227`，接手 `ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001` 的 `dev-prerequisites.md` §4.5、§6.1
- 原作者 Claude（`1c184d13be`、`71eb37c937`），前負責人 Antigravity3（第三輪修正 `5e86f5f577`、第四輪修正 `f2999ef645`），前負責人 Antigravity2（第五／六輪修正），原負責人 Pi（第七輪從 `f80318874e05e4276fb181ed8f997ce95cfcf5d0` 接手，第八至十二輪續修），第十三輪協助租約執行 Antigravity3（從 `0847ec8d945de1d8c992cb03c5de69983ca2b329` 接續 PR #2192，不改原負責人），前負責人 Antigravity4（第十四輪從 `11842f30e6341e894d0acb58116132bf0d917f48` 接續 PR #2192），前負責人 Claude（第十五輪從 `c5b2a10fc8393e9b3c7c9a714bbc6a1812f812be` 接續，見 §15；第十六輪從 `3d8f0e5335b2a0ac20276048d76f7b605f0c1ee8` 接續，見 §16；第十七輪從 `5f502225b38a8cbdeda141cdb94a6fcd2b8c58a4` 接續，見 §17），現任負責人 Claude2（第十八輪從 `0a1dc3e9d1a543bddd3abb76fba7fe1b98bd3bd4` 接續，見 §18；第十九輪從 `67d809b0a3cf10ca09290ce315e53a65b4f58c3b` 接續，見 §19），第二十輪協助租約執行 Antigravity4（從 `6cd0c76a9c5a74363690d1d4642fcb41f63b5be5` 接續 PR #2192，不改原負責人，見 §20），第二十一至二十六輪由 Claude2 接回並送審（見 §21–§26），獨立審查 Codex2（第二十一輪起；先前為 Codex）；核對時間 2026-12-30，本輪程式基準 `05c50890f2ff`（#2277，正常 merge `20535d6b24f9`，見 §26；第二十四、二十五輪為 `2d40837611dc`；第二十三輪為 `4a70a48a6e98`；第二十二輪為 `b1a6430c0ab1`；第二十一輪為 `b5f88a072368`；第十八至二十輪基準為 `1159b5cddabd`；先前各輪基準保留於歷史紀錄。下文標示基準 `b0c385360760` 的現行行為在新基準未變，依據見 §15–§20。第二十七輪由 `ODP-MODEL-READY-RECEIPT-ORIGIN-261227` 負責人 Antigravity 起草、Claude 同步送審、Antigravity2 依裁定 v26 退修訂正、Antigravity 依裁定 v29 把收據規則集中到 §3 R1–R14、依裁定 v36 改為每條一句結論加函式與測試、依裁定 v40 補上 §4.2 核對時點與 R5、R9 的適用條件、Claude2 依第五次退修後的裁定把對照範圍擴大到整份檔案，只更新收據相關敘述：#2225 已把收據 writer 改為 schema v2，§1–§5 的收據敘述與受影響行號改以基準 `221e349431d9`（含 #2225 合併 `92a7e340f3d9`）為準，獨立審查 Codex，見 §27）
- 性質：離線核對與交接。測試全用合成資料。本卡沒有登入環境、查詢資料庫、簽核、啟用模型或建立決策
- 第二輪修正 PR #2192 的退回事項：完整模擬核准的測試（第 3 節）、讀回入口與一致性（4.1、4.2）、PG16 標記與 Gate 2 的分界（4.3）、governance 指令與 scope（4.4）
- 第三輪修正 PR #2192 的退回事項：補齊 §4.4 `writes.decision`（`action` 與 `body.action` 相等）及 `writes.export_evidence_package` 必驗欄位（`body.contents`、`body.reason`、`body.dateFrom`、`body.dateTo`、`body.format`），將 `--output` 改為 `"$ODP_LIVE_BUSINESS_JOURNEY_RECEIPT"`，並以既有 `parse_scope`／`journey_scope` 離線驗證合成 scope
- 第四輪修正 PR #2192 的退回事項：補齊 §4.4 步驟 8 正式入口（`sitescore.py` 原生 API 與 Network UI `network_reviews.py`）之 `If-Actor-Match`／`expected_actor_subject_id`／`expected_tenant_id`、送審冪等鍵、保留報告、有效 reviewer group、摘要、決策 `expected_version`、職責分離與兩租戶各自終態讀回；補齊 §4.4 步驟 9 治理執行前 `GET /api/v1/audit/evidence/sources` 與歷史讀回之封閉條件（唯一來源、雙租戶隔離、候選、正整數版本、64 位小寫十六進位摘要、期間涵蓋於 `[dateFrom, dateTo]`）；新增兩組沿既有入口執行的離線正反例測試（第 3 節）；查明舊版 `5e86f5f577` 之 PR #2192 CI 狀態（三個 GitHub Actions workflow attempt 1 全數成功：`CI` run `52026660764` 29 jobs 成功、1 job 略過 [`Request automatic dev release after checks`]，無失敗 job；`EMGI consumer repository boundary` run `52026660675` 成功；`Tooling scope review gate` run `52026660794` 成功。當時唯一的 1 項失敗是 GitHub Commit Status `task-review-gate` [status ID `62616351970`、`62617053231`，`"Review rejected or reopened. Task status is in_progress"`]，屬第三輪退修重開看板狀態所致，並非 CI job 失敗）。舊版宣告驗證收據 `cfbfe36fdcf6a7d2`（exit 0、182.413 秒）僅適用 `5e86f5f577`，保留為歷史紀錄
- 第五輪修正 PR #2192（退回 SHA `f2999ef645`，舊版宣告驗證收據 `bf4dbc00c7feba7d` exit 0、541.213 秒保留為歷史紀錄）：(1) 修正 §4.1、§4.2、§5 之真實標記讀回交接（Dev 僅有模擬資料且 `_emit_acceptance_prerequisite_counts` 僅在 Dev 執行、`model_ready_install` 僅限 staging/production `full`，已授權真實來源／目標環境與擷取路徑交回 Supervisor 與 `ODP-MODEL-READY-RECEIPT-ORIGIN-261227` 決定，並明訂舊收據重讀條件及訓練快照／選取範圍對回核准來源與時點之規則）；(2) 將第 3 節完整模擬改用單一 200 筆合成 `model_ready.candidate_site_view` 經既有 `PostgresModelReadySource` → `build_receipt` → `inventory` → `train(spec=SITESCORE, data_origin="simulated")` → `promote`（移除 ForecastOps `prepare_candidate` 借代），分別揭露已驗的模型放行與未驗的具名標記核准（`ODP-SITESCORE-LABEL-PROMOTION-GATE-261227`），並將首版可執行回退列為放行前缺件（自指僅屬隔離 fixture 限制）；(3) 補齊 §4.4 步驟 8 原生 API（必填 `body.actor`、實際作者仍取已驗證 principal、`APPROVE`／`REJECT` 非空 `reason`、`APPROVE` 對應 `GO` 需完整財務輸入與回收期）與 Network UI（直接接正式 UI 或明列 `submission-context`／`decision-context` 必填欄位、動作條件與讀回）契約與離線正反例測試；(4) 修正 §4.4 步驟 9 匯出人授權為 `dev-prerequisites.md` §4.4 之兩租戶雙角色組合與 `HIGHLY_RESTRICTED` 範圍（單一 `auditor` 或 `compliance_officer` 皆不足），正例改由步驟 8 產生的正式版本 3 決策經 `GeneralSiteScoreExportFactory` + `GeneralSiteScoreEvidencePreview.sources()` 讀回接續 `JourneyRunner.read_record()`
- 第六輪修正 PR #2192（退回 SHA `d8770ca84ea88a362066957e59e5d05ca1f5b719`，舊版宣告驗證收據 `cfcd415970936b2b` exit 0、360.203 秒僅適用 `d8770ca84e`，保留為歷史紀錄；併入最新 `origin/dev` `bf683659d7`）：(1) 完整模擬改用一致的 `observed_at = 2026-10-17T00:00:00Z` 與強制成熟度截止／半開 SQL 界線的 `_TemporalSiteScoreQueryClient`（200 筆成熟＋5 筆逾期未成熟排除；`2026-01-01` 舊收據保留為獨立反例）；(2) §4、§4.2 明確分開核准的半開查詢區間 `[bounds.start, bounds.end)` 與實際資料閉區間 `[temporal_min, temporal_max]`、補 `query_sha256` 僅綁參數無法證明可變 view 內容之反例與快照內容對照要求，明訂真實來源 `release_sha` 須取目標環境部署／安裝證據，並將真實資料訓練負責人與授權交回 Supervisor／專案負責人（`ODP-PRODUCTION-MODEL-REGISTRY-001` 僅獲准 `SIMULATED` Dev 候選）；(3) §4.4 步驟 8 交回兩租戶各自兩位合格人員與候選／listing 授權範圍（`dev-prerequisites.md:184–195` 僅列一位外租戶匯出身分〔歷史記載；第十三輪已校準為 `governance.foreign_exporter` §4.4 `:179`、`:208` 與 `operations.foreign_reader` §4.4 `:175`、`:209` 分列〕），並校準 `APPROVE`/`GO` 之 `economics_assessment`（`status == "available"`）條件與 Network UI 空白 Header 錯誤碼；(4) §4.4 步驟 9 釐清 `governance` 清單 `pending` 可能含他模組 canonical 投影（仍會被 `POST /api/v1/operator/governance/decisions` 以 `409` 拒絕）、交回確認 `primary` 具 `intervention:APPROVE`（單一 `executive` 無此權限），並校準 `sources` 最低分類為 `CONFIDENTIAL` 及 `create` 為 v1 稽核事件、`decision.history` 從 v2 `submit` 起算

- 第七輪修正：保留上述六輪紀錄。已確認 canonical 單一工作租約為 Pi、原樹乾淨；`git fetch origin dev` 後 `git merge --no-edit origin/dev` 為 Already up to date（`bf683659d769fc63d1bff33f550f8a67aa63e330`）。只修改本檔與指定測試；正式 SQL、時鐘、准入與保存流程不變。先重現執行時鐘／SQL 上界的盲點，再固定測試來源截止、核對真實 SELECT／參數與實際訓練快照，補首份報告流程及較新部署的分項證據；驗證與完整盤點見第 6 節。

**第九輪現行基準更動**：正常同步 `origin/dev` 時發現 #2204 已合併（`30cc6d96d8`，owner commit `0ac136ef51`）：`MODEL_SPECS["sitescore"].production_release_enabled=false`。現行 **`BoundedModelTrainingRelease.promote` 方法**會在核准解析／方法內副作用之前拒絕 **SHADOW、CANARY、FULL、ROLLBACK 全部類型**（拒絕碼 `SITESCORE_REAL_LABEL_EVIDENCE_AND_INDEPENDENT_APPROVAL_REQUIRED`；不是所有 release 入口，正式 CLI 前置初始化／啟動復原及獨立 LearningHub API 界線見步驟 5）。前八輪的 SHADOW／FULL 合成成功僅屬舊基準歷史，**不得沿用成目前可放行證據**。本候選未修改 spec、未繞過 gate；§3、步驟 5 與 §5 均已依現行流程調整。

## 1. 結論

**SiteScore 維持停用，governance 仍未完成。** 兩個啟用條件都沒有證據：

1. 沒有真實來源的合格標記數。Dev 在 2026-12-29 讀到 765 筆，全部不合格，合格且具標記的是 0 筆；不合格列原本有沒有標記無法判定（2.1）。Dev 也只有模擬資料；內附的正式收據仍是 2026-07-25 的 0 筆（schema v1，只作歷史證據），資料時點過舊，當時的判定規則也已改過。
2. 沒有獨立標記主管的核准，也沒有指名由誰核准。

目前也**沒有已授權的唯讀入口**能取得真實來源的標記數；Dev 的讀數來自未合併的 seed 分支工具，不能代替（4.1）。

另有一件事需要負責人決定：Dev 只有模擬資料，而啟用條件要求真實標記（第 5 節）。

## 2. 實證核對

### 2.1 已驗

| 項目 | 結果 | 依據 |
| --- | --- | --- |
| 歷史部署（非目前證據） | `available=false`、`governedDisabled=true`；兩租戶決策 0／0 | run `52002455963`、`d31407a43f`、產物 `17935023507`；計數時間 2026-12-26T20:48:58Z，SHA-256 `a850af2423e312cc162cd2e26c4ced8380a00b6c9d65588ad701c0a28703d6d4`（前輪下載重算） |
| 較新已驗部署 | 兩租戶決策 `d4fe5181` 0、`e34f2117` 0（`counted`）；smoke 仍停用 | run `52006027336`、`6141dc09a9b758f7840e0c635aa567a7a59ed7d6`；計數 2026-12-26T21:25:06Z，smoke 2026-12-26T21:30:54Z。已從 `origin/dev:docs/evidence/runtime/ODP-STAGING-ADMISSION-P10-20261226/hosted-artifacts/run-52006027336/runtime-release-dev-validation/deployment/` 讀取 `cloud-run-jobs/acceptance-prerequisite-counts.json` 與 `cloud-run-smoke.json` |
| 第七輪已核對部署（歷史分項） | 兩租戶決策仍各 0（`counted`）；`available=false`、`governedDisabled=true`、`DATA_CONTRACT_NOT_MATURE` | [run 52043670671](https://github.com/alfloop-dev/odayplus/actions/runs/52043670671)，`bf683659d769fc63d1bff33f550f8a67aa63e330`，attempt 1 success；已讀取產物 `17950902321` `runtime-release-dev-validation`。計數 2026-12-27T02:53:51Z（SHA-256 `73217cc2131a634a5aa2a43e295f316bd47db6064d8466e2b32be04e71d38a5c`），smoke 2026-12-27T02:59:48Z（SHA-256 `81d883ced0d6a3c2f448dfa903e78610e6c3ad81aa08592aa484eb286e133ad7`）。僅讀既有彙總產物，未登入或重跑部署 |
| 上述兩個歷史 smoke 的標記數來源 | `eligibleCount=0`、`observedCount=0`，`observedAt=2026-07-25T15:20:00Z`、`inventoryVersion=pg16-production-model-inventory-2026-07-25-v1` | 都是程式內附七月靜態收據，不是部署當時 PG16 合格標記讀數。`52043670671` 的計數檔也沒有 SiteScore 標記分項；**真實合格標記現值仍未知** |
| 本輪最新已存 Dev 部署分項 | 兩租戶正式決策仍各 0（`counted`）；smoke 仍 `available=false`、`governedDisabled=true`、`DATA_CONTRACT_NOT_MATURE` | run `52133940710`，`d00527660d7ad229597396ea8b34fb2b12fb578a`；只讀已合入 `origin/dev` 的 `ODP-STAGING-ADMISSION-P10-20261226/dev-rebuild/`：計數 `acceptance-prerequisite-counts.json` 2026-12-27T16:32:57Z（SHA-256 `ec2befaaf343a94cbb9235718ca1c0fc7feab0ba3a0bc66f88e03b82e0c3ca71`），smoke `cloud-run-smoke.json` 2026-12-27T16:39:04Z（SHA-256 `18a329de9eacd889e8e825241d1a3e485453d54ff3d1d682a2a25ce5d8d2468a`）。smoke 仍沿用七月 v1：`eligibleCount=0`、`observedCount=0`、`observedAt=2026-07-25T15:20:00Z`、`inventoryVersion=pg16-production-model-inventory-2026-07-25-v1`；計數沒有標記分項，**真實合格標記現值未知**。未重跑部署 |
| Dev 的 PG16 標記盤點（第二十二輪讀回原始 log） | `total_row_count=765`、`ineligible_row_count=765`、`eligible_row_count=0`、`labeled_row_count=0`、`unknown_eligibility_row_count=0`、`quality_measured_row_count=0`、`minimum_rows=200`、`trainable=false`、`blocked_reason=null`；`contract_version=candidate-site-view-v2`，`installer_sha256=aee60e2196ceb380b579ea429213ec87d0686555a337ca8e4f945d6f9b313c74`，與 `product_ops/modeling/sql/model_ready_views.sql` 在 `b1a6430c0ab1` 的 SHA-256 相同（#2277 之後的檔案摘要已不同，見 4.2） | [run 52638365320](https://github.com/alfloop-dev/odayplus/actions/runs/52638365320) attempt 1（`seed-dev-forecast-train`，`ACTION=inventory`、`MODEL=sitescore`；工具 `ebd44ba38225`，產品程式 `b1a6430c0ab1`）。輸出時間 2026-12-29T23:40:05Z；該行 JSON 的 SHA-256 為 `608844f355b8909cbb83db73e731ff76bf90a3774597f2e1af8af54a16c2202d`。沒有上傳產物，只有工作 log。**可證明與未知的部分見下表** |
| 門檻 | 200 | `production_contracts.py` 與 `MODEL_SPECS["sitescore"].minimum_rows` 一致 |

**run `52638365320` 能證明什麼**

| 項目 | 判讀 |
| --- | --- |
| 可證明 | 當時 Dev 資料庫（`oday-dev-sql`）的 `candidate_site_view` 有 765 筆，全部明確不合格；**合格且具標記的是 0 筆**。view 版本與安裝摘要如上。這是**實際查到的 0**，不是查詢失敗或未計算 |
| 不能推斷 | **不合格的 765 筆原本有沒有標記**。`labeled_row_count` 只計「合格且標記非空」的列（`models/model_ready/storage.py:414–440`），不是全部有標記的列。view 又把缺少的營收補成 0（`model_ready_views.sql:1356–1357`），所以連逐列看標記欄也分不出「真的是 0」與「沒有標記」 |
| 工作結論是 `failure` | 不代表查詢失敗。盤點結果為不可訓練時，指令固定回傳 2（log 為 `INVENTORY sitescore rc=2`），工作因此標為失敗 |
| 是不是真實標記 | **不是證據**。Dev 只有模擬資料，不能用來證明或否定真實來源的標記數 |
| 未知 | 連線有效 `TimeZone`、交易時間（只有輸出時間）、當時 Dev 已部署的 `release_sha`（log 中的 SHA 是工具取用的程式版本）、765 筆不合格的原因與原始標記狀態、來源快照身分與內容證明。它也不是 model-ready 收據（歷史 v1 或現行 v2 都不是），沒有 `integrity.content_sha256` |
| 用途 | 只能說明 Dev 當時不符合門檻。**不可**當成步驟 2 的證據、送標記核准，或沿用為之後的現值 |

### 2.2 缺件

| 需要的證據 | 現況 |
| --- | --- |
| 真實來源的 PG16 `model_ready.candidate_site_view` 現行合格標記數 ≥ 200 | **缺**，現值未知，不可填 0。Dev 模擬資料在 2026-12-29 為 765 筆不合格、合格且具標記 0 筆（2.1），不能代替 |
| 同一次讀數的 view 版本、安裝檔 SHA-256、資料時點、**連線有效 `TimeZone`** 及可驗來源快照身分／內容證明 | **缺**；真實來源與目標環境都沒有讀數。Dev 讀數有 view 版本與安裝檔 SHA-256，但沒有 `TimeZone`、交易時間或內容證明。現行 v2 收據在成功綁定資料庫觀測（`clock=DATABASE`，§3 R9）時，能在同一快照記下版本、安裝摘要、資料庫時鐘與 snapshot，但不記 `TimeZone`，也沒有內容證明（§3 R8–R10）；彙總收據雜湊與 `query_sha256` 都不能替代來源內容證明（4.2） |
| 可證明唯讀、已授權真實來源／目標環境且能一次讀出上述彙總的既有擷取入口 | **缺（待 Supervisor 與 `ODP-MODEL-READY-RECEIPT-ORIGIN-261227` 決定）**，見 4.1 |
| 標記是真實資料的證明 | **缺** |
| 具名的標記主管及其核准 | **缺**。既有交接包只寫 `Human/Ops`，`evidence_owner` 為 `UNVERIFIED` |
| 已登錄並通過驗證的 SiteScore 候選模型 | **沒有找到證據**；`ODP-PRODUCTION-MODEL-REGISTRY-001`（`todo`）僅獲准訓練與登錄 `SIMULATED` Dev 候選（原卡 `dev-prerequisites.md` §4.5 `:263`），真實資料訓練負責人與授權仍缺，交回 Supervisor／專案負責人確認 |
| Gate 2 要求的 M6／M12、預測來源、區間與誤差驗證 | **缺**，全部未驗，見 4.3 |
| 模型放行核准與首版可執行回退候選／機制 | **缺**。首版 `FULL` 前尚無先前已核准的 `PREVIOUS_PRODUCTION` 別名可執行實際 `ROLLBACK`（見第 3 節、步驟 5） |
| 兩租戶各一筆正式決策 | **缺**（0／0）；亦缺兩租戶各自合格送審、獨立決定及跨入口讀回人員；須逐項滿足 4.4 共用前置清單（含 `CONFIDENTIAL`、execution-context 的 `operator_console` 與 UUID 身分、原生讀回的 `sitescore` 模組、`sources` 讀回人的 `operator_console` 與 `sitescore` 雙模組，以及候選／listing 授權）（外租戶 `e34f2117` 在原卡所列皆為其他流程位置：`governance.foreign_exporter` 見 `dev-prerequisites.md` §4.4 `:179`、`:208`，`operations.foreign_reader` 見 §4.4 `:175`、`:209`；既有的 5 個 `platform_admin` 禁止擔任業務位置且該兩位置不可共用同一帳號，見 §4.4 `:186, :191–195`；皆不代表此流程已備妥步驟 8／8a 人員），見 4.4 |
| 兩租戶各一筆待核准的 `approval_id`、具名核准的 `approval_ref`、已核准的 governance scope | **缺**，沒有找到紀錄；主租戶 `records.approval_id` 須為可經 `POST /api/v1/operator/governance/decisions` 決定的 `pending` 項目（不得為他模組 canonical 投影），且 `primary` 須具 `intervention:APPROVE`（單一 `executive` 無此權限），見 4.4 |
| `full` release manifest、同版 `LIVE` 授權與 `LIVE` scope、兩租戶逐筆終態讀回 | **缺**；正式驗收（`full`／`LIVE`）須同版 `full` manifest、`evidence_class: "LIVE"` scope 與兩租戶各自授權終態讀回。Dev 專用的 `acceptance-prerequisite-counts.json` 僅在 `ODP_DEPLOY_ENV == "dev"` 產生（`cloud_run_job_entrypoint.py:352–360`），`SIMULATED` 收據亦僅限 `dev-admin` 診斷，**不可**用於或綁定 `full` 正式驗收，見 4.4 |

### 2.3 不可沿用

| 項目 | 原因 |
| --- | --- |
| 2026-07-25 的 0 筆 | 之後 `candidate_site_view` 的 SQL 改過日結來源與資料可用時間的判定，版本名稱卻仍是 `candidate-site-view-v2`。它不能代表現況，也不能證明現在仍是 0 |
| ForecastOps 的 1,303 筆、交易或訂單筆數 | 不是 SiteScore 標記 |
| 兩租戶決策數 0／0 | 計算的是業務決策，不是標記 |
| `sitescore_gate2_receipt.json` 的 0 筆 | 原因是 `NO_SOURCE_INVENTORY`，表示沒有讀到來源 |
| Dev 模擬資料、本卡的合成測試 | 負責人 2026-12-01 的決定只允許用於 DEV 候選 |
| run `52638365320` 的 765 筆不合格、合格且具標記 0 筆 | Dev 模擬資料的一次讀數，不能說明不合格列原本有沒有標記；缺時區、交易時間與內容證明（2.1） |

## 3. 判讀收據時要注意

以下是基準 `221e349431d9` 的現行程式行為。#2201 與 #2225（合併 `92a7e340f3d9`）都已合併：**writer 只產生 schema v2；loader 接受 v2，也依原契約載入歷史 v1**。內附 2026-07-25 收據仍是 v1（blob `e97b9bbe86cd02054ed597ad1aab5ad0cf756205`，未改），所以 ForecastOps 照舊、其他三項照舊停用；唯一差別是沒有對應名稱的服務現在直接拒絕，不再拿服務名稱去查 registry（`test_runtime_rejects_unmapped_service_without_fallback_under_v1`）。本卡以測試或程式核對確認，沒有修改產品程式；這三個收據程式檔、`production_contracts.py` 與兩個收據測試檔在 `221e349431d9` 之後至 `100ee4c24352` 都沒有變更，行號沿用。§9 至 §19 中「writer／loader 仍是 v1」「#2225 未合併」「合併後須重寫」的敘述屬歷史，保留原文並加註，已由本節取代。

**收據規則（R1–R14）**：本表是本檔唯一寫出收據規則的地方；其他各處（§2–§5、§27）的收據敘述都引用規則編號，摘述與規則有出入時以本表及驗證器為準。每條只寫交接時要做的判斷。標明「摘要」的列舉並不完整，**完整條件以該列所列的驗證器或函式為準**，未列出的條件不代表不檢查。行號以 `221e349431d9` 為準，至 `100ee4c24352` 未變。測試欄的 `origin` 指 `tests/models/test_model_ready_receipt_origin.py`，`receipt` 指 `tests/models/test_model_ready_receipt.py`，`gate` 指 `tests/e2e/test_live_e2e_gate_dev_admin.py`。

| 規則 | 結論（交接時的判斷） | 程式（函式與行號） | 測試 |
| --- | --- | --- | --- |
| **R1 計數與筆數門檻** | `observed_count` 是合格且有標記的列數，`eligible_count` 只看合格旗標，兩者不可互換。四項能力各依自己的 `ModelSpec.minimum_rows`（`forecastops` 90、`avm` 120、`sitescore` 200、`heatzone` 200）判斷；本檔說的 200 是 SiteScore 的值，不可套用到其他能力。可訓練時 `quality_measured_row_count` 也要達到該值。收據本身不判斷門檻 | `_capability_evidence`（`product_ops/modeling/model_ready_receipt.py:53–54`）；inventory 統計 SQL（`models/model_ready/storage.py:411–440`）；`BoundedModelTrainingRelease.inventory`（`product_ops/modeling/release.py:277–295`）；`MODEL_SPECS`（`models/model_ready/contracts.py:191, 231, 329, 377`） | `test_receipt_keeps_eligible_and_labeled_sitescore_counts_apart`（receipt `:300`）；`test_sitescore_inventory_boundary`（receipt `:293`） |
| **R2 查詢前被拒（`NOT_QUERIED`）** | 統計查詢前被拒的項目是 `NOT_QUERIED`：收據保留 `blocked_reason`，計數、來源摘要與期間都是 `null`，不是 0。registry 不存在、該 relation 沒有登記或登記版本為空時，不產生收據。原因摘要：`MODEL_READY_CONTRACT_REGISTRY_MISSING`、`MODEL_READY_CONTRACT_NOT_REGISTERED`、`MODEL_READY_CONTRACT_VERSION_MISMATCH`、`MODEL_READY_CONTRACT_INSTALLER_SHA_MISSING`、registry 的 `blocked_reason`（沒有時為 `MODEL_READY_CONTRACT_BLOCKED`）、`MODEL_READY_RELATION_MISSING`、`MODEL_READY_COLUMNS_MISSING`；完整條件以 `PostgresModelReadySource.inventory` 為準。inventory `to_dict()` 此時的計數 `0` 是佔位，要看同一輸出的 `measurement_status` | `PostgresModelReadySource.inventory`（`storage.py:291–395`）；`_blocked_inventory`（`:1132–1155`）；`ModelReadyInventory.measurement_status`（`:91–116`）；`to_dict`（`:134–163`）；`build_receipt`（`model_ready_receipt.py:96–101`） | `test_postgresql_unread_capability_is_recorded_and_the_others_are_measured`（origin `:715`）；`test_receipt_generation_refuses_unidentified_sitescore_source`（receipt `:1823`）；`test_other_view_version_is_not_queried_which_differs_from_a_measured_zero`（receipt `:1828`） |
| **R3 統計沒有主要計數** | 統計查詢沒有回傳 `eligible_count` 或 `labeled_count` 時拋出 `MODEL_READY_INVENTORY_COUNTS_UNREADABLE`，不產生收據，也不記成 0 | `PostgresModelReadySource.inventory`（`storage.py:446–450`） | `test_statistics_without_counts_are_not_a_count_of_zero`（origin `:429`） |
| **R4 `PARTIAL` 與 `COMPLETE`** | 兩個主要計數已取得後，6 項附加計量或安裝摘要有任一未知為 `PARTIAL`，全部已知才是 `COMPLETE`。`PostgresModelReadySource` 已在查詢前拒絕缺摘要（R2），所以它的 `PARTIAL` 只來自附加計量未知。`COMPLETE` 可以是實測 0，先看 `measurement_status`，不可單看 `null` 或 `0` | `ModelReadyInventory.measurement_status`（`storage.py:106–116`）；`_capability_evidence`（`model_ready_receipt.py:41–64`） | `test_a_missing_measurement_is_partial_and_cannot_release`（origin `:197`）；`test_partial_preserves_each_available_source_fact`（`:1462`）；`test_storage_unknown_statistics_never_become_measured_zero`（`:1484`）；`test_partial_capability_accepts_unknown_nulls_when_known_facts_agree`（`:1266`）；`test_partial_capability_rejects_invalid_or_contradictory_known_facts`（`:1446`） |
| **R5 載入（loader）** | 驗證器不通過的收據不能載入；來源與播種只是其中兩項。以下是摘要，**完整條件以 `validate_model_ready_receipt`、`_validate_v2`、`_validate_v2_capability` 為準**：共同檢查 `schema_version`、`kind`、`inventory_version`、`observed_at` 格式、`auto_seeded` 須為 `false`、兩個計數與 `relation`／`view_version`、`integrity.content_sha256` 重算值，v1 不可帶 v2 專有欄位；v2 另查欄位集合、`source_origin`、`row_scope`、`observation`、四項服務齊全、非空 `expected_view_version`、安裝摘要與來源摘要格式、合法 `measurement_status` 及各狀態應有的欄位、已知的附加計數須為非負整數（未知以 `null` 表示；各量測狀態可否為 `null` 依 R2／R4：`NOT_QUERIED` 的計數為 `null`，`PARTIAL` 可有未知的附加計數，`COMPLETE` 須全數有值）、計數彼此一致、`blocked_reason` 與計數相符。資料期間：零觀測列卻有期間、有觀測列的 `COMPLETE` 缺任一端、端點無法解析、晚於 `observed_at` 或起訖顛倒，都會被拒。loader 不檢查收據年齡（R9） | `validate_model_ready_receipt`（`models/shared_ml/model_ready_receipt.py:262–341`）；`_validate_v2`（`:196–223`）；`_validate_v2_capability`（`:96–193`，各狀態的計數與 `null` `:112–137`，期間 `:178–193`）；`_instant`（`:69–80`） | `test_tampered_or_auto_seeded_receipt_fails_closed`（receipt `:165`）；`test_partial_capability_accepts_unknown_nulls_when_known_facts_agree`（origin `:1266`，`all-optional-counts-unknown` `:1263`）；`test_resigned_but_contradictory_evidence_is_refused`（origin `:401`，期間反例 `:394–397`）；`test_partial_capability_rejects_invalid_or_contradictory_known_facts`（`:1446`，零觀測列填任一端點 `:1318–1345`）；`test_unread_capability_cannot_state_a_measurement`（`:409`）；`test_every_capability_must_be_accounted_for`（`:422`）；`test_version_1_cannot_be_completed_afterwards`（`:312`） |
| **R6 放行拒絕與下游** | v1 回 `None`，沿用原契約，不代表核准；v2 的每一項都有拒絕原因，ForecastOps 也不例外。拒絕原因依序為能力不存在、量測不是 `COMPLETE`、`observation.clock` 不是 `DATABASE`、有 `blocked_reason`，都不成立時為 `MODEL_READY_SOURCE_UNKNOWN`／`MODEL_READY_SOURCE_SIMULATED`。換成 v2 後 `production_model_names` 不回傳任何名稱，runtime、admission、API 與 worker 在讀 registry、產物或 MLflow 前拒絕。停用服務的 governed-disabled 證據在 v2 下多一份 `receiptEvidence`，`NOT_QUERIED` 時兩個計數為 `null`。live gate 以三個停用項目整組判斷版本：三項都沒有 `receiptEvidence`（整組都是 v1 投影）才照 v1 要求整數計數；混用版本或共同證據不同會被拒絕（`runtime:model_receipt_projection`） | `receipt_release_refusal`（`models/shared_ml/model_ready_receipt.py:226–244`）；`production_model_names`（`models/shared_ml/production_contracts.py:302–325`）；`receiptEvidence` 投影（`:122, 160–182`）；`check_live_e2e_gate.py` 的 `_disablement_counts_valid`（`:1459–1462`）與 `_check_model_capabilities`（`:1632–1659`） | `test_no_version_2_receipt_releases_a_model`（origin `:209`）；`test_unread_capability_stays_disabled_with_unknown_counts`（`:243`）；`test_runtime_refuses_v2_receipt_before_registry_or_artifact_access`（`:929`）；`test_admission_port_refuses_v2_receipt_before_guard_or_registry`（`:1011`）；`test_api_composition_refuses_v2_receipt_without_touching_mlflow`（`:1054`）；`test_worker_entrypoints_refuse_v2_receipt_without_touching_mlflow`（`:1105`）；`test_historical_measured_counts_keep_passing_a_bound_release`（gate `:1989`）；`test_one_receipt_cannot_drift_or_downgrade_one_service`（gate `:3921`） |
| **R7 來源類別** | writer 對非模擬收據固定寫 `source_origin="UNKNOWN"`，加 `--simulated` 才寫 `SIMULATED`；`auto_seeded` 固定 `false`；v2 沒有表示「已驗證真實來源」的值。資料庫存的是模擬資料但沒加 `--simulated` 時也記 `UNKNOWN`。**判斷**：`UNKNOWN` 本身不算不符，但也不是來源證據。§4.2 標為「步驟 2 採集」的項目都相符時，同批附有可驗證的獨立來源證據才進入步驟 3（訓練前的具名核准），沒有就停止；實際訓練快照在放行核准前另行核對（§4.2「核對時點」欄）。`SIMULATED` 不能當真實證據。兩者的 v2 收據都依 R6 拒絕放行 | `build_receipt`（`product_ops/modeling/model_ready_receipt.py:115–118`）；`main` 的 `--simulated`（`:169–173`）；`SOURCE_ORIGINS`（`models/shared_ml/model_ready_receipt.py:34`）；`_validate_v2`（`:199–203`） | `test_no_version_2_receipt_releases_a_model`（origin `:209`）；`test_postgresql_cli_writes_one_snapshot_that_the_loader_accepts`（origin `:494`，`UNKNOWN` 在 `:532`） |
| **R8 安裝摘要與完整性摘要** | `installer_sha256` 是 registry 記錄的安裝檔身分，不是由現行 view 重算，須對照目標環境的部署或安裝證據。`integrity.content_sha256` 是收據其餘欄位的重算摘要，不是簽名；相符只表示內容與所載摘要一致，改寫後重算即可再次相符，不能證明誰產生、來源真實或列內容。同版本、不同安裝摘要得到不同收據 | `_installer_digest`（`storage.py:312, 1270–1272`）；`compute_receipt_sha256`（`model_ready_receipt.py:64–66`）；`validate_model_ready_receipt`（`:325–334`） | `test_installations_and_unread_states_never_share_a_receipt`（origin `:170`）；`test_postgresql_receipts_tell_installations_apart`（`:556`）；`test_inventory_and_receipt_distinguish_installations`（receipt `:1911`）；`test_every_fact_is_covered_by_the_integrity_hash`（origin `:352`） |
| **R9 觀測時點（`DATABASE`／`CALLER`）與年齡** | 以 writer 是否成功取得並通過檢查的資料庫觀測區分，結果只有三種。**`DATABASE`**：來源本身是 `PostgresModelReadySource`，`receipt_snapshot` 成功執行 `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY`，且讀回 `repeatable read`、`transaction_read_only=on` 與 PostgreSQL 16；此時四項在同一交易讀取，記 `clock=DATABASE`、`isolation`、`snapshot`，`observed_at` 取資料庫時鐘。**`CALLER`**：writer 未嘗試綁定（來源不是 `PostgresModelReadySource` 本身，例如包裝它的來源，即使在外層 PG 交易內），或觀測 context 合法回傳 `None`（客戶端不是可持有交易的 `TransactionalQueryClient`）；此時記 `clock=CALLER`、`isolation`／`snapshot` 為 `null`，`observed_at` 取呼叫端給的值或現在時間。**拒絕產生收據**：已嘗試綁定，但客戶端無法執行 SET、SET 失敗，或唯讀、`REPEATABLE READ`、PostgreSQL 16 檢查未通過；以及已綁定時呼叫端指定的 `observed_at` 與資料庫時鐘不同（`ValueError`）。這些情形拋錯、不發布收據，不會改標 `CALLER`。資料與安裝都沒變時重讀仍可能得到不同收據；本檔所引測試中兩份收據相同的情形，都是固定 `observed_at` 的 `CALLER` 合成對照。收據不記連線 `TimeZone`；loader 不檢查收據年齡，是否過期由審查者看 `observed_at` 判斷 | `build_receipt`（`product_ops/modeling/model_ready_receipt.py:84–92, 104–114`；只對 `PostgresModelReadySource` 本身嘗試綁定 `:85–89`，指定時點不同 `:91–92`）；`PostgresModelReadySource.receipt_snapshot`（`storage.py:245–289`；回傳 `None` `:254–256`，無法 SET `:257–259`，SET `:262`，檢查未通過 `:273–281`） | `test_postgresql_cli_writes_one_snapshot_that_the_loader_accepts`（origin `:494`，`DATABASE` `:531`，指定時點不同被拒 `:551`）；`test_runtime_refuses_v2_receipt_before_registry_or_artifact_access[OBSERVATION_UNBOUND]`（origin `:929`）；`test_resigned_but_contradictory_evidence_is_refused`（origin `:401`，`DATABASE` 配 `read committed` 由 loader 拒絕 `:373–376`）；writer 端 SET 或隔離檢查未通過的拒絕只有程式依據，宣告選取內沒有直接測試；`test_postgresql_all_capabilities_share_the_first_snapshot`（`:592`）；`test_postgresql_observation_time_covers_every_row_its_snapshot_shows`（`:639`）；`test_pg16_session_time_zone_changes_the_selected_first_and_last_day`（receipt `:623`，包裝來源在外層交易內 `:658–664`；未直接斷言 `clock`，兩時區收據相等 `:707` 只在 `CALLER` 下成立） |
| **R10 來源摘要與 `row_scope`** | `source_snapshot_sha256` 是合格且有標記列所引用來源快照 ID 集合的摘要；`row_scope` 固定 `ENTIRE_VIEW_VERSION`。摘要相同只表示 ID 集合相同，不描述逐列內容或訓練實際選取的範圍 | inventory 統計 SQL（`storage.py:87–89, 423–437`）；`ROW_SCOPE`（`models/shared_ml/model_ready_receipt.py:37`） | `test_postgresql_source_digest_names_the_set_of_cited_snapshots`（origin `:771`）；`test_postgresql_receipt_does_not_describe_a_training_selection`（`:794`） |
| **R11 契約重驗（`MODEL_READY_CONTRACT_CHANGED`）** | 通過 registry、版本、摘要與契約狀態檢查的項目，會在統計查詢後（relation 不存在或缺欄位時在返回前）以同來源重讀自己的契約；不同即 `MODEL_READY_CONTRACT_CHANGED`，不產生收據。`CONTRACT_CHANGED` 只指這次重驗偵測到的變更；第一次讀就讀到版本不符、摘要缺失或停用屬 R2。每項只重驗自己的契約，不代表重新核對全部四項。重驗本身另有拒絕（摘要：無法進行、來源不符、失敗、逾時；完整條件以 `_verify_contract_in_fresh_snapshot`、`_require_same_contract` 為準）。重驗不比對 `TimeZone` | `PostgresModelReadySource.inventory`（`storage.py:349, 374–376`）；`_query_inventory_stats`（`:787–833`）；同連線重讀（`:585–591`）；`_verify_contract_in_fresh_snapshot`（`:659–785`）；`_require_same_contract`（`:1221–1251`） | `test_postgresql_reinstallation_while_reading_leaves_no_receipt`（origin `:571`） |
| **R12 顯式時限的範圍** | 時限只涵蓋契約列讀取、統計查詢與適用的契約重驗，逾時為 `MODEL_READY_INVENTORY_TIMEOUT`；第一次 `to_regclass`、relation 與欄位探查、開快照交易時的查詢不在其內 | `_run_bounded`／`_run_bounded_with_deadline`（`storage.py:593–638`）；契約列讀取（`:304`）；未設時限的查詢（`:266–272, 293–297, 340–370`） | `test_postgresql_every_capability_of_a_receipt_is_bounded`（origin `:701`）；`test_postgresql_first_registry_read_is_bounded`（`:757`） |
| **R13 寫檔與 migration** | 目標路徑不存在時發布新收據；已存在且內容相同時成功返回，不替換檔案；已存在但內容不同時報 `FileExistsError`。所以內附 v1 不會被改寫，重新盤點要寫到新路徑。R3、R11、R12 的失敗發生在寫檔之前；寫檔中途失敗也不會發布半份收據，讀者只會看到沒有收據或完整收據。正常失敗會刪除自己的私有暫存檔，但程序被強制終止時可能留下 `.receipt-*.tmp` 私有暫存檔，不影響重試。`generate` 以 `bootstrap=False, validate_schema=False` 連線，不套用 migration | `write_receipt`（`product_ops/modeling/model_ready_receipt.py:125–154`）；`_require_same_receipt`（`:157–161`）；`main`（`:164–184`）；`from_database_url`（`storage.py:239–243`） | `test_historical_receipt_is_never_overwritten`（origin `:276`）；`test_published_receipt_has_the_permissions_the_umask_allows`（`:1548`，相同內容不替換 `:1557–1563`）；`test_killed_writer_publishes_nothing_and_does_not_block_a_retry`（`:1566`）；`test_receipt_publication_failure_is_clean_and_retryable`（`:1586`）；`test_concurrent_receipt_publishers_are_idempotent_or_refused`（`:1689`）；`test_postgresql_cli_writes_one_snapshot_that_the_loader_accepts`（`:494`，CLI 同路徑內容不同 `:546–550`） |
| **R14 缺欄位由哪一層拒絕；v1 原件** | v2 缺或多欄位、缺服務項目，由 loader 拒絕（R5）。歷史 v1 只檢查原有欄位：缺 SiteScore 項時 loader 接受，再由 `_governed_disabled_binding` 拒絕。v1 依原契約載入，放行拒絕為 `None`，governed-disabled 證據沒有 `receiptEvidence`；v1 不能補 v2 專有欄位，v2 也不能改標成 v1 | `validate_model_ready_receipt`（`models/shared_ml/model_ready_receipt.py:335–340`）；`_governed_disabled_binding`（`models/shared_ml/production_contracts.py:185–199`） | `test_historical_receipt_keeps_its_contract`（origin `:261`）；`test_version_1_cannot_be_completed_afterwards`（`:312`）；`test_version_2_cannot_be_relabelled_as_version_1`（`:320`）；`test_missing_receipt_or_sitescore_evidence_fails_closed`（receipt `:1785`） |

其他放行限制（不是收據規則）：

| 行為 | 影響 |
| --- | --- |
| 收據達到 200 甚至 10,000 筆，SiteScore 仍停用 | v1 由 governed-disabled 契約停用，v2 另由 R6 拒絕。解除停用一定要另做經審查的程式變更 |
| #2204 只沿既有 `ModelSpec`／`BoundedModelTrainingRelease.promote` 方法拒絕 SiteScore 四類 release，先於方法內核准解析及副作用；真實來源／獨立標記核准與快照綁定仍未實作 | **方法級拒絕不是全入口封閉證明**。正式 CLI 先初始化資源（含可能的跨模型 release saga 復原）／讀核准檔；正式 LearningHub API 另走 `LearningHubService.request_release`，未接 #2204 專屬 gate（步驟 5）。維持停用、禁止試放行，交既有 release／標記 owner 核證，不啟用 spec 或改呼叫其他入口繞過 |
| 共用 release 流程的回退限制仍存在：FULL／CANARY 要回退字串，實際 ROLLBACK 另要不同、未封鎖且已核准的 PREVIOUS_PRODUCTION，而第一版 FULL 不會設定該別名（`modules/learninghub/application/release.py:975–1009, 1026–1034`） | **首版可執行回退仍缺**。前輪自指 `sim-1` 的成功僅是舊 fixture 限制，不是有效回退；本測試的 SiteScore `promote` 方法已更早被 #2204 拒絕，不繞過它重造舊正例 |
| 模型放行核准沒有到期欄位或時效檢查 | 審查者須核對 `approved_at` 與模型版本 |

測試在 `tests/models/test_model_ready_receipt.py`：

| 情境 | 結果 |
| --- | --- |
| 199 筆 | 未達門檻，不可訓練 |
| 200 筆 | 達到筆數門檻；收據仍不會啟用 SiteScore |
| 旗標合格 200、實際有標記 199 | 未達門檻 |
| 200 筆，但品質只量到 199 筆或完全未量 | 不可訓練 |
| 200 筆，但沒有核准、未決、自己核准、版本不符、角色不符或完整模型核准 | 現行 `BoundedModelTrainingRelease.promote` 方法全由 SiteScore gate 拒絕且方法內無副作用；無效核准另沿既有 `require_approval_document` 驗證原拒絕原因。完整模型核准不等於真實標記核准 |
| **完整模擬（單一 SiteScore 合成訓練證據）**：同一份 205 筆合成 `model_ready.candidate_site_view`（`candidate-site-view-v2`、`realized_90d_net_revenue`）配合 `observed_at = 2026-10-17T00:00:00Z` 與強制成熟度截止（`label_maturity_time <= observed_at`）及半開 SQL 區間（`bounds.start <= opened_on < bounds.end`）的 `_TemporalSiteScoreQueryClient`，流經 `PostgresModelReadySource` → `build_receipt` → `inventory` → `train(spec=SITESCORE, data_origin="simulated")` → `promote`（核准時間亦對齊 `2026-10-17T00:00:00Z`） | 驗證時點一致性與截止排除：提前一日（`2026-10-16`）僅 199 筆成熟不可訓練；於 `2026-10-17` 恰計入 200 筆成熟列（`2026-01-01..2026-07-19`）並排除 5 筆逾期未成熟列（`2026-07-20..2026-07-24`）。實證半開查詢 `[temporal_min, temporal_max)`（`[2026-01-01, 2026-07-19)`）會漏掉最後一天跌至 199 筆並遭 `train` 拒絕，較寬上界仍只載入 200 筆成熟列；改以 `[2026-01-01, 2026-07-20)`（`temporal_max + 1 day`）完成訓練與快照對齊。舊 `2026-01-01` 收據案例保留為獨立反例。另驗證 SiteScore 候選快照與來源／版本對齊（`candidate-site-view-v2`、`sitescore-realized-90d-net-revenue-v1`、`SIMULATED`，未使用 ForecastOps `prepare_candidate`／`w4_revenue`）。兩次訓練快照一致，普通模型放行核准沿既有 `require_approval_document` 通過版本／角色／獨立性解析；但兩候選各經 `promote` 的 SHADOW／CANARY／FULL／ROLLBACK **全被現行 SiteScore gate 拒絕**，8 次拒絕前後，**兩個各自獨立的儲存**均維持不變：其一是 `LearningHubService` 未注入 repository 時使用的 `InMemoryLearningHubRepository`（隨程序消失，**不是持久儲存**），核對全部 7 個 `ModelAlias`（`CHAMPION`、`CHALLENGER`、`SHADOW`、`CANARY`、`PRODUCTION`、`PREVIOUS_PRODUCTION`、`ARCHIVED`）；其二是本機 SQLite MLflow registry，讀回 `get_registered_model(name).aliases == {}` 且逐一 `_get_remote_alias` 皆為 `None`。正式 PostgreSQL 的 `DurableLearningHubRepository` **未驗**。模型卡與記憶體 GCS 物件亦不變（僅限 `BoundedModelTrainingRelease.promote` 方法層，不外推為正式 CLI 初始化／saga 復原或 `LearningHubService.request_release` API）。不把完整合成證據當已放行，也不啟用 spec 重造舊正例 |
| 第七輪補驗實際查詢／快照（替身把 `opened_on` 固定當成 UTC 午夜，只證明 UTC 連線；其他時區見下方 PG16 列） | `_TemporalSiteScoreQueryClient` 在過濾前核對收到的完整 SELECT（正式欄位、relation、資格與非空標記、`opened_on >= ? AND opened_on < ?`、排序、LIMIT）；獨立四組案例核對真正 start/end/max_rows 傳參、反序輸入排序、下界包含、上界排除、199／200 及限 7 列，保留未成熟／不合格／缺標記負例。完整 train 經測試來源固定 `as_of_time=observed_at`，核對實際快照每列截止、成熟度、features、labels、lineage，兩次訓練（`sim-1`／`sim-2`）內容及 snapshot ID 相同 |
| 相同來源版本、相同半開查詢區間但內容遭變動 | `PostgresModelReadySource.load` 回傳完全相同的 `query_sha256` 而 `rows` 不同：`query_sha256` 只綁查詢參數，不能說明可變 view 的同一批資料內容（`test_query_sha256_binds_query_bounds_only_not_mutable_view_content`，`tests/models/test_model_ready_receipt.py:1952–2000`）。兩份 v2 收據（`COMPLETE`）相同屬 R9 的固定欄位合成對照；`source_snapshot_sha256` 的範圍見 R10。收據 `row_scope` 為 `ENTIRE_VIEW_VERSION`，改用 `max_rows=199` 會得到不同的 `query_sha256`，收據則不變 |
| **PG16 連線時區與裸命令隔離**（`isolated_intake_blank_db` → `isolated_intake_pg_server`、正式 `PostgresEngine`、同一 `REPEATABLE READ READ ONLY` 交易；`[2026-01-01T00:00Z, 2026-07-20T00:00Z)`、同一批 205 列） | 資料庫預設 `UTC`：選到 `2026-01-01..2026-07-19` 共 200 筆。預設 `Asia/Taipei`：漏掉 `2026-01-01`；截止為 `2026-10-17` 時剩 199 筆，截止為 `2026-10-18` 時多收 `2026-07-20`，**仍是 200 筆但不是同一批店**。本測試以 `_SharedSiteScoreSource` 包裝 `PostgresModelReadySource`（`test_model_ready_receipt.py:623–730`），兩時區的 v2 收據（`COMPLETE`、安裝摘要 `b…b`、`source_snapshot_sha256` 有值）相同，屬 R9 的固定欄位合成對照（包裝來源，`clock=CALLER`）。跨時區看不出差異的是彙總計數／日期、`source_snapshot_sha256`（R10）與 `query_sha256`；收據不記 `TimeZone`。第二十輪改綁 `isolated_intake_blank_db`（與 `intake_pg_server` 共用 `_ephemeral_intake_pg_server` 生命週期），在子程序注入合成 `INTAKE_TEST_DATABASE_URL`、`PGHOSTADDR`、`PGSERVICE` 並攔截非 `AF_UNIX` 連線重跑裸宣告選取，證明外部端點 0 次連線、DDL 僅落暫存叢集，正常與異常退出（含啟動失敗）均還原環境並刪除暫存目錄。其他使用 `intake_pg_server` 的測試仍保留明確 DSN 能力（見 §8）。見 4.2 |
| **Gate 2 反例與正式報表裁決**（`prediction_source`、`opening_outcome`、`sitescore_outcome_benchmark.write_evidence_markdown` → `evaluate_sitescore_gate2_receipt_for_report`） | 涵蓋：(1) 來源自身一致的 `candidate-site-view-v1` 仍因版本不符被 verifier 與正式報表拒絕（`UNTRUSTED_EVIDENCE`／`UNVERIFIED (UNTRUSTED_EVIDENCE)`）；(2) 三期各自零營收配對得 `0.000` 或 `999.000`（90 日全 0 另因 `y_pred=y_true substitution` 轉 `UNTRUSTED_EVIDENCE`）；(3) M6／M12 配對與誤差 vs 嚴格 90 日實際結果覆蓋率使用不同母體；(4) 權威收據／registry、attestation／provider、雜湊、筆數與逐列 `(entity_id, prediction_as_of, model_version, horizon_code)` 綁定（含重複、缺配與 `store_id` 配對），收據與 registry 的要求分開核對；registry 單獨足以通過來源驗證，但**附 manifest 的正式報表不讀 registry**，沒有收據即拒絕；(5) 五種單筆畸形區間都使整體失去 lineage（`MALFORMED_INTERVAL_BOUNDS` → 報表 `REJECTED_GOVERNED_DISABLED`／`MISSING_GOVERNED_LINEAGE`）；區間覆蓋率在缺界、倒置時為 199／200，在負 P10、`p50` 低於或高於界線時仍為 200／200；(6) 零成熟與零配對在正式報表顯示 `UNVERIFIED (NO_MATURE_LABELS)`／`UNVERIFIED (NO_MATCHED_PREDICTIONS)`（非 `PASS`）；(7) Gate 2 時效邊界（30 日／未來 300 秒）vs model-ready 收據（v1、v2）都不檢查時效。見 4.3 |
| **full／LIVE 與 Dev SIMULATED 治理分流**（`ReleaseBinding`、`parse_scope`、`run_journeys`、`verify_receipt`） | `full` manifest 配 `--evidence-class SIMULATED` 於寫入前被 `preflight:simulated_isolation` 阻斷（共同檢查，該次所選流程都是 0 筆寫入）；`full` 下 `parse_scope(..., evidence_class="LIVE")` 接受 `LIVE` scope 並拒絕 `SIMULATED` scope；`verify_receipt(..., release_profile="full")` 以 `business_journeys:evidence_class` 拒絕 `SIMULATED` 收據；`sitescore` 仍停用。見 4.4 |
| **`full`／`LIVE` 單組拒絕不會擋下其他組**（既有離線替身，六組全選，只移除 governance 的 `approval_ref`） | governance 為 `BLOCKED`、0 筆寫入；其他五組照常執行、各自送出寫入並為 `PASSED`。runner 結束碼 1；gate 的執行環境結果仍為通過、**預設結束碼 0**，但 `full_acceptance.status` 為 `BLOCKED`，加上 `--require-full-acceptance` 才回 1。見 4.4 |
| 拿前一版的核准放行新版，或沒有回退版本 | 現行 SiteScore gate 在普通核准／回退檢查前拒絕；新版版本綁定由原核准解析反例保留，記憶體 `InMemoryLearningHubRepository` 與本機 SQLite MLflow registry 的 `production` 別名皆不存在；正式持久 repository 未驗（僅限 `promote` 方法層，見上列與 §14） |
| `auto_seeded` 不是 `false` 的 200 筆收據 | v1、v2 都拒絕載入 |
| 收據檔或必要欄位缺失 | 檔案不存在、缺 `eligible_count` 或 `view_version`：v1、v2 都由 loader 拒絕。**整個 SiteScore 項目缺失**：v2 由 loader 拒絕；歷史 v1 先由 loader 接受，再由 production registry 拒絕。測試分開核對兩層，不以包含 load＋compose 的 RuntimeError 斷言混淆 |
| 舊時點、版本名稱含 `SIMULATED` 的收據 | 其他載入條件都符合時（§3 R5）可以載入，但仍停用，且時點與名稱保留在證據中 |
| 不同 view 版本 | 不查資料列，照實記下實際版本與預期版本；v2 為 `NOT_QUERIED`、`MODEL_READY_CONTRACT_VERSION_MISMATCH`，計數、來源摘要與期間為 `null`（R2），放行拒絕為 `MODEL_READY_MEASUREMENT_NOT_QUERIED`（R6），governed-disabled 證據的兩個計數為 `None`。同一測試以空 view 作為實測 `COMPLETE`、計數 `0` 的對照（R4）；把 `null` 改成 `0` 或反過來，loader 都拒絕（`test_other_view_version_is_not_queried_which_differs_from_a_measured_zero`） |
| 相同 view 版本、不同安裝檔 SHA-256 | 兩個 inventory 與兩份 v2 收據的實際摘要（`a…a`、`c…c`）彼此不同，其他欄位相同，`integrity` 不同（R8）。同一摘要再產生一次得到相同收據，屬 R9 的固定欄位合成對照（`test_model_ready_receipt.py:1911–1949`）。歷史 v1 沒有摘要。fixture 為同一固定截止前成熟的 200 筆 SIMULATED SiteScore 列，不是真實來源內容的證據（`test_inventory_and_receipt_distinguish_installations`） |
| 合成 `governance` 交接 scope（經既有 `parse_scope`、`journey_scope`） | 欄位齊備時離線接受且 SiteScore 仍停用；缺 `contents`／`reason`／`dateFrom`／`dateTo`／`format`、非 `json` 格式、時窗倒置、`writes.decision.action` 與 `body.action` 不相等，或誤用 `foreign` 取代 `foreign_records` 時，均於寫入前拒絕 |
| 步驟 8 正式原生 API（`apps/api/app/routes/sitescore.py` + `NetworkReviewService`，隔離 SQLite、兩合成租戶） | 正例：兩租戶依序送審（`201`、冪等重播 `idempotentReplay=true`）→ 不同決策者決定（主租戶 `APPROVED`、另一租戶 `REJECTED`，`version=3`；故意傳入偽造 `body.actor` 時，實際寫入 `history[-1].actor` 仍為已驗證 `principal.subject_id`）→ 各租戶 `GET /api/v1/sitescore/decisions/{id}` 讀回終態（跨租戶 `404`），SiteScore 仍停用；另驗僅具 `economics_assessment={"status": "available"}`（無舊版財務欄位）之保留報告可通過 `APPROVE`/`GO`。反例：缺或空 `body.actor`（`422`）、`APPROVE`／`REJECT` 空白 `reason`（`409`）、缺 `available` `economics_assessment` 與完整財務輸入／回收期卻送 `APPROVE`/`GO`（`409`）、缺或不符 `If-Actor-Match`／`expected_actor_subject_id`／`expected_tenant_id`（`409 ACTOR_CONTEXT_CONFLICT`）、缺或衝突 `Idempotency-Key`、空白 `submission_summary`、無效 `reviewer_group_id`、缺或錯 `expected_version`、同人自決 SoD（`403`）、缺保留報告（`409 IMMUTABLE_RETAINED_REPORT_REQUIRED`）及跨租戶報告／決策操作（`404`）均於寫入前拒絕；owner 層級另驗 `INTERNAL` 分類（含 HTTP `x-clearance: INTERNAL` → `403`）、模組範圍不符（`operator_console` vs `sitescore`）及候選／listing 超出 `region_ids` 範圍皆被拒 |
| 步驟 8 正式 Network UI 綁定入口（`apps/api/app/routes/operator_modules/network_reviews.py`，同一 `NetworkReviewService`） | 正例：`submission-context` → `submit` → 獨立決策者 `decision-context`（確認 `canDecide=true` 與 6 個 `target` 綁定欄位）→ `POST .../decision`（帶齊 `If-Match: W/"2"`、`If-Actor-Match`、`Idempotency-Key`、6 個 `target` 欄位、`reason` ≥ 10 字、`overrideAck=true`）→ `version=3`，兩端（`GET /api/v1/operator/network-reviews` 與 `GET /api/v1/sitescore/decisions/{id}`）讀回終態一致。反例：缺前置頭或純空白 `Idempotency-Key`（`428 DECISION_PRECONDITIONS_REQUIRED`）、純空白 `If-Match`（`409 DECISION_VERSION_CONFLICT`）、純空白 `If-Actor-Match`（`409 ACTOR_CONTEXT_CONFLICT`）、`reason` 不足 10 字（`422`）、`WAIT` 缺 `conditions`（`422`）、`RETURN` 缺 `requiredData`（`422`）、覆寫建議未勾 `overrideAck`（`422`）及 `expectedApprovalId` 不符（`409 DECISION_CONTEXT_CONFLICT`）均於寫入前拒絕 |
| 步驟 9 治理前置讀回與決定入口（`GeneralSiteScoreExportFactory` + `GeneralSiteScoreEvidencePreview.sources()` → `JourneyRunner.read_record`；`GET /api/v1/operator/governance/snapshot` + `POST /api/v1/operator/governance/decisions`） | 正例：兩租戶真實步驟 8 產生的版本 3 決策（`decision.history` 為 v2 `submit` → v3 終態，另有恰好 1 筆 v1 `sitescore.decision.v1` `create` 稽核事件）經正式來源 owner 驗證授權（`auditor`+`site_reviewer` 或 `compliance_officer`+`site_reviewer`、`HIGHLY_RESTRICTED` 且 `ledger_observer_coverage.complete=true`；另驗 `CONFIDENTIAL` 可讀 `sources()` 但 ledger `observer_coverage.complete=false`）並讀回 `decision_version == 3`，送入 `JourneyRunner.read_record` 且期間落在 `[dateFrom, dateTo]`（含恰好等於邊界）時通過 `read:governance_history`，SiteScore 仍停用。授權與入口反例：單一 `auditor`、單一 `compliance_officer` 或 `INTERNAL` 等級於 `sources()` 被 `SiteScoreEvidenceDenied` 拒絕；`PENDING_REVIEW` 之 SiteScore 決策投影進 governance snapshot（`status="pending"`）後，呼叫 `POST /api/v1/operator/governance/decisions` 仍回 `409`（須改走其 canonical 入口）；單一 `executive` 無 `intervention:APPROVE`（呼叫回 `403`）。執行器反例：來源缺失／重複、跨租戶決策或租戶欄位洩漏（`tenant-isolation`）、缺 `candidate_id`、非嚴格正整數（`bool`／`0`）或與 `expectedDecisionVersion` 不符之 `decision_version`、非法 `source_digest`、來源期間早於 `dateFrom`／晚於 `dateTo`／起訖倒置，皆於開啟寫入前（`writes_armed=False`、0 筆異動請求）阻斷 |

#2225 另在 `tests/models/test_model_ready_receipt_origin.py` 以合成資料核對上表規則（本卡未改這些測試）：六種狀態各得不同收據（R2、R8，`:170`）；`PARTIAL` 保留已知值、核對已知值一致（R4，`:197, 1266, 1446, 1462, 1484`）；統計缺主要計數為 `MODEL_READY_INVENTORY_COUNTS_UNREADABLE`（R3，`:429`）；合法的 `UNKNOWN`／`SIMULATED` 收據可載入但拒絕放行（R5–R7，`:209`）；v1 原件依原契約載入、不能補欄位、不被覆寫，v2 不能改標成 v1（R13、R14，`:261, 276, 312, 320`）；完整性摘要涵蓋每個欄位，重算後內容矛盾仍被拒（R8，`:352, 401`）；runtime、admission、API 與 worker 在碰 MLflow 前拒絕 v2（R6，`:929, 1011, 1054, 1105`）；隔離 PG16 的 CLI 與同路徑重寫（R9、R13，`:494`）、安裝區分（R8，`:556`）、重裝時不產生收據（R11，`:571`）、同一快照（R9，`:592, 639`）、逾時（R12，`:701, 757`）、未查詢項目（R2，`:715`）與來源摘要（R10，`:771`）。

完整模擬分別揭露兩件事：
- **本測試核對範圍**：單一 200 筆成熟合成 SiteScore 資料經既有來源、收據、inventory、train（SIMULATED）保存模型卡、validation、backtest 與記憶體 GCS 產物；同時鐘、半開界線、實際快照內容／ID 一致。測試先注入不含秘密的 tracking／registry 哨兵，再於建構服務前同時綁本測試 `tmp_path` SQLite；核對實際 MLflow client 的 tracking／registry URI，兩版真實本機 train／register／run 讀回均保留。MLflow lineage 產物與 `LocalModelArtifactStore` 模型卡也各落本測試暫存目錄，DNS／socket／HTTP 攔截並在 teardown 斷言零外連嘗試，不接現場設定。普通模型核准沿原 `require_approval_document` 驗證；`BoundedModelTrainingRelease.promote` 四類 release 全拒，並於 8 次拒絕前後分別核對記憶體 `InMemoryLearningHubRepository` 的全部 7 個 `ModelAlias` 成員，以及本機 SQLite MLflow registered model 別名（`get_registered_model(name).aliases == {}` 與逐一 `_get_remote_alias` 皆為 `None`）、模型卡及記憶體 GCS 物件均無變更，**不證明正式持久 repository 的別名狀態，也不證明正式 CLI 初始化／saga 復原或 LearningHub API 零副作用**。完整最終 SHA／實跑收據依 §14 及 canonical 送審紀錄，不以舊 SHA 通過代替。
- **仍未驗／未完成**：真實來源、具名獨立標記主管核准與實際快照綁定、可執行首版回退、正式 release／啟用及兩租戶業務實跑。#2204 只先封閉 `BoundedModelTrainingRelease.promote` 方法，不代表正式 LearningHub API 已接 SiteScore gate，亦不代表這些證據或機制已齊備；交來源／標記責任卡及原母卡。前輪自指 FULL 僅屬歷史 fixture，不沿用。

## 4. 接回順序

各步沿用既有入口，不新增審批機制。前一步沒有證據就不做下一步。

| 步驟 | 負責角色 | 要求 | 完成證據 |
| --- | --- | --- | --- |
| 1. 指名標記主管 | 專案負責人 | 不可是標記提供者、模型訓練者或放行申請人 | 具名紀錄 |
| 2. 讀回標記數 | 有已授權真實來源讀取權的操作人（待 Supervisor 指派） | **目前無法執行**：先由 Supervisor 與 `ODP-MODEL-READY-RECEIPT-ORIGIN-261227` 決定已授權真實來源／目標環境與唯讀擷取路徑（4.1），並符合同一快照與重讀規則（4.2） | 同一 `REPEATABLE READ READ ONLY` 交易的收據、inventory 欄位、來源憑據、view 安裝檔 SHA-256、**有效 `TimeZone`**，**以及可驗來源快照身分與內容摘要或等價證據**（4.2 標為「步驟 2 採集」的項目；任一不符，或同批沒有可驗證的獨立來源證據，就不進入步驟 3） |
| 3. 標記核准 | 步驟 1 的標記主管 | 核對真實性、90 日成熟度、來源與時點；核准須明確綁同一來源快照／內容證明、實際訓練截止、半開選取區間、`max_rows` 及**選取時的有效 `TimeZone`**；缺件時拒絕核准，不進入步驟 4（4.2「步驟 3，訓練前」列）。Gate 2 的項目另計（4.3） | 綁定步驟 2 收據雜湊、安裝檔 SHA-256、**來源快照身分／內容證明與完整選取參數／截止**的具名獨立核准（4.2） |
| 4. 訓練與登錄 | **待 Supervisor／專案負責人指派與授權**（既有 `ODP-PRODUCTION-MODEL-REGISTRY-001` 僅獲准訓練與登錄 `SIMULATED` Dev 候選，原卡 `dev-prerequisites.md` §4.5 `:263`） | 既有 `train`，`--data-origin` 照實填寫；分開核准的半開查詢區間 `[bounds.start, bounds.end)` 與實際資料閉區間 `[temporal_min, temporal_max]`，確認 `label_maturity_time <= observed_at`、對回步驟 2／3 核准來源與安裝檔 SHA-256，**證明訓練連線的有效 `TimeZone` 與核准相同（現行 CLI 不輸出，屬缺件）**，並附可驗的來源快照或內容對照；這些對照在放行核准前核對（4.2「放行核准前」列），缺件或不符不進入步驟 5 | 模型版本、目標環境 `release_sha`、`dataset_snapshot_id`／SHA-256、來源快照內容對照、`query_sha256`、指標與模型卡 |
| 5. 模型放行核准 | `model-review-board` 或 `model-risk-owner`，不可是申請人；既有模型 release owner 負責實際 wiring | 送放行核准前，先完成 4.2「放行核准前」列的實際訓練快照對照，缺件或不符即停止。**`BoundedModelTrainingRelease.promote` 方法目前被 #2204 封閉，經該方法連 SHADOW 亦會拒絕；這不是正式 LearningHub API 的全入口封閉證明**。所有入口均維持操作禁令；後續仍須先補下述 SiteScore 專屬治理及 FULL／CANARY 的 durable flag owner／queue 綁定缺件，不可用 CLI 試跑確認。先由既有標記／升階 owner 完成真實標記核准與同批快照綁定，經獨審的後續變更解除 release block 後，才可依原程序以 `SHADOW` 驗證（`product_ops/modeling/README.md:204–218`）；執行環境只使用 production 別名，所以之後還要一份綁同模型版本的 `FULL` 具名核准，並附**不同且已核准的可執行回退版本**。第一版沒有先前的 `PREVIOUS_PRODUCTION` 別名，實際 `ROLLBACK` 會失敗（`modules/learninghub/application/release.py:975–1009, 1026–1034`），**首版可執行回退為放行前缺件**；標記核准機器檢核另由 `ODP-SITESCORE-LABEL-PROMOTION-GATE-261227` 接回 | 核准檔、可執行回退方案與放行紀錄 |
| 6. 解除停用 | `sitescore-platform-team`，另由獨立審查者審查 | 改接經審查的新路徑收據（內附 v1 不改寫，§3 R13、R14；是否、何時改用 v2 先依第 5 節決定），並更新 `production_contracts.py`、`check_live_e2e_gate.py` 的 `GOVERNED_DISABLED_SERVICES` 及相關測試。現行 v2 收據全部拒絕放行（R6），只換收據不會解除停用，還會讓 ForecastOps 也被拒絕；要改變 R6 須另有經審查的程式變更 | 已合併的 PR |
| 7. 部署後驗證 | 部署負責人 | SiteScore 顯示 `available=true` 且綁定步驟 5 的版本；`governedDisabled=false`；live gate 的**執行環境結果**通過（報告的 `ok`）。完整驗收 `full_acceptance` 要等步驟 9，不能在這一步要求；`full` 部署腳本目前與此順序衝突，見 4.4「正式判決」 | 同一 SHA 的部署產物 |
| 8. 兩租戶各一筆決策 | 各租戶的業務人員 | **任何寫入前**先滿足 4.4「階段 A」（授權、人員、Intake／listing 範圍、預期快照、原生讀回與 `sources` 讀回資格；後者須逐人核對雙模組與範圍），再經 8a 原始報告及綁定送審／獨立決定。決策 ID 在送審時才產生，此時不要求步驟 9 的 ID、版本或 `approval_ref` | 各租戶逐筆授權終態讀回（`GET /api/v1/sitescore/decisions/{id}`、`GET /api/v1/operator/network-reviews`、跨租戶 `404`，原生決策 `version >= 3`）。`sources` 唯一來源不是這一步的證據，留到步驟 9 的階段 C。**禁止要求或綁定 Dev 專用的 `acceptance-prerequisite-counts.json`**（僅 `ODP_DEPLOY_ENV == "dev"` 產生，`cloud_run_job_entrypoint.py:352–360`，非 `full` release 證據，也不是標記數） |
| 9. 回到原卡 | `ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001` | 依 4.4 區分兩條路線：**正式驗收（`full`／`LIVE`）**須備妥同版 `full` manifest、**六組流程都已核准**的同版 `LIVE` scope 與 `--evidence-class LIVE`；governance 的四組 ID、決策版本與期間，在步驟 8 兩筆終態讀回、且兩租戶 `sources` 都核對後才綁定（4.4 階段 C）；**Dev 診斷（`dev-admin`／`SIMULATED`）**僅限 Dev。兩者不可混用；目前 `full`／`LIVE` 授權與 scope 均缺，禁止實跑 | `full`／`LIVE`：同版完整六流程 `LIVE` 收據，且 `check_live_e2e_gate.py` 報告的 `full_acceptance.status` 為 `PASSED`（預設結束碼 0 不足；**缺件，待母卡取得授權與 scope**）。Dev 診斷：`SIMULATED` 收據不可替代 `full` 驗收 |

**步驟 5：逐入口證據界線（基準 `b0c385360760`；不是試跑指令）**

| 入口／實際 owner | 已核對的檢查與副作用界線 | 未完成與接手 |
| --- | --- | --- |
| `BoundedModelTrainingRelease.promote`（`product_ops/modeling/release.py:685–707`） | #2204 依 `spec.production_release_enabled=false` 在方法入口拒絕四類 release。隔離案例的零 alias／模型卡／核准 GCS 變化只證明這段方法，普通核准解析亦尚未進入 | 不等於真實標記核准及來源／快照綁定已實作，不可啟用 spec 或借其他入口繞過 |
| 正式 `python -m product_ops.modeling.release ... promote` 的 `main`／`build_production_resources`（`:2811–2822, 2861–2865`） | **進入 promote 前**已讀 settings、初始化 PostgresEngine／durable repository／MLflow／GCS 等資源，並讀取 `_read_approval` 核准檔。初始化可能執行 migration，且 `:1155–1161` 建構 production `LearningHubService` 時預設 `recover_on_startup=true`（`modules/learninghub/application/release.py:241, 282–289`），會在 promote gate／核准檔讀取前呼叫**未指定 model_name 的** `recover_incomplete_releases`。`:1740–1808` 可列舉、claim、完成或補償跨模型 saga；`:1581–1623, 1673–1729` 可寫持久層／稽核與遠端、持久 alias。**不是只有 migration，亦不能只評估 SiteScore 的副作用**。原 CLI 隔離回歸注入 `resource_builder`，跳過正式初始化／復原，不能證明其安全 | 禁止對環境試跑。既有 release composition owner 先確認初始化、跨模型 saga 啟動復原（含 inventory 共用 builder）、核准檔讀取、下面 durable flag wiring 及失敗時副作用 |
| 正式 LearningHub `POST /api/v1/learninghub/releases` → `LearningHubService.request_release` | `apps/api/oday_api/main.py:2597–2610` 掛正式 router，`apps/api/app/routes/learninghub.py:488–539` 以登入 actor、`model:PUBLISH`、revision／冪等前置呼叫**另一 owner**，不經 `BoundedModelTrainingRelease.promote`。`request_release` 重驗 global scope、冪等／版本、模型卡／validation／核准、backtest 等通用 gate（`modules/learninghub/application/release.py:830–943, 2608–2661`）。**獨立性有現行 SHADOW 例外**：`:2742–2794` 的 `_assert_release_authority` 允許已記錄的 `automated-validation-gate` 核准使用相同 requester／approver；人員治理角色與 CANARY／FULL／ROLLBACK 仍拒絕自審。此自動 gate 不是獨立標記主管核准；FULL／CANARY 另驗 `high_risk.model.publish`（`:820–828, 904`） | **現行未接 #2204 的 SiteScore 專屬 gate／獨立標記核准與同批來源綁定**。通用模型核准或已開旗標不能替代它；不能宣稱 API 已被 #2204 封閉。由原 release／標記 owner、`ODP-SITESCORE-LABEL-PROMOTION-GATE-261227-DEV-2` 接回核證與正式 wiring，未合併修改不得當已生效；本卡不試放行、不修改產品 gate |

**步驟 5 額外放行前缺件（不是試跑指令）**：`LearningHubService._require_production_release_flag`（`modules/learninghub/application/release.py:820–828, 904`）對 FULL／CANARY 要求 `high_risk.model.publish` 已經既有治理核准啟用，以及與 repository **同一引擎**的 durable flag owner／job queue 綁定。正式 `build_production_resources`（`product_ops/modeling/release.py:1143–1172`）建立 production LearningHub 時**尚未傳入 feature_flags／job_queue**。`BoundedModelTrainingRelease.promote` 方法目前先被 #2204 拒絕（不是正式 CLI 的初始化）；後續解除該 block，也不能拿 CLI 做探路：`:783–808` 在 `request_release` 的 flag 檢查前就寫入核准 GCS 產物、模型版本／模型卡。交既有模型 release owner 確認並修復原 composition，再驗收該 flag 的具名治理授權、同引擎 owner／queue 與無非預期副作用；**未接回前不得執行放行**，不由本卡新增 registry、開旗標或低層呼叫繞過。首版可執行回退是另一項獨立缺件，不能以此 flag 或回退字串替代。

**步驟 6、7 的先後：** live gate 不允許停用中的服務有 production 別名，而解除停用後沒有別名也會失敗。模型別名與解除停用的版本要安排在同一次上線。

### 4.1 讀回入口：目前是缺件

以下入口都查過，沒有一個可以直接交給操作人執行：

| 既有入口 | 不能用的原因 |
| --- | --- |
| `python -m product_ops.modeling.release inventory` | 說明寫 `without mutation`，但 `release.py:1146` 以預設值建立 `PostgresEngine`，啟動時會執行 `apply_runtime_migration`。資料庫沒有目前的 fingerprint 時，會寫入 DDL 與 migration 紀錄；同一 builder 還會建立 production LearningHub 並預設執行**無模型篩選的 release saga 復原**，可 claim／完成／補償及修改 alias、持久層與稽核（步驟 5）。inventory 的讀取意圖不使啟動變成唯讀 |
| `python -m product_ops.modeling.model_ready_receipt generate` | **不套用 migration**（§3 R13），也不建立 LearningHub；四項在同一快照讀取（R9）。仍不能交給操作人：沒有已授權的真實來源與目標環境，不輸出連線有效 `TimeZone`；產生的 v2 收據現行都拒絕放行（R6、R7）；`--output` 預設就是內附收據路徑，同路徑重寫見 R13 |
| `python -m product_ops.modeling.install_views inventory` | 不套用 migration，但只數前置資料，自己也註明不是合格標記數 |
| `python -m product_ops.modeling.sitescore_outcome_benchmark` | 沒有設為唯讀交易；讀出逐筆資料，不是彙總；預設輸出會覆寫已簽入的 Gate 2 收據 |
| Dev 部署的 `acceptance_prerequisite_counts` | 交易確實唯讀，但只數管理員、受邀帳號與決策，沒有標記數 |
| seed 分支的 `seed-dev-forecast-train`（`action=inventory`） | 只在未合併的 `seed-dev-data-backfill` 分支，連的是 Dev 模擬資料。它在連線字串設定 `default_transaction_read_only=on`，因此缺 migration 時會失敗而不是寫入；但這只是資料庫連線的預設值，仍走上列同一個 builder，不能證明 MLflow 或其他資源零副作用。輸出沒有 `TimeZone`、交易時間與內容證明。run `52638365320` 用的就是它（2.1） |

**在補上已授權的唯讀擷取入口之前，不要對任何環境執行前兩個指令。**

**真實證據接回尚無可用入口（交回 Supervisor 與 `ODP-MODEL-READY-RECEIPT-ORIGIN-261227`）：**

核對 `product_ops/deployment/cloud_run_job_entrypoint.py` 可知，現有部署工作無法靠「擴充 Dev 計數收據」取得真實標記：

- `_emit_acceptance_prerequisite_counts` **僅在 `ODP_DEPLOY_ENV == "dev"` 執行**（`:352–360`），且單一查詢上限 10 秒。
- `_install_model_ready_schema`（`model_ready_install`）**僅在 `ODP_RELEASE_PROFILE == "full"` 且 `ODP_DEPLOY_ENV in {"staging", "production"}` 執行**（`:404–407`），部署工作不在 Dev 安裝 `model_ready` view；Dev 現有的 view 由 seed 分支工具安裝。
- Dev 目前只有模擬資料（`seed-dev-data`），因此擴充 Dev 的計數欄位仍無法取得真實標記。

本卡不開通環境、也不實作新入口。**已授權真實來源／目標環境與唯讀擷取路徑仍待 Supervisor 與既有 `ODP-MODEL-READY-RECEIPT-ORIGIN-261227` 決定**，且任何後續採用的擷取路徑都必須保留三項不變條件：

1. **同一固定快照唯讀採集**：業務列、彙總、安裝身分、有效 `TimeZone` 及 4.2 的可驗來源快照／內容證明，須在單一 `REPEATABLE READ READ ONLY` 交易採集。#2201 既有 inventory 在固定快照外另開**同來源 `READ COMMITTED READ ONLY` 契約重驗**（範圍見 §3 R11），不在該連線補採列或彙總；須保持來源、角色、RLS／租戶等核對及 timeout，不能為「同交易」刪掉它（詳 4.2）。不得呼叫 `apply_runtime_migration` 或寫入 DDL。
2. **未知即拒**，分兩層判斷，都不可填入 `0` 充當實測：
   - **收據層**：版本不符、讀不到計數、附加計量未知、契約變更或逾時，依 §3 R2–R4、R11、R12 標為 `NOT_QUERIED`／`PARTIAL`，或拒絕產生收據。
   - **步驟 2 交接層**：缺獨立來源證據，或有效 `TimeZone` 沒有記錄、讀不到或不是 `UTC`，屬步驟 2 交接不符，不進入步驟 3（4.2）。收據不記 `TimeZone`，也不判斷來源真偽，所以**收據本身仍可為 `COMPLETE`、`source_origin=UNKNOWN`**，不能因此當成交接已相符，也不必改標收據狀態（R4、R7、R9）。
3. **合成限制**：不得把模擬資料或 `seed-dev-data` 標成真實資料；負責人 2026-12-01 的決定只允許模擬資料用於 DEV 候選。

### 4.2 同一來源與時點的核對

收據、inventory 與安裝檔雜湊若獨立讀取，不能確認是同一份資料；即使同交易，**彙總仍不能說明逐列內容**。v2 收據記哪些欄位、各狀態如何判讀、兩種摘要的證據界線，以 §3 R1–R14 為準，本節不重寫，只列交接時要逐項核對的值。「相同 `query_sha256`、不同列內容」的合成反例見 §3 測試表。**步驟 2 只接受既有來源責任卡在同一固定 `REPEATABLE READ READ ONLY` 快照採集的完整證據**，並依下表「核對時點」欄分步核對；契約重驗另依下段保留，不與採集混為一談：

**同來源唯讀契約重驗（#2201 已合併的既有實作）**：觸發範圍、比對內容與 `MODEL_READY_CONTRACT_CHANGED` 的意義見 §3 R11。既有 `PostgresEngine.open_readonly_verification_client`／psycopg adapter 會核對相同 server／database、登入與有效角色、row_security、app tenant、registry OID 等來源身分（摘要，完整條件以 `_verify_contract_in_fresh_snapshot` 為準）；不可移除或借其他資料庫補驗。它是偵測固定快照外已提交契約改變的信任邊界，**不是第二份業務數據採集，也不證明可變來源列不曾改變**。重驗無法進行、origin 不符、偵測到契約變更或逾時時拒絕（R11、R12），不能以舊快照可讀為由接受。真實採集入口仍缺，§4.1 不因此成為可執行指令。

| 核對項目 | 核對時點 | 必須符合 |
| --- | --- | --- |
| 資料庫與交易 | 步驟 2 採集 | 記下 `current_database()`、`current_user` 與交易時間；`transaction_read_only` 為 `on` |
| 連線有效時區 | 步驟 2 採集 | 在**選取資料的同一連線、同一交易**讀 `current_setting('TimeZone')` 並保存。步驟 2 採集時未記錄、讀不到或不是 `UTC` 即不符。步驟 3 核准綁定的時區與步驟 4 訓練連線的時區也須是 `UTC`，分別在下方「步驟 3，訓練前」與「放行核准前」兩列核對（理由見下文「連線時區」） |
| 部署版本 | 步驟 2 採集 | 真實來源所在目標環境之部署或安裝證據中的 `release_sha`（Dev 專用 `acceptance-prerequisite-counts.json` 不可替代 staging／production 真實來源證據）。model-ready 收據本身沒有這個欄位 |
| view 版本 | 步驟 2 採集 | 收據 `view_version` ＝ inventory `contract_version` ＝ `MODEL_SPECS["sitescore"].expected_view_version` ＝ v2 收據 `expected_view_version` |
| view 安裝身分（非資料內容） | 步驟 2 採集 | inventory `installer_sha256` ＝ `model_ready.view_contracts.installer_sha256` ＝ 該部署 SHA 中 `product_ops/modeling/sql/model_ready_views.sql` 的 SHA-256。現行基準 `221e349431d9`（#2287 合併 `155c7d0fe3b3` 起）為 `5699546cb65154bad9ef5f641535be24532a5bc7fc903da79506784f3a16c9fa`。#2287 改了 `candidate_site_view` 所讀的 `order_run_settlements`（`model_ready_views.sql:1128`）與 `heatzone_training_view`，`candidate_site_view` 本身的定義文字沒變、行號後移 3 行。**以下都是歷史值，不可當成現行安裝**：`05c50890f2ff`（#2277）至 #2287 之前為 `6e44fe588df390419475d953b2b8f69e3a40fb807896432cbba84c19a18bacc1`；`236504cee6ea`（#2230）至 `2d40837611dc` 為 `aee60e2196ceb380b579ea429213ec87d0686555a337ca8e4f945d6f9b313c74`； `b0c385360760` 至 `68d7134da1fe` 為 `b57c67786a4f28fac238820800a50145f1209b7ee0c5f401126095d33d61899f`。這幾版的 `view_version` 都是 `candidate-site-view-v2`。#2277 只改 `heatzone_training_view`，`candidate_site_view` 的定義沒有變；但摘要涵蓋整個檔案，所以安裝新版後仍要重讀。Dev 在 2026-12-29 讀回的是 `aee60e21…`（2.1），屬 #2277 之前的安裝；staging／production 目標環境安裝哪一版仍未知，必須讀回。v2 收據該項的 `installer_sha256` 須等於此值。收據中的摘要是 registry 記錄的安裝檔身分，須與目標環境部署或安裝證據相符，單獨不能確認現行 view SQL（§3 R8）；v1 capability 無此欄，不能自行補寫舊收據，須重新產生 v2 |
| 契約狀態 | 步驟 2 採集 | inventory `contract_trainable` 為 `true`、`blocked_reason` 為空；v2 收據該項 `measurement_status` 為 `COMPLETE`、`blocked_reason` 為 `null` |
| 筆數 | 步驟 2 採集 | 收據 `eligible_count` ＝ inventory `eligible_row_count`；收據 `observed_count` ＝ inventory `labeled_row_count`；SiteScore 項須為 `COMPLETE`，且兩者都達到 SiteScore 的 `minimum_rows`（200，§3 R1）。`NOT_QUERIED`、`PARTIAL`、實測 `0` 與 inventory 佔位 `0` 的判讀見 §3 R2–R4 |
| 品質 | 步驟 2 採集 | inventory `quality_measured_row_count` ＝ v2 收據 `quality_measured_row_count`，同樣達到 200（R1） |
| 時點 | 步驟 2 採集 | v2 收據 `observation.clock` 為 `DATABASE`，`observed_at` 與 `snapshot` 照實保存；`clock=CALLER` 不符；綁定或檢查失敗時根本沒有收據（§3 R9）。資料期間 `temporal_min`、`temporal_max` 照實附上，其檢查見 R5 |
| 收據完整性 | 步驟 2 採集 | 以 `compute_receipt_sha256` 重算，與 `integrity.content_sha256` 相同。證據界線見 §3 R8：只表示內容與所載摘要相符，不能據此認定彙總未被改寫、誰產生、來源真實或列內容相同 |
| 來源類別 | 步驟 2 採集 | 依 §3 R7 判讀：`UNKNOWN` 本身不算不符，但不是來源證據，本列看同批是否附有可驗證的獨立來源證據；`SIMULATED` 不符。真實性由獨立來源證據證實，並由步驟 3 的標記主管核准 |
| 來源快照身分與內容（步驟 2 採集） | 步驟 2 採集 | 由既有 `ODP-MODEL-READY-RECEIPT-ORIGIN-261227-DEV` 接回父卡，提供與上述同交易、同租戶／資料集／版本／截止綁定的可驗來源快照識別及內容摘要，或可重現同一批列的等價證據；覆蓋被選列的 features、labels、source lineage、成熟時點、首末開店日、排序及筆數，並註明選取時的有效 `TimeZone`，不得只給 relation、installer SHA、查詢 hash 或彙總筆數。真實來源授權與採集路徑仍待父卡／Supervisor 決定；DEV 工程完成不授予真實來源使用權 |
| 選取與具名核准（步驟 3） | 步驟 3，訓練前 | 標為步驟 2 的項目都相符且同批有可驗證的獨立來源證據後才產生。核准紀錄明確指向同一來源快照身分／內容證明、彙總收據 hash、目標部署／安裝 SHA、真實性、實際訓練截止、半開 `bounds.start/end`（含時區偏移）、有效 `TimeZone`、實際閉區間及 `max_rows`；由已指名獨立主管核准，不得核准後再補內容或換截止；缺件或不符時不進入步驟 4 訓練 |
| 訓練對照（步驟 4／5） | 放行核准前 | 步驟 4 訓練後才產生。實際訓練快照之內容／逐列摘要、`dataset_snapshot_id`／SHA-256、`row_count` 與逐列 `training_as_of_time` 對回步驟 2／3 的同批來源與核准選取；訓練連線的有效 `TimeZone` 須與核准相同，否則連 `dataset_snapshot_id` 都不能直接比較；封裝前後格式不同須由既有 owner 提供可驗映射，不能要求兩種不同編碼的 hash 盲目相等，也不能以 `query_sha256` 相等代替內容比對；缺件或不符時不送步驟 5 放行核准 |

**依「核對時點」欄分三次核對（不論結果，SiteScore 都維持停用，見 R6 與步驟 5）：(1) 標為「步驟 2 採集」的項目有任一缺少、不符或無法驗證，或同批沒有可驗證的獨立來源證據，該次讀回作廢，不進入步驟 3；(2) 「步驟 3，訓練前」的具名核准缺件或不符，不進入步驟 4；(3) 「放行核准前」的訓練快照對照缺件或不符，不送步驟 5。** 步驟 3 的核准與訓練快照在步驟 2 時還不存在，不列入步驟 2 的判斷。來源類別依 §3 R7：`UNKNOWN` 本身不算不符，`SIMULATED` 不得當作真實證據。進入步驟 3 不等於可以放行：所有 v2 收據仍依 R6 拒絕放行。目前可驗來源快照／內容證明與具名綁定均缺；本卡不採集資料、不新增產品入口或核准格式，來源工程沿上述 DEV／父卡，核准與升階工程沿 `ODP-SITESCORE-LABEL-PROMOTION-GATE-261227-DEV`／父卡接回。 不可只換掉不符的那一項，也不可把不同快照的業務採集拼成一份；要在新的固定快照交易重讀標為「步驟 2 採集」的全部項目並保留上述同來源契約重驗。

**何時必須重讀舊收據（舊收據失效與重讀條件）：**

- 2026-07-25 的 v1 收據（`pg16-production-model-inventory-2026-07-25-v1`）只保留為歷史證據，不可沿用、不可自行補寫來源，必須重新取得同一交易的新讀回。loader 仍依原 v1 契約載入它，加上 v2 專有欄位會被拒（§3 R14）；`write_receipt` 不會覆寫它（R13）。新讀回必須是 v2，並寫到新路徑。
- 符合以下任一條件時，先前收據與其綁定的標記核准立即失效，必須以**新的單一 `REPEATABLE READ READ ONLY` 交易**重讀上表標為「步驟 2 採集」的全部項目（同一唯讀交易重讀只比對這些項目），再重新取得步驟 3 具名核准，並在放行核准前重新核對訓練快照：
  1. `product_ops/modeling/sql/model_ready_views.sql` 或 `model_ready.view_contracts.installer_sha256` 改變（即使 `view_version` 仍維持 `candidate-site-view-v2`）。
  2. `view_version` 或 `MODEL_SPECS["sitescore"].expected_view_version` 改變。
  3. 目標環境、資料庫或部署 `release_sha` 改變。
  4. 上表標為「步驟 2 採集」的任一項缺失、不符或無法驗證，或同批缺少可驗證的獨立來源證據（`UNKNOWN` 本身不算不符，§3 R7）。
  5. `integrity.content_sha256` 驗證失敗，或步驟 2 的來源憑據、快照身分／內容摘要，以及步驟 3 核准的選取範圍無法證實（即使彙總 hash 或 `query_sha256` 一致）。
  6. 來源資料內容或成熟母體更新，或預計訓練的觀察截止／實際資料閉區間 `[temporal_min, temporal_max]` 異於已核准收據的 `observed_at`／`[temporal_min, temporal_max]`。
  7. 步驟 2 採集或步驟 3 核准所綁的有效 `TimeZone` 沒有記錄、不是 `UTC`，或資料庫、角色、伺服器的時區預設改變。步驟 4 訓練連線的時區不符在「放行核准前」列核對，處理見下文「可驗的來源快照或內容對照」。
  8. v2 收據的 SiteScore 項不是 `COMPLETE`、`observation.clock` 不是 `DATABASE`，或產生收據時失敗（包括 `MODEL_READY_CONTRACT_CHANGED`、`MODEL_READY_INVENTORY_COUNTS_UNREADABLE`、逾時，以及觀測綁定或指定時點被拒，見 §3 R3、R9、R11、R12；這些失敗都不會發布收據，見 R13）。

**訓練資料快照與選取範圍如何對回獨立主管核准的來源與時點：**

`BoundedModelTrainingRelease.train`（`product_ops/modeling/release.py`）接收 `--start`／`--end`（`DataBounds`）、`--max-rows`、`--data-origin`，封裝 `source_relation = model_ready.candidate_site_view`、`query_sha256`、`dataset_snapshot_id`、`dataset_snapshot_sha256`、`row_count` 與 snapshot `time_range`。**`max_rows` 並無獨立封裝欄位供讀回**（`:416–430`），只透過 `query_sha256` 綁定；必須由步驟 3／5 的核准紀錄明確保存其數值及完整查詢參數，不能事後從筆數推算。

**現行 train CLI 沒有接受核准 `as-of` 時點的參數**（`:2786–2797`）。`PostgresModelReadySource.load` 未傳 `as_of_time`，回傳值預設為執行時鐘（`models/model_ready/storage.py:172, 902–913`）；`prepare_model_rows` 用它檢查成熟度並逐列寫入 `training_as_of_time`，該欄亦納入內容快照 ID。重讀收據再執行 train **不會自動綁定**收據 `observed_at`。本卡僅在測試 `_SharedSiteScoreSource.load` 沿既有載入結果以 `replace(..., as_of_time=observed_at)` 固定截止，並核對實際快照每列與重跑內容／ID，不代表正式 CLI 已具此能力。來源收據卡與標記核准卡須接回**實際訓練截止、可驗的同批來源內容與核准快照對照**；未能證明時阻擋步驟 4／5，不得自行新增參數、繞過成熟度或把離線通過當正式授權。

接回步驟 4／5 時須分開**核准的半開查詢區間**與**實際資料閉區間**，並補齊**同一批來源內容證明**：

- **半開查詢區間 vs 實際資料閉區間（`models/model_ready/storage.py:400–440, 856–868`）**：inventory 的 `temporal_min`、`temporal_max` 是合格且有標記列中**實際開店日 `opened_on` 的最小值與最大值**（閉區間 `[temporal_min, temporal_max]`），而訓練 SQL 使用半開區間 `opened_on >= bounds.start AND opened_on < bounds.end`。**不可把整個半開區間限在 `[temporal_min, temporal_max)`**——恰好 200 筆時會漏掉 `opened_on == temporal_max` 那一天，跌至 199 筆並遭 `train` 拒絕。應分開驗證：
  1. **先證明本次選取連線的有效 `TimeZone` 是 `UTC`**，才可使用這個範例：`bounds.start` 取 `temporal_min` 當日 `00:00Z`，`bounds.end` 取 `temporal_max` 次日 `00:00Z`。時區未知或不是 `UTC` 時停止，不得自行換算另一組界線代替。
  2. 逐列核對，不能只看筆數：第一筆與最後一筆的 `opened_on` 分別等於核准的首日與末日，列數、店別與排序都和核准的同批內容相同。實際載入列與快照之開店日全數落在閉區間 `[temporal_min, temporal_max]` 內，且所有列皆滿足 `label_maturity_time <= observed_at`（`product_ops/modeling/sql/model_ready_views.sql:1461`）。
- **連線時區會改變選到的列**：`opened_on` 是 `DATE`（`model_ready_views.sql:954–962, :1405–1411`），訓練 SQL 直接拿它和帶時區的界線比較（`models/model_ready/storage.py:856–868`）。PostgreSQL 會先以**連線的 `TimeZone`** 把日期換成當地午夜，所以同一組界線在不同時區選到不同的店。

  | 有效 `TimeZone` | `2026-01-01` 換算後 | 下界 `2026-01-01T00:00Z` | `2026-07-20` 換算後 | 上界 `2026-07-20T00:00Z`（不含） |
  | --- | --- | --- | --- | --- |
  | `UTC` | `2026-01-01T00:00Z` | 選入 | `2026-07-20T00:00Z` | 排除 |
  | `Asia/Taipei` | `2025-12-31T16:00Z` | **漏掉** | `2026-07-19T16:00Z` | **已成熟時誤收** |

  接手時要注意以下各項。前三項由本卡新增的隔離 PG16 案例核對；view 視窗由所列既有測試涵蓋；最後一項只讀程式，沒有查詢環境：
  - **彙總看不出來**：`temporal_min`／`temporal_max` 是日期，不受時區影響。該合成 PG16 測試（`test_model_ready_receipt.py:623–730`）中兩時區的 v2 收據相同，屬 §3 R9 的固定欄位合成對照（包裝來源為 `CALLER`）；彙總計數、日期、`source_snapshot_sha256`（R10）與 `query_sha256` 在兩種時區相同，收據不記 `TimeZone`，筆數也可能同為 200。只有逐列內容能分辨。
  - **快照 ID 也受影響**：`dataset_snapshot_id` 雜湊的是帶時區偏移的時間文字（`product_ops/modeling/release.py:2668–2708`）。內容相同的列在 `UTC` 與 `Asia/Taipei` 連線會得到不同 ID，因此只有時區相同才能直接比對。
  - **既有契約重驗不檢查時區**：重驗另開一條連線，核對的身分欄位沒有 `TimeZone`（`storage.py:35–46`）。若時區來自資料庫預設，兩條連線一致，不會被發現。若只在讀取交易用 `SET LOCAL TIME ZONE` 改成不同偏移，固定快照讀取會被 `MODEL_READY_CONTRACT_VERIFICATION_ORIGIN_MISMATCH` 拒絕，因為 `postmaster_start_time` 的文字也隨時區改變。所以不能只在讀取端臨時改時區，必須由來源責任卡處理兩條連線的一致性。
  - **view 本身也用連線時區**：90 日與 91 日的視窗以 `timestamptz ± interval` 計算（`model_ready_views.sql:1033–1049, :1390–1397`），遇到夏令時間會差一小時。既有 `tests/integration/test_model_ready_geo_views.py` 的 `test_candidate_site_view_windows_share_exact_instants_across_dst` 已涵蓋。
  - **現況**：`PostgresEngine`、inventory 與 train CLI 都沒有設定或輸出時區，實際值取決於資料庫、角色、伺服器預設或 `PGTZ`。目標環境的值**未查、未知**，所以步驟 2／3／4 維持封閉。
- **來源與目標環境版本對齊**：訓練來源的環境／資料庫、目標環境部署／安裝證據提供的 `release_sha`（不可沿用 Dev 專用 `acceptance-prerequisite-counts.json`）、`view_version` 與 `model_ready.view_contracts.installer_sha256` 必須與步驟 2 收據及步驟 3 具名核准完全相同。
- **可驗的來源快照或內容對照（缺件即阻擋）**：後續 `train` 會重新查詢可變的 `model_ready.candidate_site_view`，而 `query_sha256`（`models/model_ready/storage.py:902–913`）**只雜湊查詢參數**（relation、required_columns、bounds、max_rows），**不綁定實際列內容**。因此僅來源版本與邊界相符，不足以證明 `train` 讀到與步驟 2／3 核准同一批資料。必須以**步驟 2 同交易已保存、步驟 3 已具名核准的同一來源快照身分／內容證明**對照 `dataset_snapshot_id`、`dataset_snapshot_sha256`、逐列內容摘要、實際 `training_as_of_time` 與 `row_count`，而不是訓練後才補一份未核准來源。這是「放行核准前」列的核對：實際訓練快照的內容、選取、截止或訓練連線時區與步驟 2／3 任一不符，不送放行核准，須重讀整份來源並重新核准；缺證明時阻擋放行，不得用相同查詢 hash 補過。
- `--data-origin` 必須照實對應已核准的資料來源類別（真實 vs `SIMULATED`）。現行 `BoundedModelTrainingRelease.promote` 方法已由 #2204 的 `production_release_enabled=false` 拒絕其所有 SiteScore release 類型（不涵蓋獨立 LearningHub API）；真正的標記核准與同批快照綁定仍待 `ODP-SITESCORE-LABEL-PROMOTION-GATE-261227` 接回，不得改 spec 或直接走低層 release 繞過。

### 4.3 PG16 訓練標記與 Gate 2 是兩件事

| | PG16 訓練標記（本卡的停用條件） | Gate 2（`intake_packet.md` 的交接包） |
| --- | --- | --- |
| 內容 | ≥ 200 筆 90 日已實現淨營收標記，加上獨立標記主管核准 | 下表全部項目 |
| 依據 | `production_contracts.py` 的 `activation_gate` | `docs/evidence/models/sitescore/human-data-gate/`、`models/sitescore/opening_outcome.py` |
| 權責 | 停用契約屬 `sitescore-platform-team`；標記主管尚未指名 | 真實結果資料屬 Human/Ops（`ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001`）；預測來源屬工程（`ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001`） |

**200 筆 90 日標記通過，不代表 Gate 2 通過；反之亦然。** 步驟 3 的標記核准不能當成 Gate 2 的證據。Gate 2 目前為 `FAIL_CLOSED`，以下各項都沒有驗證：

下表是 `models/sitescore/opening_outcome.py`（`_evaluate_gate2_thresholds`、`is_lineage_governed`）現行判定的摘要，**每一列都必須通過**；規則以該檔為準。各列使用的母體不同，不可互換：

| 母體 | 包含哪些列 | 用在哪裡 |
| --- | --- | --- |
| 90 日成熟列（嚴格） | 合格且有 90 日實際營收，並通過開店日數、標記成熟時點、觀察窗與品質檢查 | 成熟標記數、90 日配對與誤差、區間、P80，以及 M6／M12 **實際結果**覆蓋率的分母 |
| M6 成熟列 | 合格且有 90 日實際營收，另有 M6 實際營收、滿 180 日、沒有標示未涵蓋。**不要求通過嚴格 90 日檢查** | 只用在 M6 **預測配對**覆蓋率與 M6 誤差 |
| M12 成熟列 | 同上，改為 M12 與 365 日 | 只用在 M12 **預測配對**覆蓋率與 M12 誤差 |

| Gate 2 要求 | 分子／分母 | 門檻 | 沒有成熟列時 | 現況 |
| --- | --- | --- | --- | --- |
| Gate 2 自己的成熟標記數 | 合格且有 90 日實際營收，並通過開店滿 90 日、標記成熟時點、觀察窗與品質檢查的列數 | ≥ 200 | 0 筆，不通過 | **未驗**。它比 PG16 收據的 `observed_count`（合格且有標記）與 `eligible_count`（只看合格旗標）都多了檢查（§3 R1），不能互相代替 |
| 90 日預測配對覆蓋率 | 有有效預測的 90 日成熟列／90 日成熟列 | ≥ 70% | 記為 0，不通過 | **未驗**；收據的配對預測為 0 |
| M6 預測配對覆蓋率 | 有有效 M6 預測的 M6 成熟列／**全部 M6 成熟列**（含未通過嚴格 90 日檢查者） | ≥ 70% | M6 成熟列為 0 時，**只有本項**視為通過；筆數未知則不通過 | **未驗** |
| M12 預測配對覆蓋率 | 有有效 M12 預測的 M12 成熟列／**全部 M12 成熟列**（同上） | ≥ 70% | 同上，改看 M12 | **未驗** |
| M6 實際結果成熟覆蓋率 | **同時**是嚴格 90 日成熟列與 M6 成熟列的列／嚴格 90 日成熟列 | ≥ 70% | **沒有例外**：沒有符合分子的列就是 0%，不通過 | **未驗**；現行 view 沒有 M6 營收欄位 |
| M12 實際結果成熟覆蓋率 | **同時**是嚴格 90 日成熟列與 M12 成熟列的列／嚴格 90 日成熟列 | ≥ 70% | **沒有例外**，同上 | **未驗**；現行 view 沒有 M12 營收欄位 |
| 預測區間上下界覆蓋率 | 有有效預測，且 P10、P90 皆有效並滿足 P10 ≤ P90 的列／90 日成熟列 | ≥ 70% | 記為 0，不通過 | **未驗**；現行 view 沒有區間欄位 |
| P80 覆蓋率 | 實際值落在 [P10, P90] 的列／90 日成熟列（不是只除以有區間的列） | ≥ 70% | 記為 0，不通過 | **未驗**，同上 |
| 90 日標準化誤差 | 配對列的絕對誤差總和／同一批配對列的實際營收總和。**實際營收總和為 0 時**：絕對誤差總和為 0 記為 0（通過），非 0 記為 999（不通過） | ≤ 0.25 | 沒有任何配對時兩個總和都是 0，誤差記為 0，本項會通過；標記數與覆蓋率仍會擋下 | **未驗** |
| M6、M12 標準化誤差（各自計算） | 同上，包含營收總和為 0 的規則；各用自己的 M6／M12 成熟配對列，未配對列的營收不計入分母 | 各 ≤ 0.25 | 該期成熟列為 0 時，**只有該期誤差**視為通過；筆數未知則不通過 | **未驗** |
| 受治理的預測來源（prediction lineage） | 預測來源已驗證；有資料快照 ID、產物來源 ID 與有效的預測收據 SHA-256；**`model_version` 必須等於 `candidate-site-view-v2`**（`CANONICAL_INVENTORY_VERSION`，`opening_outcome.py:26, 1095–1106`）；來源類別在允許清單內 | 全部符合；其他非空版本（例如 `candidate-site-view-v1`）即使來源驗證通過也不合格 | 不適用 | **未驗**。有下列任一情況，來源不算已驗證（`prediction_source.py:709–740`）：5 筆以上的 90 日預測全部等於實際值；5 筆以上非零營收店的 M6 實際值全部恰為 90 日的 2 倍；標示 M6 已涵蓋、店齡滿 180 日，卻沒有 M6 實際營收。 |

四點容易混淆：

- **預測配對覆蓋率**問的是「該期成熟的列有沒有預測」，**實際結果成熟覆蓋率**問的是「嚴格 90 日成熟的列有多少已走到 M6／M12」，分子與分母都不同。例如 200 筆嚴格成熟列之外，另有 100 筆只算 M6 成熟而沒有預測：配對覆蓋率是 200／300（66.7%，不通過），實際結果覆蓋率是 200／200（100%）。
- **90 日營收與預測全為 0 仍不會通過 Gate 2**：誤差雖記為 0，但 5 筆以上且全部相等會被視為以實際值充當預測，來源不算已驗證。M6／M12 的誤差沒有這項檢查。
- M6 或 M12 完全沒有成熟列時，雖然該期的預測配對與誤差視為通過，實際結果成熟覆蓋率仍是 0%，所以 **Gate 2 整體仍不通過**。
- 收據的 `reason_code` 只顯示依序第一個未通過的項目，不能據此推論其他項目已通過。

除上述數值條件外，交接包另要求資料快照 ID 與 SHA-256、成熟母體雜湊、具名證據負責人與截止時點，目前同樣**未驗**。

**預測來源權威、雜湊、逐列綁定與單筆畸形區間（`models/sitescore/prediction_source.py:281–369, 595–679, 753–782`）：**

- **權威來源與身分**：必須提供 `prediction_receipt` 或 `model_registry_evidence`（兩者皆無即 `MISSING_GOVERNED_LINEAGE`；兩者都給時只驗收據），`provenance` 須在允許清單內，且 `authority_attestation`／`provider_identity` 須為核准值（不可含 caller／self-attested／unverified）。
- **雜湊與筆數：兩種來源的要求不同**：

  | 核對 | `prediction_receipt`（`:301–369`） | `model_registry_evidence`（`:408–541`） |
  | --- | --- | --- |
  | 雜湊 | `integrity.content_sha256` 與 `records_sha256` **兩個都必須**等於重算值 | **只需一個** `prediction_receipt_hash`（或 `content_sha256`），等於重算的 content **或** records 雜湊其中之一 |
  | 宣告筆數 `record_count` | 必填，且等於收據實際列數 | 可省略；有填就必須等於實際列數 |
  | 實際筆數 | 必須等於評估列數 | 同左；省略宣告不會免除這項 |
  | 其他 | 收據的 schema、kind、model、service | 必須含精確的目標模型版本，並讀回權威預測列 |

- **逐列綁定**：每筆以 `(entity_id, prediction_as_of, model_version, horizon_code)` 對回來源；`entity_id` 對不到時，會改用同一列的 `store_id` 配對（`:397–405, 554–562, 626–635`）。`prediction_as_of` 必須等於 `opened_on` 且不可為未來日期，重複（`DUPLICATE_PREDICTION_SOURCE`）或兩種鍵都缺配（`UNMATCHED_PREDICTION_SOURCE`）皆拒。
- **單筆畸形區間即整體失去 lineage**：任一筆缺 `p10`／`p90`、非有限數值、負界線、`p10 > p90` 或 `p50` 超出 `[p10, p90]`，`verify_sitescore_prediction_source` 即回 `MALFORMED_INTERVAL_BOUNDS`，Gate 2 整體失去 lineage（`MISSING_GOVERNED_LINEAGE`）並維持停用。**區間覆蓋率看不出全部問題**，因為它只數「P10、P90 皆為有限數值且 P10 ≤ P90」的列（`opening_outcome.py:1693–1711, 1742`）。200 筆成熟列中只有一筆異常時：

  | 單筆異常 | 有效上下界／成熟列 | 覆蓋率 | 來源驗證與整體結果 |
  | --- | --- | --- | --- |
  | 缺 `p10`／`p90` | 199／200 | 99.5% | 失去 lineage，拒絕 |
  | `p10 > p90` | 199／200 | 99.5% | 同上 |
  | `p10` 為負 | 200／200 | 100% | 同上 |
  | `p50` 低於 `p10` | 200／200 | 100% | 同上 |
  | `p50` 高於 `p90` | 200／200 | 100% | 同上 |

**來源驗證通過，不等於正式報表會接受：**

- 正式報表附上資料 manifest 時會重新驗證來源，但**只讀** Gate 2 收據內的 `prediction_receipt`，或 manifest 任一列附帶的 `_prediction_receipt`（`opening_outcome.py:634–640, 2464–2473, 3444–3463`），不會帶入 `model_registry_evidence`。
- 因此只用 registry 證據算出 `GATE2_CRITERIA_MET` 的結果，附 manifest 產生報表時仍是 `REJECTED_GOVERNED_DISABLED`／`UNTRUSTED_EVIDENCE`。要接到報表，必須同時交付預測收據。
- 不附 manifest 時，報表會把未核對的項目列為 `Not Confirmed`，但狀態可能仍沿用收據宣告的 `PASSED`。**交接必須附 manifest**，不能拿沒有 manifest 的報表當通過證據。

**Gate 2 收據時效 vs model-ready 收據（v1、v2；model-ready 規則見 §3 R5、R9）：**

| 項目 | Gate 2 收據驗證（`opening_outcome.py:2352–2416`） | model-ready 收據（`models/shared_ml/model_ready_receipt.py:282–286` 兩版共用；v2 資料期間 `:178–193`） |
| --- | --- | --- |
| 時區與格式 | 頂層 `observed_at`、`benchmark_summary.observed_at`、`model_card.created_at` 皆須為有時區 ISO-8601 | `observed_at` 須符合 ISO-8601 UTC 格式（v1、v2）；v2 另須能解析為實際日期時間（`:218`） |
| 最大年齡 | **30 日**（超過 30 日即拒） | **不檢查**（v1、v2） |
| 未來容忍 | **+300 秒**（超過即拒） | **不檢查**（v1、v2；`observed_at` 不與現在比較） |
| 交叉一致 | 頂層與 summary `observed_at` 相等；與 `model_card.created_at` 差 ≤ 300 秒 | v1 不適用（沒有資料期間欄位）。v2 的資料期間依 §3 R5，完整條件以 `models/shared_ml/model_ready_receipt.py:178–193` 為準：零觀測列填了任一端點會被拒；有觀測列且狀態為 `COMPLETE` 時，缺任一端點也會被拒；有值的端點另須能解析、不晚於 `observed_at` 且起訖不顛倒 |

**正式報表入口與分項裁決（`product_ops/modeling/sitescore_outcome_benchmark.py:92–104` → `evaluate_sitescore_gate2_receipt_for_report`，`opening_outcome.py:3818–3844, 3896–3905`）：**

- 數值門檻旗標不等於正式報表裁決。正式 Markdown 報表經 `write_evidence_markdown` 呼叫 `evaluate_sitescore_gate2_receipt_for_report`：
  - **零成熟母體**（如空 inventory 或僅 90 日成熟無 M6／M12 成熟列）：對應 M6／M12 預測配對覆蓋率、MAE 與 `Normalized MAE Summary` 顯示 **`UNVERIFIED (NO_MATURE_LABELS)`（`N/A (0 mature)`）**，不會將空集合判定為 `PASS`。
  - **零配對預測**（有成熟列但 0 筆配對預測）：三期 MAE 與 `Normalized MAE Summary` 顯示 **`UNVERIFIED (NO_MATCHED_PREDICTIONS)`（`N/A (0 matched)`）**，不會顯示 `PASS`。
  - **驗證錯誤**（如跨版 `candidate-site-view-v1` vs `v2`、時效超界、雜湊不符、`y_pred=y_true substitution`）：整份報表標為 **`Gate Status: REJECTED_GOVERNED_DISABLED`**、**`Reason Code: UNTRUSTED_EVIDENCE`**、各指標為 **`UNVERIFIED (UNTRUSTED_EVIDENCE)`**。
  - **僅單筆畸形區間**（不破壞 MAE 配對但毀損 lineage）：報表維持各列實際數值（`Interval Bounds Coverage` 為 199／200 或 200／200，都顯示 `PASS`），但整體仍為 **`REJECTED_GOVERNED_DISABLED`／`MISSING_GOVERNED_LINEAGE`**。

Gate 2 報表的判讀由 `ODP-SITESCORE-GATE2-REPORT-261227` 處理，本卡不改。

### 4.4 決策與 governance 如何接回原卡

**步驟 8：兩租戶各一筆已完成的決策**

在 `d4fe5181-da2c-5438-bd12-230036ea6f59` 與 `e34f2117-de4b-478c-82fd-13c4ef428d42` 各經下列 **8a 首份報告前置流程**取得本租戶保留報告後，才走既有正式送審與決定入口（底層共用 `modules/opsboard/application/network_reviews.py` 的 `NetworkReviewService` 與 `network_review_submission.py`）；不可直接寫入資料庫湊數。

**先後順序：哪些要先備妥，哪些要等前一步產生**

兩租戶目前都沒有決策，而決策 ID 由送審動作產生。步驟 9 的 ID 因此不能當成步驟 8 的前提。**每個階段缺任何一項就停在該階段。不可預填尚未產生的 ID，也不可因為 ID 還沒產生就略過授權。**

| 階段 | 何時 | 必須具備 | 此時還不存在，不可預填 |
| --- | --- | --- | --- |
| A. 首次業務寫入前 | 8a 送出晉升審查之前 | 步驟 1–7 完成；具名業務授權（寫明租戶、動作、人員、Intake／候選／listing 範圍）；各步驟的現有登入者與獨立決定者；**兩種讀回資格都已備妥**：原生決策讀回者，以及每租戶至少一位 `sources` 讀回者。**每一位都要逐人核對**角色權限、分類、租戶、**`operator_console` 與 `sitescore` 兩個模組**、日後候選與 listing 的範圍，條件見下方「`sources` 讀回者逐人核對」。決策尚未產生，此時只核對資格，不能要求先讀到決策；**寫入前可驗的准入條件**：現有授權、Intake、listing、來源政策與**預期快照**（8a 第 1–3 項）。對應下方清單的 8a、步驟 8 與 `sources` 讀回資格各列 | **候選與其 `dataset_snapshot_id`**、保留報告、決策 ID、決策版本、來源期間，以及引用它們的 `approval_ref` |
| B. 步驟 8 進行中，兩租戶各自依序 | 8a 完成後 | 上一動作的實際回應與授權讀回：**晉升核准才建立候選**（`promotion.py:568, 722–749`），並在同一請求內由 `enqueue` 核對候選實際的 `dataset_snapshot_id` 與另兩個快照三方一致（8a），產生 `candidate_site_id` 與 `site_score_job_id`；工作成功後才有報告 ID／版本；**送審才產生決策 ID 與該決策的核准 ID**（`network_review_submission.py:254–260, 294–298` 呼叫 `shared/workflow/sitescore.py:487–506` 的 `open_decision`）；決定後才有終態版本（≥ 3） | 另一租戶的決策 ID；步驟 9 的 scope |
| C. 步驟 9 啟動 runner 前 | 兩租戶都已讀回 `APPROVED` 或 `REJECTED` | 依序：(1) 由階段 A 備妥的人在各自租戶讀 `sources`，該決策須**恰好一筆**（受限讀回人只證明這一筆讀得到；全租戶匯出與跨租戶檢查仍由步驟 9 的 `exporter`／`foreign_exporter` 執行）；(2) `sources` 的 `decision_version` 須等於原生決策讀回的 `version`；(3) 記下 `period_start`、`period_end`；(4) 用這些實際值綁定四組 ID、`expectedDecisionVersion` 與涵蓋期間的 `dateFrom`／`dateTo`；(5) 重新確認兩筆 governance 待核准項目；(6) **最後**才由具名核准人簽 `approval_ref` 與整份 scope 的 `authorized_by`／`authorization_ref`。對應下方清單的步驟 9 列 | — |

- 步驟 9 的兩個 `approval_id` 是 governance 清單上**另外的**待核准項目，與步驟 8 送審產生的核准 ID 無關。它們可能更早就存在，但狀態會變，所以要在階段 C 重新確認。
- **`sources` 讀回資格屬階段 A，缺了就不能開始步驟 8**；否則兩租戶寫入後可能沒有人能讀出版本與期間。它可以由步驟 9 的 `exporter`／`foreign_exporter` 兼任；反過來不行：匯出人另須是步驟 9 指定的兩組角色之一、具全租戶範圍與更高分類，階段 A 合格的讀回人不一定符合。步驟 9 其餘的治理人員與更高分類（`ledger` 要求的 `HIGHLY_RESTRICTED`）可以晚一點備妥，不擋步驟 8，但不得啟動 runner。
- **原生決策與 `sources` 是兩個來源，不能互相代替**：`GET /api/v1/sitescore/decisions/{id}` 只有決策自己的 `version`，沒有來源期間，讀得到也不代表有匯出權；`sources` 才有 `decision_version`、`period_start`、`period_end` 與 `source_digest`（`evidence_general_preview.py:63–67`）。
- `sources` 只列已決定且呼叫者有權看到的決策（`:50–62`）。查不到時可能是尚未決定，或讀回人的模組或範圍不足；後者**不會報錯，只會少列**，所以不能當成決策不存在。
- **階段 A 的「候選範圍」指的是授權要涵蓋該 listing 日後產生的候選**（租戶、品牌、區域、責任區、heat zone、模組與分類等既有範圍欄位），不是候選 ID。ID 在晉升核准後才有；拿到後，送審、決定與原生讀回人員先用各自既有的 GET 確認讀得到這一筆；`sources` 讀回者在決定前查不到任何內容，只能核對其授權欄位：模組允許 `operator_console` 與 `sitescore`（或原本就沒有模組限制），範圍涵蓋這個候選與 listing。不涵蓋就停止並交回授權負責人，不改用別的候選。
- scope 綁定部署的 `release_sha` 與 `manifest_digest`。步驟 8 之後若重新部署，已完成的決策要在新版重新讀回，scope 也要重新核准。

**共用兩租戶前置清單（8a、步驟 8／9 及 §5 共用；不是新准入入口）**

原卡須分別為上述兩租戶保存「具名現有登入者／角色、租戶、模組、分類、Intake／候選及連結 listing 範圍、授權證據與讀回責任人」；依上表**分階段**逐列確認：8a、步驟 8 與 `sources` 讀回資格的各列在階段 A 完成，步驟 9 那一列在階段 C 完成。沒有授權的人不得為了探路先寫再找讀回者，也不得擴權、代簽或用 fixture 證成可用。

| 既有步驟／入口 → 依賴與 owner | 每租戶啟動前須備妥的授權／綁定 | 讀回與界線 |
| --- | --- | --- |
| 8a retained Assisted Intake UI／`listings.py` 晉升查詢、請求、獨立 review、job receipt → `authorize_intake_action`、既有 Promotion／Intake job owner、**`validate_score_admission`**（Intake runbook 責任表） | 本租戶可讀／promote 的 READY Intake、listing／候選及來源；**現行 retained UI 的請求人與獨立 reviewer 兩名不同人員皆須具備已驗證的 `expansion-manager` persona（由 `site_reviewer` 或 `executive` 映射；單獨 `expansion_user` 僅映射 `expansion-staff`，不可藉 `X-Operator-Role` 擴權，`security/dependencies.py:702–710, :761–792`、`intakePermissions.ts:32–44`、`AssistedIntakeSection.tsx:948–949, :1092–1104`、`PromotionReviewPanel.tsx:592–594`）與各自後端 Intake／listing／candidate 權限**；後端可接受角色不能直接證成 UI 可用。**`READY` 無決議或 `REJECTED` 才可由現行 UI 重提；`FAILED` 無 UI 表單，須交已授權既有 owner（缺入口即停）。** 正式寫入前另須由既有 owner 核對 `validate_score_admission`（`intake_score_delivery.py:348–388`、`intake_score_admission.py:93–205`）中**寫入前可驗**的來源政策／效期、同租戶預期 snapshot（`purge_after` 為 `NULL` 或 snapshot `legal_hold` 為真時不檢查保留期限）、`MANUAL_ENTRY` 例外與 production parser release／run／schema 條件；候選實際的 `dataset_snapshot_id` 此時還不存在，由核准後的 `enqueue` 核對，見 8a。**原生詳情未接同一 Promotion UI／caller digest，無已授權原生接回證據時是缺件，見 8a** | job receipt 只證狀態；同租戶 `COMPLETED` 與四組 ID 依 8a 核對，不能當報告身分；API 按實際 ownership 分派不代表 UI 等價；`READY`／一般來源授權／UI digest 皆不能保證 `enqueue` 通過 `validate_score_admission`；**`SCORE_QUEUED` 也不證明模型准入**，正式模型由 worker 領取後才讀取、綁定及重驗（8a） |
| 8a `GET /operator/network-scoring/candidates/{id}/execution-context` → `operator.py` 的 `require_operator_permission("sitescore", VIEW)` → `SiteScoreExecutionService.context` → `ScoreExecutionJobRepository.execution_context` | **`operator_console` 模組、至少 `CONFIDENTIAL`、`sitescore:VIEW`、已驗證 UUID 登入 subject、本租戶原 Intake／候選實際範圍**同時成立；只有 `sitescore` 模組範圍不足以通過 Operator guard | 對回同一租戶、候選、original／predecessor job 及唯一報告 ID／version；GET 不建立評分工作，**既有 allow／deny 授權稽核照常**，不承諾無任何資料寫入 |
| 8a 原生 `GET /sitescore/reports/{candidate_id}` → `require_retained_read_binding`、`require_permission(sitescore, VIEW)` → retained candidate 授權 owner | 本租戶 **`sitescore` 模組、`sitescore:VIEW`、`CONFIDENTIAL`、候選及連結 listing 範圍**；可由上述雙模組登入者，或另一位本租戶已授權讀回者完成 | `versions` 唯一 ID／version 對回原始工作；不可借異租戶登入或未證授權的 run 入口補 lineage |
| 步驟 8 Network UI `submission-context`／`submit`、`decision-context`／`decision`、清單 GET → Operator guard → `NetworkReviewSubmissionOwner`／`NetworkReviewService` | **`operator_console` 模組、`CONFIDENTIAL`、同租戶候選＋listing 範圍**；**`submission-context` GET 與 `submit` POST 均須 `sitescore:EXECUTE`**；`decision-context`／清單 GET 才是 `sitescore:VIEW`，獨立決定須 `sitescore:APPROVE`；兩人 SoD、actor／tenant、版本、冪等與報告 CAS 依下文 | 首份流程只能走下文的原始報告 pin 檢查＋完整 target CAS；並在寫入前預備下一列原生終態讀回責任人 |
| 步驟 8 原生 decisions GET／reports GET（亦為 Network UI 寫入後的必要終態讀回）→ `sitescore.py` → `read_native_review`／retained candidate owner | **`sitescore` 模組、`sitescore:VIEW`、`CONFIDENTIAL`、本租戶候選＋listing 範圍**。寫入前指定同一位經 `operator_console`＋`sitescore` 雙模組核准的登入者，**或另一位本租戶已授權原生讀回者** | 確認 decision、候選、保留 report、終態與版本；**operator_console-only 的寫入成功不證明原生讀回可用**，原 unrestricted fixture 正例也不證明這一點 |
| 步驟 8 一般原生 decisions POST／decision → `sitescore.py` → 同一送審／決定 owner | `sitescore` 模組、`CONFIDENTIAL`、候選＋listing、EXECUTE／APPROVE、SoD 與下文 actor／版本／冪等條件 | 一般原生 POST 以 report 查候選後另取最新 context，**不向呼叫者承諾 8a 的原始報告 pin**；首份流程不得用它代替 bound submit |
| `sources` 讀回資格（階段 A 備妥、階段 C 使用）→ `GET /api/v1/audit/evidence/sources` → `GeneralSiteScoreEvidencePreview.sources` → 逐筆 `resolve_source` → `authorize_native_report_candidate` → `NetworkReviewSubmissionOwner._candidate(module="sitescore")` | 每租戶至少一位現有登入者，**每一位**都要同時具備：`audit:EXPORT`、`operator_console:VIEW`、`sitescore:VIEW`；**模組範圍同時允許 `operator_console` 與 `sitescore`，或原本就沒有模組限制**；至少 `CONFIDENTIAL`；本租戶；日後候選與其 listing 的範圍。`sitescore:VIEW` 是角色權限，不會帶來 `sitescore` 模組範圍。三項權限看**這個人所有角色的聯集**，沒有指定唯一組合；哪些組合合格見下方「`sources` 讀回者逐人核對」。缺任何一項就停在階段 A，交回授權負責人，不在本卡擴權 | 階段 A 只核對資格。階段 C 才讀出唯一來源、`decision_version`、`period_start`、`period_end`。原生決策 GET 成功不能證明具備這項資格 |
| 步驟 9 snapshot／sources／exports／ledger／evidence-packages 與治理決定／匯出 → 原 runner、`GovernanceService` 及稽核 evidence owner | **階段 C 才適用**，不是步驟 8 的前提（`sources` 讀回資格除外，見上一列）。兩筆終態讀回與 `sources` 核對後，原卡先證明**主 pending 實際可由治理決定入口處理**、**另一租戶 pending 存在**，再綁四組 ID、版本、時窗與具名核准；primary 的 `intervention:APPROVE`、兩租戶匯出人的角色組合、HIGHLY_RESTRICTED／全租戶範圍及四帳號 SoD 依本節步驟 9 | 人工／受控查證必須先於 runner；`writes_armed` 前僅保證已實作 preflight 拒絕時不送寫入請求；其後的請求與判讀見「正式呼叫對照表」第 6 至 9 列，不保證所有缺件零請求 |

**`sources` 讀回者逐人核對**

檢查有兩層，只過外層不夠：外層決定能不能呼叫（`evidence_general_preview.py:31–39`），內層對每一筆決策再驗一次（`sitescore_evidence.py:174, 218–224` → `network_reviews.py:505–507` → `network_review_submission.py:48–76`）。內層不通過時該筆會被略過，端點仍回成功。

**先看角色權限的聯集**（`shared/auth/rbac.py` 的 `permissions_for`；沒有任何單一角色湊得齊三項）：

| 需要的權限 | 具備的角色 |
| --- | --- |
| `audit:EXPORT` | `auditor`、`compliance_officer` |
| `sitescore:VIEW` | `expansion_user`、`site_reviewer`、`executive` |
| `operator_console:VIEW` | 上面三個 `sitescore:VIEW` 角色都有；`auditor` 也有，`compliance_officer` 沒有 |

所以兩個角色就合格的組合有六種：第一列任選一個，加上第二列任選一個。`auditor`＋`expansion_user` 就是合格的例子，不是只有搭配 `site_reviewer` 才行。`auditor`＋`operator_viewer` 或 `auditor`＋`operations_manager` 缺 `sitescore:VIEW`，不合格。

角色合格只是第一步。**這是既有權限的核對，不是要求替人加角色**；也不改變步驟 9 對匯出人的指定。

**再逐項核對模組與範圍**。以既有隔離案例的兩筆已決定決策，在兩租戶各試一次，結果相同。未註明的欄位都符合條件：

| 讀回人 | `sources` 結果 | 能否列為階段 A 已備妥 |
| --- | --- | --- |
| 上述六種角色組合，`operator_console` 與 `sitescore` 兩個模組都有 | 各 1 筆 | 可以 |
| `auditor`＋`expansion_user`，沒有模組限制 | 1 筆 | 可以 |
| 同上，只有 `operator_console` 模組 | **0 筆，不報錯** | **不可以** |
| 同上，只有 `sitescore` 模組 | 外層拒絕 | 不可以 |
| 同上，雙模組，但品牌、區域、門市、責任區或 heat zone 任一範圍不涵蓋該候選或 listing | **0 筆，不報錯** | 不可以 |
| 同上，分類只有 `INTERNAL` | 外層拒絕 | 不可以 |
| 同上，屬於另一個租戶 | 拒絕 | 不可以 |
| 只有 `auditor` 或只有 `compliance_officer` | 外層拒絕 | 不可以 |

所有 `/operator`、`/sitescore` 路徑前綴均為 `/api/v1`。這份清單是現行入口的交接核對，不授予任何角色或資料存取權。目前兩租戶逐列人員／範圍與實證仍缺，先交回原卡及 Supervisor，不執行下列業務操作。

**8a. 缺首份保留報告時，交回原卡與 Supervisor 指派並授權（本卡未執行）：**

- 先完成步驟 1–7；缺已核准的模型、來源、listing 範圍（須涵蓋日後產生的候選）或人員授權時停止。沿 Intake runbook 的現行責任表使用既有 `listings.py` → `PromotionService` → `IntakeScoreJobRepository`，不得另建候選、matcher、repository 或評分入口，也不得為此恢復／切換原生與 operator 路徑。現行路由依實際 SQL／retained ownership 分派，保留來源、租戶、版本、cutover 與 scope 檢查。
- **先區分 retained 與 native UI**：`AssistedIntakeSection.tsx` 的 `gateSnapshots`／`PromotionReviewPanel` 是 **retained Assisted Intake** 的晉升交接，不是原生 `CanonicalIntakeCasePicker` 的 caller digest 來源。原生 picker 雖共用 `IntakeProcessingDetail` 外殼，現行只傳 canonical detail／identity decision 等，未接同一 promotion props、gateSnapshots 或請求 callback。`listings.py` 晉升 API 會按實際 SQL／retained ownership 分派至原 owner；這不證明原生 UI 已接通。**原生 READY 若沒有既有已授權的晉升 UI／caller digest 與同版讀回證據，列缺件交回既有 Intake owner／原卡，不送請求**；不得借 retained payload、由人重造 hash、另建入口或 fallback。下面的 UI digest 操作只適用於已授權且尚可使用的 retained 路徑，cutover 後若該路徑被拒也必須停止。
- **送晉升審查（retained 路徑）**：**現行 retained UI 權限嚴格高於後端單一 `promote` 角色集合**——依 `apps/web/features/operator/network/intake/intakePermissions.ts:32–44`、`AssistedIntakeSection.tsx:948–949, :1092–1104` 與 `PromotionReviewPanel.tsx:592–594`，`canPerform("promote", activeRoleId)` 只放行已驗證的 **`expansion-manager` persona**，且同一 `canPromote` 同時控制送審表單與獨立 review 表單；再依 `apps/api/oday_api/security/dependencies.py:702–710, :761–792`，單獨 `expansion_user` 只映射 `expansion-staff`，且 caller 控制的 `X-Operator-Role` 不可擴權（`expansion-manager` 須來自已驗證的 `site_reviewer` 或 `executive` 平台角色）。因此**兩租戶必須各指派兩名不同的人，兩人皆須具備已驗證的 `expansion-manager` persona 及各自後端 Intake／listing／candidate 授權**；後端可接受的角色（如單獨 `expansion_user`）不能直接證成 UI 可用，缺任一零件即退回既有 owner／原卡並停止。從現行 retained Assisted Intake UI 本租戶已授權、已完成必填與配對門檻之 `READY` Intake（**且目前無決議或僅 `status == "REJECTED"`；`FAILED` 不開啟表單，見下文**）讀取目前版本與 gate。`gate_snapshot_sha256` 沿 `apps/web/features/operator/network/intake/AssistedIntakeSection.tsx:415–440` 的 `gateSnapshots`／`promotionGateHash` 取得：對畫面所讀同一版本依序組成 `{intakeId, version, stage, policy, matchOutcome}`（無配對結果時 `matchOutcome=null`），以該 UI 的 `JSON.stringify`／UTF-8／SHA-256 產生小寫 hex，經 `IntakeProcessingDetail` 傳至 `PromotionReviewPanel`，由既有 `onRequestPromotion` 送出。不可自行假造 digest、改用另一組 gate 欄位或沿用舊版本 hash；版本／gate 變動須重讀正式 UI。呼叫 `POST /api/v1/intakes/{intake_id}/promotion-requests`（`apps/api/oday_api/main.py:2479–2491` 經 `mount_versioned` 直接掛載無 `/listings` 前綴的 Assisted Intake router，`apps/api/app/routes/listings.py:1793–1812`，路線 `:3821, :4008, :4191, :4248, :5590`，對齊 `packages/openapi-client/src/index.ts:1721–1775, 1800–1803` 與 `tests/contract/test_assisted_listing_promotion_api.py`），帶 `Idempotency-Key`（16–128 個合法字元）、`If-Match: W/"<intake version>"`、`target_format_code`、`reason`（3–4000 字，**且必須去空白非空**；retained 與 native 兩個 ownership 分支都將 `body.reason` 傳入 `modules/listing/application/intake_authorization.py:611–616`，純空白回 `422 RISK_ACKNOWLEDGEMENT_REQUIRED`）、64 位小寫 hex `gate_snapshot_sha256` 及 `risk_acknowledged=true`。Header 不選擇身分，仍以已驗證登入 principal／租戶為準。**retained owner 不重新評估 native hard-rule policy**：`promotion.py:312–321, 909–921` 驗證已保存的 hard-rule verdict 與目前 listing 必填欄位；`:366–385` 原樣保存 UI caller digest，不把它當核准或聲稱 server 重算同一 UI hash。重新評估 native hard-rule policy、建立 server gate snapshot 是 `:284–301` 的 native 分支，不可外推到 retained。**HTTP `202` 不表示一定是 `PENDING_REVIEW`**：`PromotionService.request_promotion`（`:323–332`）可回傳同 Intake 的既有非 `REJECTED`／`FAILED` 決議，路由仍以 `202` 回 `PromotionDecisionReceipt`（`listings.py:4135–4188`）。保留 receipt 的實際決議 ID／Intake／listing、status、version／ETag、proposer、candidate／job ID，依下一項授權 GET 分流；不得因 202 重送或直接 review。
- **讀回晉升／獨立決定（僅在該 ownership 的已授權前置接回成立後）**：以本租戶同一授權 Intake 的 `view` 身分呼叫 `GET /api/v1/intakes/{intake_id}/promotion-decision` 及 receipt 指定的 `GET /api/v1/promotion-decisions/{promotion_decision_id}`。兩個 GET 都經既有租戶／Intake scope 授權，不能用 caller Header 指定租戶或借跨租戶 404 推斷身分。`PromotionDecisionReceipt` **沒有 tenant_id 欄**；租戶由已驗證 principal、授權目標 Intake／listing 及 owner 核對證明，不虛構回應欄位。三份回應先比對穩定的 **promotion_decision_id、intake_id、listing_id、proposer_subject_id 與授權歸屬**。POST 同鍵重播可保留歷史 receipt（`listings.py:4174–4188`），其 status／version／ETag、candidate／job ID 不必等於現在；**原樣保留舊收據與版本，不覆寫也不當作目前狀態**。只以兩個授權 GET **一致的最新 status、version／ETag 及 candidate_site_id／site_score_job_id** 分流。GET 結果尚未對齊時先停止本次動作，重新授權讀回至同版再判定；決議 ID 已換、穩定 ID／歸屬不符、缺件或未知即停並交原 owner，不拼接不同版或以新決議替代 receipt 指向的舊決議。只有實際 **`PENDING_REVIEW`** 才由**另一名不同的人**呼叫 `POST /api/v1/promotion-decisions/{promotion_decision_id}/actions/review`；**若經 retained UI 操作，該 reviewer 同樣須具備已驗證的 `expansion-manager` persona（不可為單獨 `expansion_user`）與對應後端 Intake／listing／candidate 權限**，帶新操作的 `Idempotency-Key`、目前 promotion 的 `If-Match`、`decision="APPROVE"`、`reason`（3–4000 字，且不可全空白；`ReviewDecisionRequest` 的長度檢查與兩個 owner 分支的 `.strip()` 檢查均須通過，`intake_authorization.py:611–616` 純空白回 `422`）與 `risk_acknowledged=true`。必須通過 SoD、租戶、目前 gate／來源與版本檢查；原生分支沿既有 Graph UoW，retained 分支沿原交易／cutover guard，不能指定另一 owner 規避拒絕。
  - **`SCORE_QUEUED`**：接回該既有決議的 `site_score_job_id`／candidate，按下文原始工作讀回等待終態；不再送 promotion 或 review。
  - **`COMPLETED`**：直接接回同一決議、原始 job／唯一保留報告及 lineage 讀回；狀態本身不是 report 身分或業務決策完成證明。
  - **`REJECTED` vs `FAILED`**：兩者皆須保留原決議、歷史 receipt 及最新 GET 版本；`PromotionDecisionReceipt`（`listings.py:621–637`）**沒有公開拒絕／失敗原因欄位**，須交既有已授權 Intake／promotion owner 或綁同一決議的授權稽核證據取得原因，不能宣稱從上述 GET 取得；沒有便明列缺證並停止。`PromotionService.request_promotion`（`:323–332`）雖將兩者皆視為可提出新嘗試的終態，但現行 **`PromotionReviewPanel.tsx:343–349, :592`（`requestOpen = record.stage === "READY" && (!promotion || status === "REJECTED")`）只有 `READY` 且無決議或 `status == "REJECTED"` 才顯示表單**：
    - **`REJECTED`**：修正 Intake 後，可於 retained UI 以**新冪等鍵、新一次獨立審查**提出新嘗試（仍須通過全部現行授權／gate／版本、duplicate-candidate 與下方 `validate_score_admission` 檢查，不自動重送）。
    - **`FAILED`**：**不可走同一 retained UI callback，也不得自行借造 digest 重提**；須交回已授權的既有 Intake／promotion owner 處理，沒有等效已授權入口即停止。
    - **`SCORE_FAILED`**：不屬上述重提例外，接原始 job 的既有失敗／重試契約（授權、版本／attempt、fence 與目前模型准入），不得另開晉升湊報告。其他中間態或不確定回應先交原 owner 查證，無已授權既有復原入口便停，不自行 enqueue／重送 review。
- **原始評分工作與 `validate_score_admission` 准入前置（不是補原生 UI 缺件的捷徑）**：**`READY`、一般來源授權與 retained UI digest 皆不能證明 `enqueue` 會成功。** 核准由 `PromotionService` 建立／綁定候選，呼叫 `modules/listing/application/intake_score_delivery.py:IntakeScoreJobRepository.enqueue`（`:348–388, :408–431`），保存 `intake_id`、`promotion_decision_id`、`candidate_site_id` 與 `site_score_job_id`；`enqueue` 在保留工作前對 **retained 與 native 兩條路徑均呼叫 `validate_score_admission`**（`modules/listing/application/intake_score_admission.py:93–205`），並核對 parent、來源、目前輸入與 decision context。**`enqueue` 不讀取也不核對正式模型**；模型准入到 worker 領取工作後才發生（見下方「worker 執行後的重驗與模型准入」）。**首次送晉升前，既有 owner 必須先從既有授權證據核對第 1–3 項（缺任一項即列缺件並停止，不得試寫或新增入口）；第 4 項要等核准建立候選後才存在，不是送出前的條件。`enqueue` 的原重驗全部保留**：
  1. **同版來源政策與效期（`intake.source_registry`）**：`source_id` 與 listing 一致、`source_policy_version == policy.version`、`kill_switch=false`、`production_enabled=true`、`retrieval_mode` 屬 `{"APPROVED_RETRIEVAL", "ASSISTED_ENTRY_ONLY"}` 且等於 `intake.policy_state`，具備非空 `legal_approval_ref` 與 `license_approval_ref`，且 `review_expires_at > now`（未過期）。
  2. **同租戶預期 snapshot 與 parent 綁定（`intake.source_snapshots`、`intake.intakes`）**：`intake.source_snapshot_id == listing.snapshot_id`，這個值就是**預期快照**，連同 listing 版本一起記下；同租戶／同 Intake／同 source 的 snapshot 具 64 位小寫 hex `content_sha256`、`raw_object_uri`、`encryption_key_ref`、`media_type`、正整數 `version`、`captured_at` 與 `observed_at` 均不晚於 `now`、保留期限只在 **`purge_after` 非空且 snapshot 的 `legal_hold` 為假**時檢查，此時須 `purge_after > now`（`intake_score_admission.py:145–147`）。**`purge_after` 為 `NULL` 是合格值，不是缺件**；snapshot `legal_hold` 為真時，即使期限已過也不因期限拒絕。這兩種情況只免除期限檢查，上述綁定、來源政策效期及 parser 條件仍各自適用。若為 `native_sql`，`intake.intakes` 另須為未刪除、`processing_state == "READY"`、**intake 本身的** `legal_hold` 為假（與 snapshot 的 `legal_hold` 是不同欄位、效果相反：這裡為真即拒絕），並且 `source_id`／`source_policy_state`／`resolved_listing_id` 一致。
  3. **擷取方式、`MANUAL_ENTRY` 例外與 production parser release／run／schema**：
     - **`MANUAL_ENTRY` 例外**：不得攜帶任何 `parser_run_id`、`parser_release_id`、`parser_release_version`、`parser_input_schema_version`、`parser_output_schema_version`（任一非 `None` 即以 `SITESCORE_MANUAL_PARSER_BINDING_DENIED` 拒絕）。
     - **非手動擷取（`SERVER_RETRIEVAL`、`APPROVED_FEED`、`OPERATOR_UPLOAD`）**：其中 `SERVER_RETRIEVAL`／`APPROVED_FEED` 另須 `policy.retrieval_mode == "APPROVED_RETRIEVAL"`；並須綁定同 `source_id`、同正整數 `version`、`validation_status == "PRODUCTION"`、`deprecated_at IS NULL`、具 `artifact_uri`／64 位小寫 hex `artifact_sha256`／`released_by`／`released_at <= now` 的 `intake.parser_releases`（`input_schema_version`、`output_schema_version` 須與 Intake 一致），以及同租戶、`intake_id`／`source_snapshot_id`／`parser_release_id` 皆一致、`status == "SUCCEEDED"`、空 `validation_errors`、物件 `normalized_payload`、正整數 `version` 與 `completed_at <= now` 的 `intake.parser_runs`。
  4. **候選實際快照（核准後才核對）**：`PromotionService.review_promotion` 在 `APPROVE` 時才建立候選，並把 listing 當時的 snapshot 原值寫入 `candidate.dataset_snapshot_id`（`promotion.py:568, 593–607, 722–749`）。同一請求接著呼叫 `enqueue`（`:840`），由 `intake_score_admission.py:128–130` 核對 `intake.source_snapshot_id == listing.snapshot_id == candidate.dataset_snapshot_id`；不一致回 `SITESCORE_SOURCE_SNAPSHOT_BINDING_DENIED`，不會排入工作。worker 領取時再驗一次。
     - 核准後讀回：決議為 `SCORE_QUEUED` 或 `COMPLETED` 且有 `candidate_site_id`，表示排隊當下三方一致。決議與 `JobReceipt` 都沒有 snapshot 欄；若要另存實際值，由既有 owner 提供該候選的 `dataset_snapshot_id`，並須等於第 2 項的預期快照。
     - 核准請求被拒或回應不明：先用上述兩個授權 GET 讀回決議現況，再交原 owner，不重送核准。
  **worker 執行後的重驗與模型准入（`modules/sitescore/application/intake_score_worker.py:132–273`；沿既有 signed／fenced 工作，不新增入口）**：
  1. 領取時 `begin_attempt`（`intake_score_delivery.py:607–698`）重驗簽章、parent 狀態與指紋、目前輸入、重試政策及 decision context，並**再跑一次 `validate_score_admission`，結果須與排隊時保存的 `admission` 相同**。排隊後來源撤回、核准或期限到期，都在此拒絕。
  2. 接著才建立正式 `MlflowProductionModelRuntime`，以 `CurrentModelAdmissionPort.read` 讀取目前正式模型，由 `pin_model_admission` 綁在這次 attempt，再讀一次確認沒有變動（`:148–171`）。
  3. 推論後以 `verify_inference` 核對實際使用的模型，並再讀一次目前模型（`:202–205`）；發布時在模型 guard 內經 `check_publication` 再驗一次，才同交易保存報告與結果（`:263–277`）。
  任一步不符，工作依既有規則失敗或重試，該次不產生可用報告。
  **因此 `SCORE_QUEUED` 只證明排隊當下的來源、輸入、parent 與 decision context 合格，不證明模型已准入，也不是評分成功。** SiteScore 停用、沒有正式模型別名時仍可能排隊，但 worker 無法取得合格模型。不得由人直接呼叫 enqueue、偽造 token 或另起 worker。
- **同租戶終態與原始結果綁定（依序讀回，不可只取 latest）**：
  1. 沿 `GET /api/v1/jobs/{site_score_job_id}/receipt` 確認原始工作 `SUCCEEDED`，再讀同一晉升決議確認 `COMPLETED` 及上述四個 ID 一致。**`JobReceipt` 只有工作 ID／狀態、delivery state、checkpoint、attempt、version 與 correlation ID，不回傳 `result`；晉升決議也沒有 report ID／version。兩者均不能單獨證明報告身分。**
  2. 依共用前置清單，以本租戶已驗證的 **UUID 登入 subject**，同時具 **`operator_console` 模組範圍、至少 `CONFIDENTIAL`、`sitescore:VIEW` 及原 Intake／候選實際範圍**，呼叫既有唯讀 `GET /api/v1/operator/network-scoring/candidates/{candidate_site_id}/execution-context`（`network_scoring.py:248–253` → `SiteScoreExecutionService.context` → `ScoreExecutionJobRepository.execution_context`）。保存同次回應的 `tenantId`、`candidateSiteId`、`originalJobId`、`predecessorJobId`、`reportId`、`reportVersion` 與 `jobVersion`；租戶／候選須與原晉升一致，`originalJobId` 須等於原 `site_score_job_id`。此 GET 不會建立評分工作；Operator guard 的 allow／deny 授權稽核照常保留，不能稱為完全無寫入。
  3. **僅當 `predecessorJobId == originalJobId == site_score_job_id` 時**，該回應的 `reportId`／嚴格正整數 `reportVersion` 才是原始工作結果所指的報告。這不是由前端猜測：`score_delivery.py:_original`（70–82）會重驗唯一原始 Intake job、`SUCCEEDED`、promotion `COMPLETED` 與 acceptance；`_verify_result`（84–114）會從原始 job 的已保存 `result` 取出 `report_id`、`report_version`、`sitescore_run_id`、`prediction_run_id`、`model_version`、`model_lineage`，讀回同租戶 report／SiteScore run／prediction run 並核對候選、report ID／version、run → prediction 連結、模型版本、`model_lineage.model_id` 與非空 `artifact_sha256`，以及 prediction `succeeded`、特徵／預測時點與結果數值。原始 result 由 `intake_score_worker.py:251–261` 產生、`intake_score_delivery.py:765–778` 與成功狀態同交易保存；缺失／不符時既有 owner 拒絕，不以工作狀態代替這層檢查。
  4. 再依共用前置清單，以本租戶具 **`sitescore` 模組、`CONFIDENTIAL`、`sitescore:VIEW`、候選／listing 範圍**的已授權原生讀回身分呼叫 `GET /api/v1/sitescore/reports/{candidate_site_id}`。回應是 **`latest`、`versions`、`version_count`，不是 `history`**。從 `versions` 找出與步驟 3 **report ID 及 version 同時相等且唯一**的一筆，核對其 `candidate_site_id`，保存該不可變報告的 `sitescore_run_id`、`model_version`、`feature_snapshot_time`、`prediction_origin_time`、`source_snapshot_ids` 與同次 execution-context 回應。報告沒有頂層 `prediction_run_id`／`model_lineage`，execution-context 也不回傳這些原值；上述執行／預測及模型 lineage 連結是由既有 owner 對原始 result 重驗，**不可宣稱已從這兩個 GET 匯出逐欄原值**。若交付需要原值，須另附既有、已授權且綁同一原始 job 的 result 證據，按步驟 3 逐欄對照；目前此類證據仍缺。不得把未證明同租戶授權的 `/runs/...`／`/prediction-runs/...` 當成補件入口。
  5. **重評超前或證據不完整即停**：`_base`（116–134）可以將後續成功重評工作選為 predecessor。因此 `originalJobId` 正確但 `predecessorJobId` 不同時，回應的 report ID／version 是後續報告，不能拿來證成首份；須交回原卡取得既有已授權的原始 result 證據並對回 `versions`，沒有便停止。讀回期間若 `latest` 已不同於步驟 3 的原始報告、版本／候選／job 對不上、原報告缺失或重複、GET 被拒／失敗／未知，均停止本次送審並重新確認原始來源及後續報告的授權；不得改選 latest、拼接不同工作的 lineage、直接查庫補欄或補建報告。既有 Network UI 的送審 context 還會重新綁定當時 latest／版本；即使這次 GET 尚相同，也不能省略下文送出前兩組報告 pin 檢查及完整 target CAS。
- **不能代替首份報告的入口**：production wiring 的直接 `POST /api/v1/sitescore/score-jobs`／`POST /api/v1/sitescore/reports` 回 `503 SITESCORE_EXECUTION_CONTEXT_REQUIRED`；Network Scoring `execution-context`／`score` 經 `modules/sitescore/application/score_delivery.py:_original` 已要求原始 Intake job `SUCCEEDED`、promotion `COMPLETED` 及保留報告，只能接續既有成功報告。下列離線 SQLite 正例由 fixture 預建報告，**只驗後續送審／決定與來源讀回，不證明首份產生流程已實跑**。

目前兩租戶授權候選、獨立晉升人員、原始工作成功與首份報告證據均缺；由原母卡與 Supervisor 補齊，不以合成 fixture 替代。

**兩租戶人員與候選範圍前提（依上述共用清單，交回原卡與 Supervisor 補齊）：**

- 依 `modules/opsboard/application/network_review_submission.py:48–76` 與 `modules/opsboard/application/network_reviews.py:1133–1152`，送審與決定除登入身分與租戶外，還同時要求：(1) 權限等級至少 `CONFIDENTIAL`；(2) 選定入口的模組範圍（原生 API 須具 `sitescore`；Network UI 須具 `operator_console`）；(3) 同租戶候選與其連結的 `listing` **皆落在該人員的授權範圍內**；(4) 職責分離（SoD）：每租戶必須是兩位不同的合格人員（一位送審、一位獨立決定）；(5) **寫入前已指定**原生終態讀回者，具 `sitescore` 模組、VIEW、分類與候選＋listing 範圍，為雙模組登入者或另一位本租戶已授權者。原生送審的一般用途不保證首份報告 pin，8a 後一律走下述 bound Network UI。
- **目前缺口**：原卡對外租戶 `e34f2117` 僅列其他流程的待指派位置：`governance.foreign_exporter`（`sim-acc-foreign-exporter-01`，`auditor`＋`site_reviewer`，`HIGHLY_RESTRICTED`，見 `dev-prerequisites.md` §4.4 `:179`、`:208`）與 `operations.foreign_reader`（`sim-acc-foreign-ops-01`，`operations_manager`，`CONFIDENTIAL`，屬 `operations` 流程而非 SiteScore 步驟 8／8a，見 §4.4 `:175`、`:209`）。既有的 5 個 `platform_admin` 帳號禁止擔任業務位置，且上述兩位置不可共用同一帳號（§4.4 `:186, :191–195`）。**這些其他流程身分皆無法證成外租戶已備妥步驟 8／8a 所需的兩位合格 SiteScore 人員（送審、獨立決定與原生讀回）**，也未證成兩租戶各有授權範圍內的候選、`listing` 與保留報告。這部分交回原卡及 Supervisor／專案負責人指名與開通。

1. **原生 SiteScore API 正式入口（一般用途；非 8a 原始報告 pin 的等價送審分支）**（`apps/api/app/routes/sitescore.py`，前綴 `/api/v1/sitescore`，production wiring 掛載 `review_service_resolver`）
   - 送審 `POST /api/v1/sitescore/decisions`（權限 `sitescore:EXECUTE`，`expansion_user` 可送審）：
     - 登入身分與租戶核對（`sitescore.py:464–466`）：Header `If-Actor-Match` 與 body `expected_actor_subject_id` 皆須等於 `principal.subject_id`，body `expected_tenant_id` 須等於 `principal.tenant_id`；任一缺失或不符皆在寫入前回 `409 ACTOR_CONTEXT_CONFLICT`。
     - 冪等與送審欄位（`network_reviews.py:520–543`、`network_review_submission.py:214–226`）：必填 Header `Idempotency-Key`（缺回 `409 IDEMPOTENCY_KEY_REQUIRED`；同 key 不同 payload 回 `409 IDEMPOTENCY_PAYLOAD_CONFLICT`）；body 必填本租戶保留報告 `report_id`、非空 `created_by`、去空白非空 `submission_summary`（否則 `409 SUBMISSION_SUMMARY_REQUIRED`）、有效 `reviewer_group_id`（須屬 `shared.auth.rbac.ROLE_PERMISSIONS` 具 `sitescore:APPROVE` 之群組：`site_reviewer` 或 `executive`，否則 `409 SERVER_REVIEWER_GROUP_REQUIRED`）。
   - 決定 `POST /api/v1/sitescore/decisions/{decision_id}/decision`（權限 `sitescore:APPROVE`，`site_reviewer` 或 `executive` 可決定）：
     - 登入身分與租戶核對（`sitescore.py:502–504`）：Header `If-Actor-Match` 與 body `expected_actor_subject_id` 須等於 `principal.subject_id`，body `expected_tenant_id` 須等於 `principal.tenant_id`；缺失或不符回 `409 ACTOR_CONTEXT_CONFLICT`。
     - 必填 `body.actor`（`sitescore.py:61–67, 499–508`）：`DecisionPayload.actor` 為 `Field(min_length=1)`，缺失或空字串會回 `422`；但實際寫入稽核與決策歷史的作者仍以已驗證的 `principal.subject_id` 為準，不採用 `body.actor`。
     - 職責分離（`network_reviews.py:1078–1092`）：決策者必須不同於已驗證的送審人（`submitted_by`）與原建立者（`created_by`），否則回 `403 proposer cannot approve own submission`。
     - 理由、財務輸入與動作對應（`shared/workflow/sitescore.py:587–620`、`modules/sitescore/domain/scoring.py:400–416`）：body `action` 須為大寫 `DecisionAction` 值（`APPROVE`、`REJECT` 或 `REQUEST_REVISION`；小寫回 `422`）；`APPROVE` 與 `REJECT` 皆須去空白非空的 `body.reason`（否則 `409`）。`APPROVE` 對應 `network_action = "GO"`、`REJECT` 對應 `"REJECT"`；因此 `APPROVE` 除須開啟 `high_risk.sitescore.approve`（預設關閉，須雙人核准）外，保留報告的 `has_financial_result` 亦須為真——符合以下**任一**條件即可：(a) `economics_assessment` 具 `status == "available"`；或 (b) 具備完整舊版財務欄位（`buildout_capex`、`gross_margin_ratio` ≤ 1、`monthly_rent`）與有效 `payback_period`（`p10 <= p50 <= p90` 且 `p50 == payback_p50_months`）。兩者皆缺回 `409 GO requires the retained report's complete financial inputs and payback`。
     - 版本與保留報告（`network_reviews.py:1144–1161`）：body 必填嚴格正整數 `expected_version` 且須等於現行 `decision.version`（否則 `409 DECISION_VERSION_CONFLICT`）；該決策之不可變保留報告須為 `available`（否則 `409 IMMUTABLE_RETAINED_REPORT_REQUIRED`）。`APPROVED` 或 `REJECTED` 皆算完成。
   - 兩租戶各自終態讀回：依共用前置清單，在任何正式寫入前先指派具本租戶 `sitescore` 模組、VIEW、`CONFIDENTIAL` 及候選／listing 範圍之原生讀回者；各以該登入身分呼叫 `GET /api/v1/sitescore/decisions/{decision_id}`（`sitescore.py:559–572`），確認 `decision_status` 為 `APPROVED` 或 `REJECTED`、記錄實際正整數 `version`（階段 C 用來比對 `sources` 的 `decision_version`；本回應沒有來源期間；正式來源要求 `version >= 3` 且含完整轉移歷史），並確認跨租戶不可讀（回 `404`）。

2. **Network UI 正式入口**（直接操作現行正式 Network UI，或其對應 API `apps/api/app/routes/operator_modules/network_reviews.py:69–106, 150–225`、`modules/opsboard/application/network_reviews.py:563–595, 1190–1257`，前綴 `/api/v1/operator/network-reviews`，同一 `NetworkReviewService` owner；兩個寫入 body 皆為 `extra="forbid"`）：
   - **送審（含 8a 原始報告 pin）**：依共用清單，先確認登入者具 `sitescore:EXECUTE`（不只 VIEW；GET 與 POST 共用 submit guard），再呼叫 `GET /api/v1/operator/network-reviews/candidates/{candidate_id}/submission-context`。**在送出前**確認 `canSubmit=true`，並將 target 的 `expectedReportId`／`expectedReportVersion` 與 `expectedLatestReportId`／`expectedLatestReportVersion` **兩組都對回 8a 唯一綁定的原始 report ID／version**；任一不同、空缺、已有 pending 或競爭即停，不改選最新報告。沿現有 Network UI（`ReviewSubmissionDialog.tsx` 同時顯示凍結與最新兩組身分）或其 bound API，將**同次完整 target 原樣**送入 `POST /api/v1/operator/network-reviews/candidates/{candidate_id}/submit`。owner 在 report／candidate guard 內重新比對整個 target；若讀回後又重評，既有 CAS 回 `SUBMISSION_CONTEXT_CONFLICT`，停止並交回原卡，不自動以新 context 重送：
     - 必填 Header：`If-Actor-Match`（須等於 `principal.subject_id`，否則 `409 ACTOR_CONTEXT_CONFLICT`）、`Idempotency-Key`。
     - 必填 body 欄位（取自 `submission-context` `target` 與呼叫者身分）：`expectedReportId`、`expectedReportVersion`（嚴格正整數）、`expectedLatestReportId`、`expectedLatestReportVersion`（嚴格正整數）、`decisionId`（可為 `null`）、`expectedDecisionVersion`（可為 `null` 或嚴格正整數）、`expectedCandidateReviewId`（可為 `null`）、`expectedCandidateState`、`expectedCandidateDigest`（64 位小寫 hex）、`submissionSummary`（去空白非空）、`reviewerGroupId`（`site_reviewer` 或 `executive`）、`expectedActorSubjectId`、`expectedTenantId`。
   - **決定**：由另一位具 `sitescore:APPROVE` 角色之決策者先呼叫 `GET /api/v1/operator/network-reviews/{review_id}/decision-context?candidateId=<candidate_id>`（確認 `canDecide == true`），再呼叫 `POST /api/v1/operator/network-reviews/{review_id}/decision`：
     - 必填 Header（`apps/api/app/routes/operator_modules/network_reviews.py:171–178`）：`If-Match: W/"<expectedDecisionVersion>"`、`If-Actor-Match`、`Idempotency-Key`。三者任一缺失或空字串，或 **`Idempotency-Key` 為純空白**，回 `428 DECISION_PRECONDITIONS_REQUIRED`；`If-Match`（含純空白）與版本不符回 `409 DECISION_VERSION_CONFLICT`；`If-Actor-Match`（含純空白）與 `principal.subject_id` 不符回 `409 ACTOR_CONTEXT_CONFLICT`。
     - 必填 body 欄位（取自 `decision-context` `target` 與呼叫者身分）：`decision`（`GO`／`WAIT`／`RETURN`／`REJECT`；供步驟 8／9 終態使用者為 `GO`／`WAIT` → `APPROVED` 或 `REJECT` → `REJECTED`，`RETURN` 會退回 `DRAFT`）、`reason`（去空白至少 10 字，否則 `422`）、`expectedCandidateId`、`expectedCandidateDigest`（`^[0-9a-f]{64}$`）、`expectedDecisionVersion`（嚴格正整數）、`expectedReportId`、`expectedReportVersion`（嚴格正整數）、`expectedApprovalId`、`expectedActorSubjectId`、`expectedTenantId`（`target` 任一不符回 `409 DECISION_CONTEXT_CONFLICT`；租戶不符回 `409 TENANT_CONTEXT_CONFLICT`）。
     - 依動作必填條件（`modules/opsboard/application/network_reviews.py:1190–1257`）：`WAIT` 必填非空 `conditions`（否則 `422`）；`RETURN` 必填非空字串清單 `requiredData`（否則 `422`）；覆寫系統建議時 `overrideAck` 必須為 `true`（否則 `422`）；`GO` 另須開啟 `high_risk.sitescore.approve` 且保留報告 `has_financial_result` 為真（`economics_assessment` 為 `available` 或具備完整舊版財務欄位與回收期，`scoring.py:400–416`）。
   - **兩租戶終態讀回**：**寫入前**先依共用清單指定具兩端授權的同一位雙模組登入者，或本租戶另一位已授權原生讀回者；`GET /sitescore/decisions/{id}` 另要求 `sitescore` 模組、`sitescore:VIEW`、`CONFIDENTIAL` 與候選／listing 授權，**只有 operator_console 的正例不能推定通過**。各以相應本租戶登入身分呼叫 `GET /api/v1/operator/network-reviews` 與 `GET /api/v1/sitescore/decisions/{decision_id}`（跨租戶 `404`），確認終態並記錄實際正整數 `version`（≥ 3 且具完整轉移歷史）。

**步驟 9：scope 必須先核准再執行（階段 C）。** 下表兩個 `evidence_decision_id` 取自步驟 8 兩筆終態讀回；決策版本與來源期間取自階段 C 各租戶的 `sources`，且版本須與原生決策讀回的 `version` 相同。這些值都不能提前填寫；兩個 `approval_id` 取自當時的 governance 待核准清單。使用原卡既有的 `odp.live-business-journey-scope`（`schema_version` 2）。值都填妥後，由具名的人核准並填入 `authorized_by` 與 `authorization_ref`，並綁定這次部署的 `release_sha` 與 `manifest_digest`；換版就要重新核准。`journeys.governance` 需要：

| 欄位 | 內容 | 現況 |
| --- | --- | --- |
| `tenant_id`／`foreign_tenant_id` | `d4fe5181-da2c-5438-bd12-230036ea6f59`／`e34f2117-de4b-478c-82fd-13c4ef428d42` | 已知 |
| `records.evidence_decision_id` | 主租戶步驟 8 **已完成**的決策 ID（送審時產生，終態讀回後才填） | 缺，尚未產生 |
| `foreign_records.evidence_decision_id` | 另一租戶步驟 8 **已完成**的決策 ID，不可與主租戶相同（同上） | 缺，尚未產生 |
| `records.approval_id` | 主租戶 governance 清單中狀態為 `pending`、**且可由 `POST /api/v1/operator/governance/decisions` 決定**的核准 ID（不可用步驟 8 的決策 ID 代替；清單可能含其他模組持有的 canonical 投影，通過 runner 的 `pending` 讀回後，仍會被既有入口以 `GovernanceConflict` 拒絕，見 `live_business_journeys.py:1510–1517, 1562`、`modules/opsboard/application/governance.py:1012–1019, 1062–1069`） | 缺 |
| `foreign_records.approval_id` | 另一租戶的待核准 ID，不可與主租戶相同；用來驗證跨租戶會被拒絕。程式不會證明它存在，須附該租戶自己的讀取結果 | 缺 |
| `approval_ref` | 具名業務核准的紀錄編號，**四個 ID、版本與期間都有實際值，且兩租戶 `sources` 都已核對後才簽**，須明確確認涵蓋上述四個 ID（特別是主租戶同一筆可由 `POST /api/v1/operator/governance/decisions` 決定的待核准項目）與下列動作 | 缺 |
| `actors`、`account_ids` | `primary`、`exporter`、`foreign_exporter`、`denied` 各一個不同帳號。`primary` 須具 `intervention:APPROVE`（`live_business_journeys.py:1516`）；依 `shared/auth/rbac.py:134–138, 172–179`，`operations_manager` 具備此權限，**單一 `executive` 沒有此權限** | 缺，見原卡 `dev-prerequisites.md` 4.4 |
| `writes.decision` | `action` 為 `approve`、`return` 或 `reject`；`body.action` **必須等於 `writes.decision.action`**（`live_business_journeys.py:6233–6252`）；`body.reason` 必填且為去頭尾空白的非空字串（`return`／`reject` 至少 10 字，`:6314–6322`、`:6359–6370`）；選填 `body.actorName` 若提供，須等於 `account_ids.primary` | 待核准 |
| `writes.export_evidence_package` | `action` 為 `export`；以下必驗欄位由 `_governance_export_body_problems` 檢查（`live_business_journeys.py:6323–6327`、`:3371–3444`）：`body.modules` 為 `["SiteScore"]`；`body.decisionId` 去頭尾空白非空且等於 `records.evidence_decision_id`；`body.expectedDecisionVersion` 為嚴格整數 ≥ 1（主租戶 `sources` 的 `decision_version`）；`body.contents` 為非空不重複子集合（可選 `decision_log`／`Decision Log`、`audit`／`Audit Trail`）；`body.reason` 為去頭尾空白的非空匯出理由；`body.dateFrom`、`body.dateTo` 為合法去頭尾空白的 ISO-8601 日期（`YYYY-MM-DD`）或時間戳，且 `dateFrom <= dateTo`；`body.format` 去頭尾空白後須為 `json`（不分大小寫）。選填欄位僅限 `programLabel`（去頭尾空白非空字串）、`expectedDocumentSha256`（64 位小寫 hex）、`retentionPolicy`（僅限 `"audit-5y"`）；其他未知或授權欄位一律拒絕 | 待核准 |

欄位名稱是 `foreign_records`。驗收程式註解與規格中的 `foreign.` 只是內部縮寫，寫進 scope 不會被讀取（`live_business_journeys.py:6198`）。

**步驟 9 啟動 runner 前必須另附的人工／受控查證**

依共用清單，原卡須先以既有已授權的本租戶讀取與 owner 證據（不靠試送 POST）留存：(1) 主租戶同一 `records.approval_id` 為 pending，且其實際 owner **確實可由** `POST /api/v1/operator/governance/decisions` 決定，不是其他 canonical 模組投影；(2) 另一租戶自己的授權讀回證明 `foreign_records.approval_id` **存在且 pending**，並與主 ID 不同。`approval_ref` 必須涵蓋這兩項及兩筆 evidence decision、動作、版本／時窗。**任一缺件不得啟動 runner**，也不能以跨租戶 404 反推項目存在。runner 只對主項目檢查清單上的 pending，既不證明其 owner 可決定，也不證明 foreign pending 存在；真正治理 POST 才會拒絕 canonical-owned 項目。授權與業務資料須在啟動前重新確認，既有 owner 仍保留執行時檢查；人工收據不是取消後續信任邊界的理由。

**步驟 9 runner 已實作的治理前置讀回（`read:governance_history`，`live_business_journeys.py:8022–8383`）**

即使 scope 通過 `parse_scope`／`journey_scope`，執行器在開啟任何寫入（`writes_armed`）前，仍會由兩租戶的匯出人（`exporter`、`foreign_exporter`）各自執行以下唯讀前置檢查。**匯出人不可只指派單一 `auditor` 或 `compliance_officer`**：來源 owner `GeneralSiteScoreEvidencePreview._authorize`（`modules/opsboard/audit/application/evidence_general_preview.py:31–39`、`evidence_general_admission.py:48`）檢查 `audit:EXPORT`、`operator_console:VIEW`、`sitescore:VIEW`、`operator_console` 模組及 `SUPPORTED_CLASSIFICATION`（`CONFIDENTIAL`），**逐筆決策再驗 `sitescore` 模組與候選／listing 範圍**；**而 `GET /api/v1/audit/evidence/ledger` 之 `observer_coverage`（`evidence_general_read.py:53, 103–126`）另要求 `HIGHLY_RESTRICTED`（`covers_all_classifications=true`）才能通過步驟 9 前置檢查**；依 `shared/auth/rbac.py:127–132, 163–165, 189–197`，單一 `auditor` 缺 `sitescore:VIEW`，單一 `compliance_officer` 缺 `operator_console:VIEW` 與 `sitescore:VIEW`。**下表兩組是階段 C 對匯出人的治理要求**，比階段 A 的權限聯集窄；不可因其他組合讀得到 `sources` 就拿來代替，也不為此擴權（例如 `auditor`＋`executive` 讀得到 `sources`，但 runner 不接受匯出人具有 `executive`）。請沿原卡 `dev-prerequisites.md` §4.4 既有授權辦理兩租戶匯出帳號（全租戶無範圍限制、不含 `operations_manager`／`executive`／`platform_admin`）：

| 位置 | 租戶 | 指定角色組合（擇一） | 範圍與分類 |
| --- | --- | --- | --- |
| `exporter`（例：`sim-acc-exporter-01`） | `d4fe5181-da2c-5438-bd12-230036ea6f59` | **`auditor` + `site_reviewer`** 或 **`compliance_officer` + `site_reviewer`** | 全租戶（模組／候選軸留空），分類 **`HIGHLY_RESTRICTED`** |
| `foreign_exporter`（例：`sim-acc-foreign-exporter-01`） | `e34f2117-de4b-478c-82fd-13c4ef428d42` | **`auditor` + `site_reviewer`** 或 **`compliance_officer` + `site_reviewer`** | 全租戶（模組／候選軸留空），分類 **`HIGHLY_RESTRICTED`** |

- `GET /api/v1/audit/evidence/sources`（`audit:EXPORT` + `operator_console:VIEW` + `sitescore:VIEW`，模組須同時允許 `operator_console` 與 `sitescore`；端點本身最低分類為 **`CONFIDENTIAL`**，而步驟 9 整體前置檢查因下方 `ledger` 要求仍須指派 **`HIGHLY_RESTRICTED`**）
- `GET /api/v1/audit/evidence/exports`（路由要求 `audit:VIEW`；只列本人匯出的紀錄，且每筆再驗與 `sources` 相同的權限、雙模組與範圍，不符就略過，`evidence_general_read.py:250–308, 334–357`）
- `GET /api/v1/audit/evidence/ledger`（`audit:VIEW` + `audit:EXPORT` + `operator_console:VIEW` + `sitescore:VIEW`，模組須同時允許 `operator_console` 與 `sitescore`，不符直接拒絕，`evidence_general_read.py:1230–1244`）
- `GET /api/v1/operator/governance/evidence-packages`（路由要求 `operator_console:VIEW`；內容另需與 `exports` 相同的條件，不符時回空清單，`governance.py:515–523`）

**以下已實作的 preflight 讀回條件**任一不符，**governance 這一組**於 `writes_armed=False` 時阻斷（這一組零筆寫入請求；同次執行的其他流程不受影響，見下文「六組流程逐組執行」；唯讀入口既有授權稽核不因此停寫）：

| 讀回條件 | 必須符合 |
| --- | --- |
| 租戶標記與支援清單 | 各回應不可攜帶異租戶 `tenant_id`；`supported_modules` 為 `["SiteScore"]`、`supported_sections` 為 `["decision_log", "audit"]`；`sources` 必為物件陣列 |
| 各租戶唯一來源 | 主租戶 `sources` 對應 `records.evidence_decision_id` 須恰好 1 筆；另一租戶 `sources` 對應 `foreign_records.evidence_decision_id` 須恰好 1 筆（缺失或重複皆拒） |
| 無跨租戶洩漏 | 主租戶 `sources`／`exports`／`evidence-packages` 不得出現 `foreign_records.evidence_decision_id`；另一租戶不得出現 `records.evidence_decision_id`；兩租戶 `export_id` 不得重疊（失敗分類 `tenant-isolation`） |
| 來源欄位與歷史合法性 | 兩租戶唯一來源皆須具非空 `candidate_id`、嚴格正整數 `decision_version >= 1`（runner 拒絕 `bool`／字串／0／負數；**正式來源 owner `sitescore_evidence.py:273–324, 338–345` 另要求 `decision_version >= 3`：`create` 為 v1 稽核事件 [`sitescore.decision.v1`、`metadata.version == 1`]，`decision.history` 則從 v2 `submit` 起算至終態決定 [`2..decision.version`]，且每筆皆須具恰好一筆對應稽核事件**）、64 位小寫十六進位 `source_digest`（`^[0-9a-f]{64}$`），以及可解析 ISO-8601 且 `period_start <= period_end` |
| 主租戶版本綁定 | 主租戶來源 `decision_version` 須等於 scope 的 `writes.export_evidence_package.body.expectedDecisionVersion` |
| 核准窗口完整涵蓋主來源期間 | scope 核准的 `[dateFrom, dateTo]`（`[from_time, to_time]`）須完整涵蓋主租戶來源期間（`req_from <= period_start <= period_end <= req_to`）；來源期間早於 `dateFrom` 或晚於 `dateTo` 一律在寫入前被拒 |
| Ledger 與既有歷史一致性 | 兩租戶 `GET /api/v1/audit/evidence/ledger` 須回傳本租戶 UUID、非負整數 `tenant_retained_count`、64 位小寫 hex `tenant_retained_digest` 與完整 `observer_coverage`；既有 `exports`／`evidence-packages` 須通過 `evaluate_governance_export_history` |

**Dev 診斷與 `full`／`LIVE` 正式治理驗收分流（不可混用）**

| 項目 | 正式驗收（`full`／`LIVE`，接回步驟 1–8 的同一 `full` release） | Dev 診斷（保留母卡既有授權，僅限 Dev 環境） |
| --- | --- | --- |
| Release manifest | Sealed `full` manifest（`release_profile == "full"`） | Sealed `dev-admin` manifest（`ODP_DEPLOY_ENV == "dev"`） |
| `--evidence-class`／scope | `--evidence-class LIVE`；scope `evidence_class: "LIVE"`、同版 `release_sha` 與 `manifest_digest`、具名 `authorized_by`／`authorization_ref` | `--evidence-class SIMULATED`；scope `evidence_class: "SIMULATED"`（僅限 `SIMULATED_TENANT_ID`） |
| 跨模式拒絕 | `full` manifest 搭配 `--evidence-class SIMULATED` 會於寫入前被 `preflight:simulated_isolation` 拒絕（`live_business_journeys.py:12423–12438`） | `SIMULATED` 收據無法通過 `verify_receipt(..., release_profile="full")` 的 `business_journeys:evidence_class`（`live_business_journeys.py:15055–15063`） |
| 兩租戶決策佐證 | 兩租戶各自逐筆授權終態讀回（`GET /api/v1/sitescore/decisions/{id}`、`GET /api/v1/operator/network-reviews`、跨租戶 `404`，原生 `version >= 3`），再於階段 C 核對 `GET /api/v1/audit/evidence/sources` 唯一來源，且 `decision_version` 等於原生 `version`。**不得綁定或要求 Dev 專用的 `acceptance-prerequisite-counts.json`**（僅 `ODP_DEPLOY_ENV == "dev"` 產生，`cloud_run_job_entrypoint.py:352–360`） | 可另參考 Dev `acceptance-prerequisite-counts.json` 作診斷參考（非標記數，不可綁他環境） |
| 輸出收據 | `business-journeys-receipt.json`（`schema_version: 3`、`evidence_class: "LIVE"`、`offline_fixture: false`） | 專用 `SIMULATED` 收據（`_simulated_output_conflict` 禁止覆寫 `LIVE` 路徑） |
| 母卡接回入口 | `delivery_toolchain/e2e/check_live_e2e_gate.py` → `live_business_journeys.verify_receipt`（`:15031–15175`；要求 `LIVE` 並涵蓋完整六流程收據），並核對報告 `full_acceptance.status == "PASSED"` | 不構成 `full` 正式驗收，僅供 Dev 診斷 |
| 現況 | **缺件（待母卡取得同版 `full` manifest、`LIVE` scope 授權、兩租戶合格人員與逐筆終態；禁止實跑、禁止啟用）** | 既有母卡授權範圍內診斷，不影響本卡未實跑限制 |

**正式呼叫對照表**

這是本檔唯一一份請求、登入與副作用的判讀。其他段落只引用列號。各列照正式呼叫順序排列：第 1、2 列是人工核對，第 3 至 11 列是六組 runner，第 12 至 19 列是正式判決的 gate。

runner 的計數**在送出前就加上**（`LedgerHttp.request`，`live_business_journeys.py:692–733`），與對方接受、拒絕、逾時或回應不完整無關。gate 不用這個計數，它的請求不在六組的 `requests` 內。表中的六組合計，都以其他五組正常完成為前提。

| 列 | 呼叫 | 條件與執行者 | 計數 | 看得到的副作用 | 停在這裡時 |
| --- | --- | --- | --- | --- | --- |
| 1 | 階段 A 核對 `sources` 讀回者 | 角色權限聯集、雙模組、分類、租戶、候選與 listing 範圍（「`sources` 讀回者逐人核對」） | 不送請求 | 無 | 缺任何一項就不開始步驟 8 |
| 2 | 階段 C 讀 `sources` 並綁定 scope | 階段 A 備妥的人；步驟 9 的匯出人另須是指定的兩組角色之一 | 人工讀回不計入 runner | 授權稽核 | 不是恰好一筆就不簽核、不啟動 runner |
| 3 | runner 共同檢查 | 指令、manifest、scope 表頭、執行版本 | 六組都是 0 | 無 | 六組都不執行，也沒有登入 |
| 4 | runner 登入該組每個帳號 | 各業務帳號 | **每個帳號 2 次 `auth_requests`**：`POST /login` 與 `GET /auth/session`（`AUTH_PATHS`，`:178`；`sign_in`，`:7529–7590`）。governance 正常時 4 次登入，共 8 次 | 建立工作階段；runner 不登出，也不改密碼 | 登入被拒時該帳號只計 1 次，session 不符計 2 次。該組 0 筆寫入，後面的組照常執行 |
| 5 | runner 該組唯讀檢查 | 讀回、權限、瀏覽器可用 | `reads` | 授權稽核 | 該組 0 筆寫入，`preflight_passed` 不是 `true` |
| 6 | runner 探測 | 跨租戶、拒絕角色；governance 另有三筆匯出 | 五組的跨租戶探測是 GET，計入 `reads`；其餘 10 筆是 POST，計入 `business_writes` | 確認被拒才算沒有落地 | 後面的正式寫入不送，合計少於 21（明細一）。未確認被拒的那筆可能已落地，須查證 |
| 7 | runner 正式寫入（政策探測以外的 10 筆），以及 expansion 的兩次中途讀回 | 該組指定帳號。expansion 在求解後、送審後各讀回一次（`:10521`、`:10696`），通過才往下走 | 寫入計入 `business_writes`，觸發工作的另計 `worker_or_provider_triggers`；中途讀回計入 `reads` | 業務紀錄、工作 | 寫入沒有通過：合計見明細一，被拒或回應不明的那筆須查證，不重送。寫入通過但中途讀回失敗：求解後是 **19／4**，送審後是 **20／4**，後面的寫入不送 |
| 8 | expansion 的畫面檢查（Playwright） | 求解的中途讀回通過之後、送審之前，用 `primary` 帳號另外登入一次（`:1306`、`:10841`；`tests/e2e/live/business-ui.live.ts`） | **不經 `LedgerHttp`，任何 `requests` 欄都看不到** | 多一次真的登入與工作階段 | 送審與核准不送：該組 2 筆，合計 **19 筆、4 次觸發**。看 `ui_checks` |
| 9 | runner 等工作完成，再做該組結尾讀回 | 該組帳號 | `reads` | 授權稽核 | intake 以外的五組：該組末筆寫入已計數，合計 **21／4**。intake：後面還有第 10 列沒送，決定的讀回失敗是 **20／3**，政策探測沒有送出 |
| 10 | intake 來源政策 `POST /api/v1/canonical-intakes`，整批最後一筆寫入 | intake `primary` | 送出前已計入：合計 **21／4** | 取得 `submission` 才能主張已建立 Intake | 503、連線失敗，或 201 但回應不完整，都是 21／4 且沒有 `submission`，**是否落地不明**：以 `policy_outcome.correlation_id` 查證，**不可重送**。第 11 列的稽核仍會執行 |
| 11 | runner 讀回隔離結果（有 `submission` 才做），再查稽核（一定會做） | 同上 | `reads` | 授權稽核 | 仍是 21／4。建立與隔離要分開證明（明細二）；原決定的稽核通過，不能推定政策 Intake 已落地 |
| 12 | gate 設定檢查 | 「正式判決」的必備表 | 不送請求 | 無 | 0 筆請求、0 次 worker、0 次登入 |
| 13 | gate 送檢查工作 | 執行環境的 provider 模式與設定一致，且讀得到服務帳號的租戶 | `POST /api/v1/jobs`：第一次被拒或回應無效，只送 1 次；第一次通過驗證，才以同一冪等鍵重播，共 2 次 | 一筆檢查工作 | **worker 執行 0 次**；登入照樣進行（明細三） |
| 14 | gate 第一次執行 worker | 前一列兩次都正確，且使用 Cloud Run 驅動 | 1 次執行 | 最多處理 4 筆佇列工作，可能含當時已排隊的其他工作 | 執行失敗就不再執行，只繼續讀狀態；登入照樣進行 |
| 15 | gate 再次執行 worker | 明細三的條件**全部**成立 | 每次成立多 1 次 | 同上 | 直接結束或繼續讀狀態，依明細三；登入照樣進行 |
| 16 | gate 以初始管理員登入（只有 staging） | 帳號與密碼 | 明細四 | 登入、**新帳號會真的改密碼** | 前面 worker 或版本檢查不通過，不會擋下這一列。登入或改密碼不成功就返回，第 17 至 19 列都不執行 |
| 17 | gate 的帳號跨租戶 `POST` | 帳號清單、帳號快照與租戶有效，且沒有觸發明細四列出的其他返回條件。**`session:session_resolves_account` 或 `admin:bootstrap_audited` 不通過，不一定擋得住這一筆** | 1 筆，預期 `422` | 被拒就沒有變動 | 不是預期的拒絕，或讀回有變動，帳號可能已被移動，須先查證；gate 在此返回，第 18、19 列都不執行 |
| 18 | gate 的讀取角色業務 `POST` | **只有 `platform_admin` 另外具有 `auditor` 或 `operator_viewer` 的帳號** | 4 筆，每筆都預期 `403` | 確認 `403` 才算被拒 | 任一筆不是 `403`（包括 `422`）就不通過；其餘幾筆與第 19 列仍會送出 |
| 19 | gate 登出與 HTML 表單登入 | 第 17 列通過 | 依序送 4 筆：首次登出、表單錯誤登入、表單正確登入、第二次登出 | 多一次登入與工作階段 | 首次登出失敗，仍會送兩次表單登入。表單正確登入沒有取得 cookie，才沒有第二次登出 |

**六組流程逐組執行，不是整批全有或全無**

正式指令會依下表順序跑完六組（`live_business_journeys.py:978–1753`）。檢查分兩層：

1. **共同檢查**（`:12405–12442, 12468–12472`）：指令、manifest、同版 `LIVE` 證據類別、scope 表頭（`release_sha`、`manifest_digest`、`authorized_by`、`authorization_ref`）、API 執行版本與 Web 位址。任何一項不過，六組都不執行。
2. **逐組檢查**（`:12448–12541`）：**輪到該組時才核對**它的 scope、帳密、登入身分、讀回與權限。不過就跳到下一組；通過就立刻開始寫入（對照表第 4 至 7 列）。

所以 **governance 排第四，它被拒絕時，前三組可能已經寫入，後兩組仍會執行**。以既有離線替身移除 governance 的 `approval_ref` 後全選執行，governance 送出 0 筆寫入請求，其他五組都送出寫入請求。

| 順序 | 流程 | 該組 scope 必填的紀錄（主租戶；`foreign_records`） | 角色位置 | 探測都被拒之後，正式執行的寫入 |
| --- | --- | --- | --- | --- |
| 1 | operations | `issue_id`；`issue_id` | `primary`、`foreign_reader`、`denied` | 門市議題狀態轉移 |
| 2 | growth | `plan_id`、`campaign_id`；`plan_id` | `primary`、`marketer`、`denied` | 定價動作；觸發 AdLift 工作 |
| 3 | expansion | `scenario_id`、`rebalance_store_id`、`modelled_class`、`unmodelled_class`；`scenario_id`。另需具名 `approval_ref` | `primary`、`approver`、`denied` | NetPlan 求解（觸發運算）、送審、核准 |
| 4 | governance | `approval_id`、`evidence_decision_id`；兩者皆需。另需具名 `approval_ref` | `primary`、`exporter`、`foreign_exporter`、`denied` | 治理決定；匯出證據包 |
| 5 | franchise | `store_id`；`store_id` | `primary`、`denied` | 加盟主回報 |
| 6 | intake | `intake_id`；`intake_id`。另需 `writes.policy_probe`；`revise`／`duplicate` 需 `target_listing_id` | `primary`、`denied` | Intake 決定；來源政策探測 |

各組的帳號、`writes` 內容與仍缺的紀錄見原卡 `dev-prerequisites.md` §4.4、§4.6。

**明細一：六組筆數與每個停止點**

`business_writes` 是送出的寫入請求數，**不是落地數**。最後一欄是「其他五組都正常，只有這一組的第 n 筆寫入已送出但沒有通過」時的六組合計，依序為第 1、2、… 筆，寫法是「筆數／觸發次數」。寫入通過之後才在讀回或畫面檢查停下的，看對照表第 7 至 11 列：

| 流程 | 登入帳號／`auth_requests` | 跨租戶探測 | 拒絕角色探測（送該組第一筆寫入） | 另外的匯出探測 | 正式寫入 | `business_writes` | 其中預期被拒／預期落地 | `worker_or_provider_triggers` | 停在第 1、2、… 筆時的六組合計 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| operations | 3／6 | GET，計入 `reads` | POST 1 | — | POST 1 | 2 | 1／1 | 0 | 20／4、**21／4** |
| growth | 3／6 | GET，計入 `reads` | POST 1（定價動作） | — | POST 2 | 3 | 1／2 | 1（AdLift 工作） | 19／3、20／3、**21／4** |
| expansion | 3／6（另有第 8 列的瀏覽器登入，不計） | GET，計入 `reads` | POST 1（求解） | — | POST 3 | 4 | 1／3 | 2（求解；被拒的那次也計入） | 18／3、19／4、20／4、**21／4** |
| governance | 4／8 | **POST 1**（治理決定） | POST 1（治理決定） | POST 3：`primary` 走兩個匯出入口各 1 次；`exporter` 匯出外租戶決策 1 次 | POST 2 | 7 | 5／2 | 0 | 15／4、16／4、18／4、18／4（兩個匯出入口會一起送完才判定）、19／4、20／4、**21／4** |
| franchise | 2／4 | GET，計入 `reads` | POST 1 | — | POST 1 | 2 | 1／1 | 0 | 20／4、**21／4** |
| intake | 2／4 | GET，計入 `reads` | POST 1（Intake 決定） | — | POST 2（決定、來源政策探測） | 3 | 1／2 | 1（來源政策探測） | 19／3、20／3、**21／4** |
| 合計 | 17／34 | GET 5、POST 1 | POST 6 | POST 3 | POST 11 | 21 | 10／11 | 4 | — |

- 數字由既有離線替身逐筆記錄取得，沒有連線到任何環境。停止點是把 21 筆寫入逐一改回 503 測得。
- **21／4 只表示 21 筆都已計數，不代表成功，也不代表都已落地。** 反過來，讀回失敗也不一定是 21／4，要看後面還有沒有寫入沒送（對照表第 7、9 列）。
- **`preflight_passed=true` 不代表已有寫入**：除 governance 外，跨租戶探測若沒有被拒，該組會在送出任何 POST 之前停止。
- **預期被拒的 10 筆**看 `negative_probes` 的 `cross_tenant_denied`、`wrong_role_denied`、`decision_role_export_denied`、`cross_tenant_export_denied`；某項為 `false`、缺少或回應不明時，依第 6 列查證。
- **`policy_rejected` 不屬於這 10 筆，意思也相反**：它為 `true` 表示 Intake **已經建立**，並被隔離。這一筆算在預期落地的 11 筆內，要用明細二判讀。
- 其餘 10 筆正式寫入，看 `write_readbacks`（該次寫入的回應內容）、`after`（重新讀回）、`audit_refs` 與 `job_refs`，不能只看 `business_writes`。`write_readbacks` 不含政策探測。

**明細二：來源政策探測怎麼判讀**（`journeys.intake.policy_outcome`，`live_business_journeys.py:11934–12058`；收據驗證 `:14703–14750`）

| `policy_rejected` | `policy_outcome` | 實際情況 | 處理 |
| --- | --- | --- | --- |
| `true` | 以下**全部**成立：`status` 201、`submission.processing_state` 為 `SUBMITTED`、`readback_status` 200、`processing_state` 為 `QUARANTINED`、`durable` 為 `true`，且 `submission.intake_id` 等於 `record_id` | 新 Intake 已落地並被隔離 | 記下該 ID；它是真實留存的紀錄 |
| `false` | 有 `submission`，但其他條件不全 | **Intake 已建立**，但沒有證明已隔離；可能仍在處理，或進了其他狀態 | 以 `submission.intake_id` 由原 owner 查證現況 |
| `false` | 沒有 `submission`（回應不是 201、內容不完整、帶重播標記或連線中斷） | **不明**，可能已建立；離線讓請求先落地再回 503，`policy_outcome` 與沒有落地時相同 | 以 `policy_outcome.correlation_id` 查證，不重送 |
| 缺少 | `null` | intake 的 `business_writes` 少於 3 時，這一筆沒有送出 | 看 `first_failure` 停在哪裡；若已是 3，當成不明，改用該組 `correlation_ids` 的 `policy_blocked_submission` 查證，不重送 |

- 第一列成立時，intake 這組仍可能因後面的稽核檢查而為 `FAILED`；Intake 照樣已經存在。
- 沒有 `submission` 時，稽核只查原決定那一筆。它通過只證明原決定，與政策 Intake 是否落地無關。
- 被拒的請求仍會留下授權稽核；GET 也可能有稽核紀錄。

**執行正式指令前**：六組都要有同版授權與完整 scope，並由原卡逐組核對，不能只確認 governance。runner 沒有「先檢查六組、全部通過才寫入」的模式。
**執行後**：逐組讀 `journeys.<流程>` 的 `status`、`preflight_passed`、`requests`（送出的請求）與 `negative_probes`、`write_readbacks`、`after`、`audit_refs`（實際結果）；intake 另讀 `policy_outcome`。一組送出 0 筆寫入請求，不代表整批為 0 筆。只要有一組沒有通過，就停止並交回原卡；其他組已完成的寫入仍然有效，失敗的那一組也可能已全部寫入，**不可直接重跑**，須先確認各紀錄的現況並重新取得授權。

**正式 `full`／`LIVE` 接回指令（缺授權與 scope，僅供母卡備妥後參考；本卡未執行）：**

```bash
# 會依序執行六組並真的寫入。不加 --journey：正式驗收要求同一份收據涵蓋六個流程（business_journeys:complete_selection）
python3 delivery_toolchain/e2e/live_business_journeys.py \
  --evidence-class LIVE \
  --api-url "$ODP_LIVE_E2E_API_URL" --web-url "$ODP_LIVE_E2E_WEB_URL" \
  --release-manifest "$ODP_RELEASE_MANIFEST_PATH" \
  --expected-sha "$ODAY_RELEASE_SHA" \
  --expected-manifest-digest "$ODP_RELEASE_MANIFEST_DIGEST" \
  --scope "$ODP_LIVE_JOURNEY_SCOPE_PATH" \
  --output "$ODP_LIVE_BUSINESS_JOURNEY_RECEIPT"
```

**正式判決：以 `full_acceptance.status == "PASSED"` 為準**

```bash
# 參數與 deploy_cloud_run_waji.sh:1723–1734 相同，另外明確指定收據與 manifest 摘要。
# 變數的來源與憑證前提見下表；缺任何一項都不要執行。
python3 delivery_toolchain/e2e/check_live_e2e_gate.py \
  --api-url "$ODP_LIVE_E2E_API_URL" --web-url "$ODP_LIVE_E2E_WEB_URL" \
  --expected-sha "$ODAY_RELEASE_SHA" \
  --expected-deployment "${ODP_LIVE_E2E_DEPLOYMENT_MODE:-$ODP_DEPLOY_ENV}" \
  --worker-job "$WORKER_CANDIDATE_JOB" \
  --gcp-region "$GCP_REGION" \
  --gcp-project "$GCP_PROJECT" \
  --worker-deadline-seconds "${ODP_LIVE_E2E_WORKER_DEADLINE_SECONDS:-600}" \
  --release-profile full --require-full-acceptance \
  --expected-manifest-digest "$ODP_RELEASE_MANIFEST_DIGEST" \
  --business-journey-receipt "$ODP_LIVE_BUSINESS_JOURNEY_RECEIPT" \
  --output "$ACCEPTANCE_REPORT" \
  && jq -e '.ok == true and .full_acceptance.status == "PASSED"' "$ACCEPTANCE_REPORT"
```

| 執行前必備 | 正式來源與要求 | 缺少時 |
| --- | --- | --- |
| `--expected-deployment` | 這次部署的環境名稱，解析同 `deploy_cloud_run_waji.sh:1685`；部署腳本會把 `prod` 改成 `production`（`:28–29`），手動執行也要用改過的值。須等於 `/readiness` 回報的 `deploymentMode` | gate **沒有預設值，也不讀環境變數**（`check_live_e2e_gate.py:3361`，檢查在 `:973–982`）；空值時 `config:expected_deployment` 不通過，不送任何請求，結束碼 1 |
| `--worker-job` | `WORKER_CANDIDATE_JOB`，即 `WORKER_JOB` 加上 `-r-<SHA 前 12 碼>`（`:449–455`）。取自同版部署紀錄印出的 `Worker Job:`，不可用沒有版本後綴的名稱 | 工作、區域、專案三者缺一，gate 不會報設定錯誤，而是改成等排程（`check_live_e2e_gate.py` 的 `ScheduledWorkerDriver`）：gate 自己執行 worker 0 次，可能等到逾時 |
| `--gcp-region`、`--gcp-project` | 該次部署的 `GCP_REGION`、`GCP_PROJECT` | 同上 |
| `--worker-deadline-seconds` | `ODP_LIVE_E2E_WORKER_DEADLINE_SECONDS`，預設 600；須為正的有限數值 | `config:worker_polling` 不通過 |
| 網址 | production 用 `ODP_PROD_API_URL`、`ODP_PROD_DEPLOY_URL`；其他環境用 API 服務網址與 `ODP_WEB_BASE_URL`（`:1656–1665`） | `config:api_url` 或 `config:web_url` 不通過 |
| `ODP_OPERATOR_SMOKE_BEARER_TOKEN` | 以 `ODP_OPERATOR_SMOKE_SERVICE_ACCOUNT` 簽發的短效權杖，對象是 `ODP_AUTH_AUDIENCES` 的第一項（`:1571–1585`） | `config:operator_credential` 不通過 |
| `ODP_API_INVOKER_TOKEN` | 同一服務帳號的短效權杖，對象是 **API 的 Cloud Run 服務網址**，不是自訂網域（`:1691–1693`、`cloud_run_release_traffic.sh:220–238`）。與上一個權杖不可互換 | `config:api_transport_credential` 不通過 |
| `ODP_OPERATOR_SMOKE_ROLE` | 部署環境設定的 operator 角色。該服務帳號須已對應到最小唯讀組合 `operations_manager`、`model_owner`、`data_owner`（`deploy-dev.yml:1832–1844`） | `config:operator_role` 不通過，或後續讀取被拒 |
| `ODP_EXTERNAL_PROVIDER_MODE` | 須與部署相同；現行 workflow 固定為 `disabled` | 未設定時 gate 當成 `live`，與實際執行環境不符而不通過 |
| 密碼登入的帳號與操作密碼（**只有 staging** 的 `full` 需要） | 該次部署的初始管理員：`ODP_DEV_BOOTSTRAP_ADMIN_USERNAME`、`ODP_DEV_BOOTSTRAP_ADMIN_PASSWORD`（操作密碼）。若同時設定 `ODP_DEV_ADMIN_*` 會優先採用那一組，staging 不可設定 | 缺任一項，`config:dev_admin_account` 不通過（`check_live_e2e_gate.py:1030–1045`）；不送請求，也不執行 worker |
| 初始密碼（同上，**帳號尚未改過密碼時**才會用到） | `ODP_IDENTITY_BOOTSTRAP_SECRET`，須與操作密碼不同 | **設定檢查不會發現**，到登入時新帳號才失敗，前面的 worker 步驟已經走完。已改過密碼的帳號不受影響。見明細四 |
| Cloud Run 執行權 | 執行 gate 的身分須能執行該 worker job | 第一次執行就失敗，不再執行；後面的登入照樣進行（對照表第 14、16 列） |
| 收據與摘要 | `ODP_LIVE_BUSINESS_JOURNEY_RECEIPT` 為同版六流程收據；`ODP_RELEASE_MANIFEST_DIGEST` 同部署的 `MANIFEST_DIGEST` | 執行環境結果可能通過，但 `full_acceptance` 為 `BLOCKED` |
| `ACCEPTANCE_REPORT` | 這次驗收專用的輸出檔 | — |

- 權杖與密碼只放在環境變數，不寫進指令、scope 或報告。
- **gate 不是唯讀**。執行前要把對照表第 13 至 19 列的寫入都納入授權；它們記在 gate 報告，**不算在六組流程的 21 筆、4 次觸發內**。
- 本卡只在離線核對參數、缺值拒絕、worker 與登入分支（§23 至 §26），沒有執行這個指令，也沒有取得上述任何憑證。
- **結束碼 0 不足以證明完整驗收**：gate 預設只以執行環境結果 `ok` 決定結束碼；`full_acceptance` 是 `BLOCKED` 時仍回 0（`check_live_e2e_gate.py` 的 `main` 與 `_report_full_acceptance`）。加上 `--require-full-acceptance` 才會回 1。兩者都要核對，報告須保存。
- `PASSED` 需要：`release_profile` 為 `full`、執行環境結果通過，且 `verify_receipt` 的每一項都通過，包括同版 SHA 與 manifest、`LIVE` 類別、封存摘要、六組全部 `PASSED`（`check_live_e2e_gate.py:3239–3295`）。
- **待部署負責人處理的順序衝突**：`full` 部署腳本在確認發布前就以 `--require-full-acceptance` 執行同一 gate（`deploy_cloud_run_waji.sh:1719–1734`，確認點在其後）。腳本沒有傳收據參數，只能靠 `ODP_LIVE_BUSINESS_JOURNEY_RECEIPT`，而現行 workflow 也沒有設定它。首次部署的版本還沒有同版六流程收據，照現行程式會被拒並回復；而收據又要在該版本上執行才能產生。這是讀程式得到的結論，本卡沒有執行，也不修改；交回 Supervisor 與部署負責人決定（§5）。

**明細三：gate 執行幾次 worker**（`check_live_e2e_gate.py:2806–2859, 2862–3006`；以既有離線替身記錄）

三個計數不可混用：

- **重播**：同一冪等鍵的檢查工作 `POST` 送第二次，仍是同一筆工作。
- **`attempts`**：這一筆檢查工作被 worker 領取的次數。
- **批次**：gate 執行 worker job 的次數。每批最多處理 4 筆，可能全是更早排隊的工作，所以批次增加時 `attempts` 可以仍是 0。

| 情況 | 檢查工作 `POST` | gate 執行 worker 的批次 | 接著 |
| --- | --- | --- | --- |
| 設定檢查不通過 | 0 | 0 | gate 結束，也不登入 |
| provider 模式不一致，或讀不到服務帳號的租戶 | 0 | 0 | 結束 worker 檢查 |
| 第一次 `POST` 被拒或回應無效 | **1** | 0 | 結束 worker 檢查；回應不明時，工作可能已經建立 |
| 第一次有效，重播被拒或回應不符 | 2 | 0 | 結束 worker 檢查；工作已經建立 |
| 沒有指定 worker job、區域、專案，改等排程 | 2 | 0 | 只讀狀態，到終態或時限為止；由排程自己執行 |
| 第一批執行失敗 | 2 | 1 | 不再追加，繼續讀狀態；整體仍不通過 |
| 第一批成功，**首次有效讀回**就是 `attempts=1` | 2 | 1 | 終態就結束；`running` 或 `queued` 則不再追加，繼續讀狀態 |
| 讀回同一筆工作仍是 `queued`、`attempts=0` | 2 | 下列條件每成立一次就多 1 批 | 追加成功後立刻再讀 |
| 追加的那一批執行失敗 | 2 | 含失敗的那一批 | 立即結束，不通過 |
| 讀回的不是同一筆工作，或已是終態 | 2 | 到當時為止的批次 | 立即結束；身分不符，或終態不是 `succeeded`，就不通過 |

**追加一批的條件，缺一不可**：

1. 上一批執行成功。
2. 讀回的是同一筆檢查工作：ID、類型、關聯碼與租戶都一致。
3. 狀態是 `queued`，而且 `attempts` 是整數 `0`；`null`、`false` 都不算。
4. 使用 Cloud Run 驅動，每批都受剩餘時限約束；排程驅動沒有這項能力。
5. 時限還沒到（預設 600 秒，各批共用）。
6. 已到 `next_batch`：第一次追加不用等；之後要在上一批完成後，再隔一個輪詢間隔。

只要有一次有效讀回不符合第 3 項，之後即使變回 `queued`、`attempts=0`，也不再追加。單次讀取失敗（不是 200）不算有效讀回，會繼續讀。

**不能從末次 `attempts=1` 倒推批次**。以真正的佇列與 worker 入口離線執行（`tests/e2e/test_live_e2e_gate.py` 的 `test_worker_backlog_drains_bound_probe_through_original_entrypoint`）：

| 檢查工作前面已排隊的工作 | 每批之後的狀態／`attempts` | 批次 |
| --- | --- | --- |
| 0 筆 | `succeeded`／1 | 1 |
| 8 筆 | `queued`／0、`queued`／0、`succeeded`／1 | 3 |

兩者最後讀到的都是 `succeeded`／1，gate 報告也沒有批次數；總批次要查 Cloud Run 的執行紀錄。所以授權不能只寫「執行一次」，也不能假設一定會執行。

**明細四：staging 登入的四種情況**（`check_live_e2e_gate.py:1876–2674`；以既有離線替身逐筆記錄）

這張表**只適用於帳號只有 `platform_admin`，而且其他檢查都正常**的情況。設定檢查通過後，登入不看 worker 結果：**worker 執行 0 次時，登入與改密碼照樣會發生**。提早返回時，實際筆數會比表中少，依下一張表判讀。

| 情況 | 結果 | 登入階段的寫入請求 |
| --- | --- | --- |
| 缺帳號或操作密碼 | 設定拒絕：`config:dev_admin_account` | 0 筆；worker 也不執行 |
| 新帳號，缺初始密碼 | **登入失敗**：`session:password_login` | `/login` 2 筆，都被拒；密碼沒有改變 |
| 新帳號，密碼齊全 | 首次登入並改密碼 | `/login` 6 筆、**`/auth/password` 1 筆（真的改密碼）**、帳號跨租戶 `POST` 1 筆、登出 2 筆 |
| 已改過密碼（有沒有初始密碼都一樣） | 直接以操作密碼登入 | `/login` 4 筆、帳號跨租戶 `POST` 1 筆、登出 2 筆；不改密碼 |

實際送出順序：JSON 錯誤密碼登入 → JSON 正確登入（新帳號在這裡多了初始密碼登入、改密碼、再登入）→ 帳號跨租戶 `POST` 與讀回 → 讀取角色才有的 4 筆業務 `POST` → 首次登出 → 表單錯誤登入 → 表單正確登入 → 第二次登出。

**檢查不通過，不一定會停**：有些檢查只記錄失敗，gate 會繼續往下送。

| 檢查 | 不通過時 | 副作用判讀 |
| --- | --- | --- |
| 登入與改密碼：`session:password_login`、`session:must_change_enforced`、`session:first_login_password_rotated` | **返回** | 不送跨租戶 `POST`，也不登出；密碼可能已經改了 |
| `session:session_resolves_account`、`admin:bootstrap_audited` | **只記錄**（限只有 `platform_admin` 的初始管理員，且下一列的條件有效） | **跨租戶 `POST` 與後面各步照樣送出** |
| `admin:identity_user_list`、帳號快照或租戶無效、`admin:bootstrap_principal_bound`（API 身分的租戶與角色；只在 session 對得上帳號時檢查） | **返回** | 不送跨租戶 `POST`，也不登出 |
| 讀取角色另有的 `admin:read_principal_bound`、`admin:read_grant_audited` | **返回** | 同上。session 對不上帳號時，讀取角色在這裡就停 |
| `session:cross_tenant_denied`、`admin:foreign_tenant_unmodified_readback` | **返回** | 跨租戶 `POST` 已送出，須查證；不登出 |
| 業務讀取、4 筆業務 `POST`、錯誤角色、管理頁、首次登出（`session:logout`）與登出後重驗、表單錯誤登入 | **只記錄** | 後面各步照樣送出 |
| 表單正確登入沒有取得 cookie | **返回** | 首次登出已送出；沒有第二次登出 |

**只有在首次登出之前返回，才能說沒有走到首次登出。** 已登入但在這之前返回，那個工作階段不會被 gate 登出。

- **帳號另外具有 `auditor` 或 `operator_viewer` 時，再加 4 筆業務 `POST`**，都預期回 `403`（`:2487–2498`）：Intake 送件、審查決定、執行評分、治理決定，路徑都在 `/api/v1/operator/` 下。內容故意不合格，授權失效時應先被格式檢查擋下；但回 `422` 不算通過。
- 具有其他業務角色的管理員，會在帳號清單檢查就停止，不會走到跨租戶 `POST`。

- **改密碼不可復原**：初始密碼失效，該帳號其他工作階段全部撤銷（`apps/web/src/app/auth/password/route.ts`）。`session:first_login_password_rotated` 通過後才在後面失敗時，密碼已經改了；之後要以操作密碼登入，不可當成新帳號重來。回應不明時先查證，不重送。
- 初始密碼與操作密碼相同時不會改密碼：視帳號現況，停在 `session:must_change_enforced` 或 `session:password_login`。
- **帳號跨租戶 `POST`** 送到 `/api/v1/operator/users`，試著把管理員自己的帳號移到另一租戶，預期回 `422`（`:2386–2419`），之後再讀回確認帳號沒有變動。`session:cross_tenant_denied` 或 `admin:foreign_tenant_unmodified_readback` 不通過時，帳號可能已被移動，須先查證。它與 governance 的跨租戶 `POST` 是兩件事。
- 每次執行都會故意送錯誤密碼。「新帳號缺初始密碼」每次留下 2 次失敗；同一帳號 15 分鐘內失敗 5 次會暫時鎖定（`apps/web/src/lib/auth/loginThrottle.ts:53–60`），所以先補齊初始密碼，不要反覆重試。
- 六組流程的 runner 另用各業務帳號登入，expansion 還有一次瀏覽器登入；計數見對照表第 4、8 列，都不在這張表內。

**Dev `SIMULATED` 診斷指令（僅限 `dev-admin` release，嚴禁接往 `full` release 或當成正式驗收；本卡未執行）：**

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

- **Dev 路徑限制**：`ODP_LIVE_BUSINESS_JOURNEY_RECEIPT` 須指向專用的 SIMULATED 收據路徑（不可指向 LIVE 預設路徑或既有非 SIMULATED 檔案，見 `_simulated_output_conflict`），或省略 `--output` 以使用預設 SIMULATED 收據路徑；scope 內的 `evidence_class` 也必須是 `SIMULATED`。`SIMULATED` 收據與 Dev 計數收據皆**不可**拿來接 `full` 正式驗收。
- **共同界線**：帳號密碼只放在既有的環境變數，不寫進 scope、指令或收據。
- 「零筆寫入請求」只適用於**該組流程自己**在 `writes_armed` 前執行的 preflight；共同檢查失敗才會使六組都是 0 筆。登入與讀取請求不在此限。它也只涵蓋**已實作的檢查**（scope／身分／release／讀回／grants／UI 等）拒絕。上述主項目實際 owner 與 foreign pending 存在須由原卡在**啟動 runner 前**另證；不能稱 runner 已覆蓋所有 scope 缺件。
- `JourneyRunner._run`（`live_business_journeys.py:12084–12143`）通過上述檢查後才設定 `preflight_passed=true` 與 `http.writes_armed=true`。其後的順序、計數與停止判讀見對照表第 6 至 11 列；停止後不自行重試或補決策。本卡沒有執行 runner。

## 5. 交回 Supervisor

| 事項 | 需要誰 |
| --- | --- |
| 指名 SiteScore 標記主管（步驟 1） | 專案負責人 |
| 為 `full`／`LIVE` 正式執行備妥**六組**同版授權、帳號與 scope（4.4「六組流程逐組執行」），不能只備 governance；執行者須先讀 4.4「正式呼叫對照表」第 4 至 11 列：單組拒絕不會擋下其他組；21 筆送滿不代表成功；政策探測沒有得到完整回應時須查證，不可重送；成功則留下一筆已隔離的 Intake | 專案負責人與原卡 |
| 備妥正式驗收 gate 的部署環境、同版 worker job、區域、專案、時限、兩個短效權杖、operator 角色與 Cloud Run 執行權（4.4「正式判決」的表）。授權須涵蓋 gate 自己的寫入（4.4「正式呼叫對照表」第 13 至 19 列）：worker 可能執行零次、一次或多次；staging 即使 worker 沒有執行，也會登入並可能改密碼。先確認該帳號是否已改過密碼、是否只有 `platform_admin`，再決定需要哪些密碼與授權（明細四） | 部署負責人；由原卡接回 |
| 決定 `full` 首次部署如何取得同版六流程收據：部署腳本在確認發布前就要求完整驗收，收據卻要在該版本上執行才會產生（4.4「正式判決」） | Supervisor 與部署負責人 |
| 決定 governance 要等真實標記，還是另行核准以模擬資料在 Dev 啟用 SiteScore。現行條件不允許後者 | 專案負責人 |
| **決定三件事，三者目前都未定**：(1) 已授權的真實標記來源；(2) 目標環境；(3) 唯讀擷取路徑。現有入口都不能代替（4.1）：Dev 僅有模擬資料，`_emit_acceptance_prerequisite_counts` 僅限 Dev，`model_ready_install` 僅限 staging/production `full`。決定後的擷取須符合 4.1 的三項不變條件（同一固定快照唯讀採集、未知即拒、合成限制）與 4.2 重讀條件，並依 4.2「核對時點」欄的順序：**步驟 2 採集（同交易來源快照身分／內容證明等標為步驟 2 的項目；任一不符或同批沒有可驗證的獨立來源證據即不進入步驟 3）→ 步驟 3 訓練前具名核准綁同一證據、選取、截止與有效 `TimeZone` → 放行核准前核對步驟 4 的實際訓練快照**，不得僅綁彙總／查詢 hash。**這是步驟 2 的前提**；工程由既有 DEV 子卡接回父卡，真實來源授權仍缺 | Supervisor 與 `ODP-MODEL-READY-RECEIPT-ORIGIN-261227` |
| **決定是否、何時以 v2 收據取代內附 v1（第 3 節）**：直接換成 v2 會讓 ForecastOps 也被拒絕放行（§3 R6）。v1 原件不可覆寫或補欄位（R13、R14），新收據要寫到新路徑並經審查才能接線。來源類別的判斷見 R7 | Supervisor、既有模型 release owner；SiteScore 部分由 `ODP-SITESCORE-LABEL-PROMOTION-GATE-261227` 接續 |
| **決定連線時區如何固定並留證（4.2）**：訓練選取以連線時區換算 `opened_on`，現行程式既不設定也不輸出時區。擷取、契約重驗與訓練連線都要能證明為 `UTC`，並決定 SQL 比較與快照時間文字是否改為明確使用 UTC。這屬產品程式，本卡不改；若改動，`test_pg16_session_time_zone_changes_the_selected_first_and_last_day` 記錄的現況須同步更新 | Supervisor 與 `ODP-MODEL-READY-RECEIPT-ORIGIN-261227`（來源讀取）、既有模型 release owner（訓練 CLI） |
| 入口確定並上線後，指派有授權的人讀回並依 4.2 核對 | Supervisor |
| 決定並驗證首版可執行回退方案／已核准 `PREVIOUS_PRODUCTION` 別名（第 3 節、步驟 5；第一版 `FULL` 不會設定它且自指不可視為已驗） | Supervisor 與既有模型 release owner |
| 接回 FULL／CANARY 的 `high_risk.model.publish` 治理核准與**同引擎 durable flag owner／queue** wiring（步驟 5）：現行 production CLI 未綁定，且 promote 若進入後段會在 flag 拒絕前先寫核准產物／模型卡。#2204 只封閉 promote 方法四類，**不證明 CLI 前置初始化／跨模型 saga 復原零副作用或正式 LearningHub API 已封閉**；後續也禁止 CLI／API 試跑，先由原 composition owner 修正驗收，不另設 registry 或繞過低層 | Supervisor 與既有模型 release owner |
| 指派並授權步驟 4 真實資料訓練之負責人與來源快照／內容對照機制（既有 `ODP-PRODUCTION-MODEL-REGISTRY-001` 僅獲准 `SIMULATED` Dev 候選；`query_sha256` 僅綁參數無法證成可變 view 內容相同；真實來源 `release_sha` 須取目標環境部署／安裝證據） | Supervisor 與專案負責人 |
| 依 4.4 **共用兩租戶前置清單**補齊步驟 8a：授權 READY Intake／listing、**兩租戶各自兩名具備已驗證 `expansion-manager` persona 與各自後端權限的不同人員（單獨 `expansion_user` 僅映射 `expansion-staff`，不可憑後端可接受的角色證成 retained UI 可用）**、**retained UI 僅開放 `READY` 無決議或 `REJECTED` 重提（`FAILED` 須交既有授權 owner，缺入口即停）**、**`validate_score_admission` 中寫入前可驗的前置（同版來源政策與效期、同租戶預期 snapshot、`MANUAL_ENTRY` 例外與 production parser release／run／schema；缺授權證據即停；`purge_after` 為 `NULL` 是合格值）**、**候選實際快照的三方一致由核准後的 `enqueue` 與 worker 核對，不是送出前的條件**、**worker 領取後的正式模型讀取、綁定與重驗（`SCORE_QUEUED` 不證明模型准入）**、**retained UI 的 gateSnapshots 不可借給原生詳情；native promotion UI／caller digest 接回未證即缺件**、原始 job 成功，execution-context 的 `operator_console`、`CONFIDENTIAL`、VIEW、UUID 身分及 Intake／候選範圍；原始＝predecessor 的報告 pin 及原生 retained reports 的 `sitescore` 模組／同租戶候選＋listing 授權。送出前兩組 report pin 都須對回原始報告並帶完整 target CAS；缺件不得改選 latest、用一般原生 POST／直接 score-jobs、重算或 fixture 替代 | Supervisor 與專案負責人；由原卡接回 |
| 依同一共用清單補齊步驟 8 兩租戶各自兩位合格送審與獨立決定人員（Network `submission-context` GET 與 submit POST 均須 EXECUTE；decision-context／清單才是 VIEW）；**寫入前另確認原生終態讀回者**具 `sitescore` 模組、VIEW、`CONFIDENTIAL` 及同租戶候選／listing 範圍，為同一雙模組登入者或另一已授權本租戶人員（只有 operator_console 的寫入不足；原卡所列外租戶 `governance.foreign_exporter` §4.4 `:179, :208` 與 `operations.foreign_reader` §4.4 `:175, :209` 皆屬其他流程，5 個 `platform_admin` 亦禁任業務位置 §4.4 `:186, :191–195`，不可算成此流程已備妥）。**同樣在寫入前**，每租戶另備至少一位 `sources` 讀回者，逐人核對角色權限、`operator_console` 與 `sitescore` 雙模組（或原本就沒有模組限制）、`CONFIDENTIAL`、候選與 listing 範圍（4.4「`sources` 讀回者逐人核對」），可由步驟 9 的匯出人兼任 | Supervisor 與專案負責人；由原卡接回 |
| **步驟 8 兩租戶終態讀回後**（階段 C）核准 governance scope（區分 `full`／`LIVE` 與 Dev `SIMULATED`），確認 `approval_ref` 涵蓋同一筆可由 `POST /api/v1/operator/governance/decisions` 決定的 `pending` 項目（非他模組 canonical 投影）、`primary` 具 `intervention:APPROVE`（`operations_manager`，非單一 `executive`），依 `dev-prerequisites.md` §4.4 備妥兩租戶匯出帳號（`auditor`+`site_reviewer` 或 `compliance_officer`+`site_reviewer`、`HIGHLY_RESTRICTED`），並在**啟動 runner 前**先核對兩租戶 `sources` 各恰好一筆、`decision_version` 等於原生決策 `version`，再以讀回的 `period_start`／`period_end` 等實際值綁定四組 ID、版本與時窗，**最後才簽核**；同時保存主項目實際 owner 可由該入口決定與另一租戶項目存在且 pending 的人工／受控查證（4.4）；正式驗收須同版 `full` manifest、`LIVE` scope、兩租戶逐筆終態讀回與完整六流程 `LIVE` 收據接回 `check_live_e2e_gate.py`，且報告 `full_acceptance.status == "PASSED"`，**禁止拿 Dev `SIMULATED` 或 Dev `acceptance-prerequisite-counts.json` 接 `full`**。runner 不證明上述主 owner 與 foreign pending，其後的請求依對照表第 6 至 9 列判讀，不保證所有缺件零筆寫入請求 | 專案負責人；由原卡接回 |
| 沿原 release／標記 owner 核證所有入口的 SiteScore 隔離、標記主管核准與訓練快照／選取範圍／實際截止對回步驟 2／3 同批來源內容 | `ODP-SITESCORE-LABEL-PROMOTION-GATE-261227-DEV` 的 #2204 **只封閉 BoundedModelTrainingRelease.promote 方法**；正式 LearningHub API 的 `LearningHubService.request_release` 未接此 gate，交既有 `ODP-SITESCORE-LABEL-PROMOTION-GATE-261227-DEV-2`／父卡及 release owner 核證，未合併的修改不算生效。禁止試放行；本卡不啟用 spec、不新增准入、不代簽 |
| 依歷史 receipt＋兩個授權 GET 核對 retained 晉升穩定 ID／歸屬；保存舊 receipt 版本，只以一致的最新 GET 判定狀態／版本與 candidate／job | 原卡及既有 Intake／promotion owner 依 8a：只 review PENDING_REVIEW，SCORE_QUEUED（只代表已排隊，不代表模型准入）／COMPLETED 接原始 job／報告，拒絕／失敗依原契約；202 不是 pending 證明，不重送既有決議 |

其他五組流程不依賴 SiteScore 決策，不受本卡影響。

## 6. 第七輪反例與完整盤點（Pi，歷史證據）

### 修改前重現

於乾淨 `f80318874e05e4276fb181ed8f997ce95cfcf5d0`，scratch `probe_before.py` 沿正式 `PostgresModelReadySource.load`／`prepare_model_rows`／內容快照函式，僅在記憶體固定兩個執行時間，使用相同 205 列、相同觀察截止（2026-10-17）、相同半開查詢與其中 200 筆成熟列：

| 執行時鐘（UTC） | 實際載入 as_of_time | 內容快照 ID |
| --- | --- | --- |
| 2026-12-27T04:00:00Z | 同左（不是 observed_at） | `ds_4557105b50e0ecbb81e493d92f5da40b` |
| 2026-12-27T05:00:00Z | 同左（不是 observed_at） | `ds_72590fd4fb0f6593c34775f992e736c2` |

同一 probe 將正式 load 函式的 `opened_on < ?` **只在記憶體**改成 `<= ?`，完整舊版 `test_complete_simulated_release_evidence_leaves_sitescore_disabled` 仍通過（probe 退出 0）；產品檔案沒有變更。第一次 probe 因誤用不存在的 `_prepare_rows` 退出 1，修正為既有 `prepare_model_rows` 後重現成功；不計為產品測試成功。修改後對同一 mutant 應在完整 SELECT 契約斷言拒絕；相同輸入 train 的截止、快照內容與 ID 由新增的實際快照斷言核對，而非另建驗證器。

### 歷輪全盤對照與接回

| 盤點 | 本候選交付／仍缺 |
| --- | --- |
| 現值、真實來源、同版安裝／時點、獨立標記核准 | §2 分列已驗部署、七月歷史與未知；§4.1–4.2 的同交易、未知即拒及重讀條件保留。真實來源／授權、現值 ≥200、具名獨立核准均缺，交來源收據卡及標記核准卡，不能拿決策數／合成數替代 |
| 199、200 缺核准、完整合成、缺失／過期／跨版 | 原測試全部保留，完整合成走 SiteScore 非 ForecastOps。loader 不判時效／版本、promote 未判獨立標記核准的限制明列，不以成功 fixture 代簽 |
| 實際 SELECT、界線、LIMIT、成熟／快照 | 只加強原替身與呼叫點；§3、§4.2 分列半開查詢／實際閉區間、max_rows 核准保存、train CLI 未綁 as-of、query_sha256 不證明內容。正式時鐘與 SQL 未改 |
| 首版回退／M6、M12、Gate 2 | §3、§4.3、步驟 5 保留所有未驗缺件；自指 FULL fixture 不構成首版可執行回退，也不把 90 日標記當 Gate 2 |
| 首份保留報告 | §4.4 步驟 8a 補 listings 晉升、原始 enqueue／job、同租戶終態／報告 lineage 讀回與角色；僅程式核對，未真實執行，缺授權／原始證據時停止 |
| 正式決策前置 | 原生／Network UI 的 actor、tenant、SoD、角色／分類／candidate+listing 範圍、冪等、摘要、版本、報告、理由／GO 財務條件及動作全部保留，由同版離線回歸重驗 |
| 治理匯出前置 | §4.4 步驟 9 的可決 pending 與 intervention:APPROVE、兩租戶角色組合／HIGHLY_RESTRICTED ledger、唯一來源／摘要／版本／來源時窗覆蓋、foreign_records、scope 動作及匯出 body 完整性保留；未執行真實決策或匯出 |
| 舊失敗檢查 | `f80318874e05e4276fb181ed8f997ce95cfcf5d0` 的 CI run `52047216416` attempt 1 全部執行 job SUCCESS、auto-dev-release job SKIPPED；boundary `52047216459` 與 tooling `52047217348` 均 SUCCESS。唯一失敗為 Commit Status `task-review-gate`（ID `62623814782`，2026-12-27T04:00:16Z，`Review rejected or reopened. Task status is in_progress`），無失敗 Actions job／step；保留六輪退修，不能由作者將其當核准 |
| 同版測試／CI／獨審 | 第六輪收據 `c80fa06593de7b90`（exit 0、598.189 秒）僅屬舊 SHA。本候選在最後 commit 後經 `task_verification.py run` 執行宣告的兩檔命令，實跑數、退出碼、耗時與**完整最終 SHA**由該機器收據及 canonical 送審 note 保存（避免文件自引用 SHA）。沿同分支 PR #2192 由 Codex 獨審，第一輪一次列齊問題；新 SHA 必要 CI 未完成前不可正式 approve |

## 7. 第八輪原始報告身分修正（Pi）

- 退回 SHA `3d9bea430faffa8e9ec16964647364d2117cde58`、兩檔 108 例／exit 0／580.591 秒與收據 `2a73d76354ccbc4e` 僅屬第七輪歷史，不作本輪送審證明。
- 先以正常 `git merge --no-edit origin/dev` 合入 `2d6dc66845bc7284ddd4d590bf2fd4bab32a902c`，merge commit `2b43dadbc794aa3d73ed539e5a49f673b0b5d353`，無衝突且保留所有 task history，未 reset／rebase／覆寫歷史。
- 對照該基準的 Intake runbook 責任表、Intake UI、listings 路由、原始 worker 結果保存、execution-context 及 retained reports 實作，僅修正本 README §4.4 步驟 8a：從同租戶已授權 execution-context 的原始／predecessor job 身分接回唯一 report ID／version，說明 owner 對原始 result 的執行／預測／模型 lineage 重驗；區分 `versions` 與 `latest`，不虛構報告或 GET 回應欄位。重評超前、讀回競爭或原始證據缺失即停止。
- 同時修正晉升 review `reason` 為 3–4000 字且不可全空白，指回現行 Intake UI 的 gate snapshot 來源與版本綁定。沒有新增 matcher、准入、保存、驗證器或 API，也未修改正式 SQL、時鐘、模型放行或治理流程。
- §6 歷輪全盤對照的其餘限制與回歸選取不變。本輪最後 commit 後以既有 `task_verification.py run` 執行 `uv run --frozen pytest -q tests/models/test_model_ready_receipt.py tests/models/test_model_ready_geo_contracts.py`；完整送審 SHA、退出碼、耗時及選取由同版機器收據與 canonical 送審 note 記錄，之後沿 PR #2192 正常推送並交 Codex 獨審，必要 CI 完成前不宣稱核准。

## 8. 第九輪全項接回（Pi；保留前八輪退修）

- 從 `6a757e1f8a36fa2ef3efb1a60cefc6df9e57af5c` 接回同分支／PR #2192，起始樹乾淨。第一次正常同步 `origin/dev` 無新差異；第二次正常 merge 最新 `841b717cb3fb8865fb2f5f7faf57355b0d42c2d6` 為 `734ed0f2f3`，保留全部歷史。新基準包含 #2204 的 release block；本卡不繞過它，也不採用其他尚未合併的來源工程。
- 先留文件 anchor `acb740157a4d`、測試 anchor `2ee2f10da29b`。後者新增／加強的授權、原始報告 pin／CAS 與來源彙總反例選取：`uv run --frozen pytest -q tests/models/test_model_ready_receipt.py -k "query_sha256 or native_readback_scope or execution_context_operator_entry_scope_contract or original_report_pin"`，9 例、0 skipped、exit 0、112.258 秒，收據 `d259d0d4c6e551b4`，**只屬該中間 SHA**。新 gate 合入後已將舊 promote 正例移除，改沿現行 gate 拒絕，不把中間結果當新候選全驗。

| 歷輪問題／全部驗收 | 本候選對照與限制 |
| --- | --- |
| 第一輪：完整核准、同來源／時點、90 日 vs Gate 2 | §2 保留現值未知／已驗契約／歷史不可沿用；§4.2 補同交易來源快照身分＋內容證明、核准選取／實際截止與訓練快照映射；§4.3 的 M6／M12、區間、prediction lineage 仍缺。此處新基準的合成 train 與普通核准解析可驗；`BoundedModelTrainingRelease.promote` 方法四類均封閉，不外推為正式 CLI／API 的入口結論 |
| 第二輪：治理 scope 完整欄位與 shell | §4.4 保留 decision 雙 action 相等、匯出 contents／reason／dateFrom／dateTo／format 與加引號 output；原 parse_scope／journey_scope 正反例不改准入規則 |
| 第三輪：正式入口 actor／tenant／冪等／版本與 canonical source | 共用清單及細節保留 actor 身分綁定、SoD、不可變報告、雙端授權；版本 ≥3／完整稽核歷史、唯一來源、digest 與核准期間均由原 owner 驗證 |
| 第四輪：真實來源入口、同批 SiteScore、回退／GO 財務／匯出角色 | §4.1 明列真實環境／授權路徑未定；不擴充 Dev 偽裝真實；單一 SiteScore 205 列中200成熟，沒有 ForecastOps 借代；保留 GO 兩種財務條件、兩租戶匯出角色／HIGHLY_RESTRICTED；首版回退仍缺，不保留自指放行正例 |
| 第五輪：時鐘、半開區間、同內容、訓練授權與人員／governance owner | 固定 observed_at／實際 training_as_of_time，分開查詢半開與資料閉區間、max_rows 核准保存；2→3→4 的快照／內容證明鏈從採集即保存，不只在 train 後要求；本租戶候選＋listing、每租戶 SoD、治理主項目實際 owner 在啟動前受控確認 |
| 第六輪：實際 SQL／傳參、首份報告與最新分項 | 原 SELECT／上下界／LIMIT、未成熟排除與兩次快照相同保留；8a 沿既有 Intake→promotion→原始 job，不另建服務；§2 分列七月靜態數與已讀部署決策 0／0（第十輪補核對已存 Dev run `52133940710`／`d00527660d7a`，計數 2026-12-27T16:32:57Z），標記現值未知 |
| 第七輪：原始工作與唯一報告／lineage | 8a 保留 original＝predecessor 的唯一 ID／version 對回 versions；owner 重驗 result 的 run／prediction／model lineage，GET 未匯出原值不可虛構；後續重評或證據缺失就停 |
| 第八輪及同次追加：跨入口授權、內容證明、runner 界線、送審競爭 | §4.4 共用兩租戶清單與 §5 同步；execution-context 明列 operator_console／CONFIDENTIAL／VIEW／UUID／Intake+候選，保留授權稽核；native reports／decisions 另驗 sitescore／VIEW／候選＋listing，寫入前指派雙模組或另一位本租戶讀回者。bound submit 前兩組 pin 都對回原始報告、完整 target 進 CAS，重評競爭拒絕；一般原生 POST 不是等價 pin 分支。步驟2同交易保內容、步驟3具名綁內容／選取／截止、步驟4對快照；runner 前另證主 owner 與 foreign pending，writes_armed 後已有 mutation probes，零請求保證不擴大 |
| 現行 #2204 合入後的額外整合 | `require_approval_document` 保留普通獨立性／版本／角色反例與完整合成正例；`promote` 一律用真正 SITESCORE spec，四種 release 全拒、aliases 全無、模型卡／GCS 無變更。此 DEV 方法級封閉不涵蓋正式 LearningHub API，也不等於來源／獨立標記核准／真實授權已完成 |

**驗證與同版獨審交接**

最後候選 commit 後執行下列命令，未有退出收據前不宣稱通過。第一條由原 `task_verification.py run` 產生送審必要收據；其餘沿同一 `verification_evidence` policy 記錄額外回歸。**第十四輪起，共用隔離入口為 `tests/conftest.py`**：延後 `assisted_listing_intake` persistence import 至 `IntakeDatabase.apply_migration`／`apply_downgrade`，並在檔案頂層首次匯入任何套件前呼叫 `disable_mlflow_telemetry_for_tests()`（第十七輪起**直接指定** `MLFLOW_DISABLE_TELEMETRY=true` 與 `DO_NOT_TRACK=true`，並移除會蓋過兩者的 `_MLFLOW_TESTING_TELEMETRY`；先前的 `setdefault` 會保留繼承的 `false`，見 §17）；`tests/models/test_model_ready_receipt.py` 沿用同一 helper（涵蓋 `-p` plugin 與直接模組匯入），已移除被取代的重複設定，不改正式程式或環境。**這個入口只處理 MLflow telemetry，不處理資料庫、provider 或登入設定，且只在載入 `tests/` 底下的測試時生效**（單獨執行 `modules/*/tests` 不會載入，見 §17）；宣告兩檔的執行環境隔離由 `tests/models/test_model_ready_receipt.py` 負責（第十六輪起，見 §16）：同檔 autouse fixture 清除繼承的 `ODP_*`／`ODAY_*`／MLflow 端點等設定並固定記憶體 persistence，結束後還原 worker 原有的 auth／persistence 綁定；正式 `main.py` 掛載則在全新子程序執行。**仍建議在啟動 `task_verification.py run` 及每條 `uv run` 子程序之前，於外層明確設定 `MLFLOW_DISABLE_TELEMETRY=true` 與 `DO_NOT_TRACK=true` 作為縱深防禦**（`.orchestrator/verification_evidence.py:1281–1284` 傳遞父環境 `env=None` 供子程序繼承）。實跑數、略過數、退出碼、耗時、完整最終 SHA、命令及選取，由 `.orchestrator/evidence/verification-odp_sitescore_activation_readiness_261227-*.json`、該次 scratch JUnit 與 canonical 送審 note 保存，避免文件自引用 SHA。所有測試只用合成／隔離 fixture，不設 live 標誌，不存取實際環境、外部來源、憑證或受保護測試路徑。**`-k sitescore` 那一條須明確載入 `-p tests.models.test_model_ready_receipt`**：沿本卡同一 `_local_learninghub_factory` 隔離原 integration 模組中名稱含 sitescore 的每案（包含參數展開與 CLI 前置登錄），不改 integration 檔或產品實作。裸 `pytest ... -k sitescore` 沒有該隔離，**不得當作可離線執行指令**；先前裸命令收據只證明當次退出，不能證明程序隔離。

```bash
# 以下都用 bash。offline 移除外層繼承的執行環境、資料庫與 libpq 設定，再停用 telemetry。
offline() {
  env $(compgen -e | grep -E '^((ODP|ODAY|GOOGLE|GCP|MLFLOW_TRACKING|MLFLOW_REGISTRY)_|PG|(DATABASE_URL|INTAKE_TEST_DATABASE_URL|APP_ENV|ENVIRONMENT|STAGE|NODE_ENV)$)' | sed 's/^/-u /') \
    MLFLOW_DISABLE_TELEMETRY=true DO_NOT_TRACK=true "$@"
}

# 宣告選取，產生送審必要收據（原宣告命令字串不變）
offline python3 delivery_toolchain/git/task_verification.py run --task-id ODP-SITESCORE-ACTIVATION-READINESS-261227

# 各條可重現離線命令
offline uv run --frozen pytest -q tests/models/test_model_ready_receipt.py tests/models/test_model_ready_geo_contracts.py
offline uv run --frozen pytest -q tests/contract/test_operator_score_execution_api.py tests/contract/test_operator_network_review_submission_api.py
offline uv run --frozen pytest -q tests/contract/test_assisted_listing_promotion_api.py
offline uv run --frozen pytest -q tests/e2e/test_live_business_journeys.py -k governance
offline uv run --frozen pytest -q -p tests.models.test_model_ready_receipt tests/integration/test_model_training_release.py -k sitescore

# PG16 選取
offline uv run --frozen pytest -q tests/integration/test_model_ready_materialization.py -k "inventory or fixed_snapshot or contract_reread or reinstalled_view"
offline uv run --frozen pytest -q tests/ops/test_assisted_listing_intake_migration.py
```

**PG16 選取的界線**（第二十輪更新）：

- 本卡的兩組 PG16 時區案例改用 `isolated_intake_blank_db` → `isolated_intake_pg_server`（與 `intake_pg_server` 共用 `tests/conftest.py` 的 `_ephemeral_intake_pg_server` 與 `_scratch_intake_database` 生命週期）。即使以裸宣告命令執行且外層繼承 `INTAKE_TEST_DATABASE_URL`、`PGHOSTADDR`、`PGSERVICE` 等設定，它也會在選取端點前隱藏 `INTAKE_TEST_DATABASE_URL` 與全部 `PG*` 變數，僅啟動本機暫存 PostgreSQL 16 叢集，並於正常／異常退出（含啟動失敗）還原環境與刪除暫存目錄。
- 其他使用 `intake_pg_server` 的測試在收到 `INTAKE_TEST_DATABASE_URL` 時，仍保留 CI 的明確 DSN 入口，**但該分支保留繼承的 `PG*` 變數**。因此 libpq 仍會採用未被 DSN 釘住的參數（例如 `PGHOSTADDR` 或 `PGSERVICE`）；**單獨指定 `INTAKE_TEST_DATABASE_URL` 並不保證最終連線端點**，離線重現時仍必須經 `offline` 清除 `INTAKE_TEST_DATABASE_URL` 與 `PG*`。
- `tests/ops/test_assisted_listing_intake_migration.py` 用自己的 fixture 啟動叢集，不讀 `INTAKE_TEST_DATABASE_URL`，但也**沒有**上述 `PG*` 隔離，必須經 `offline` 執行（見 §18）。
- 缺少依賴時會 skip，因此須核對 JUnit 的實跑數與 0 skipped，不能只看退出碼。

舊 SHA `6a757e1f8a36fa2ef3efb1a60cefc6df9e57af5c` 的 CI run `52068813468` 已完成 success（29 jobs SUCCESS、1 自動部署 job SKIPPED），boundary `52068813359`／tooling `52068813334` 均 success；其唯一失敗是 Commit Status `task-review-gate`（ID `62629845992`，`Review rejected or reopened. Task status is in_progress`），不是 Actions job／step 失敗。舊兩檔收據 `4115d726a04e6aab` 108 例／exit 0／571.504 秒只屬舊 SHA。新候選沿 `task_finalize.sh` 正常推送／原子送審 PR #2192，請 Codex 對精確新 SHA **一輪列齊全部問題**並核對必要同 SHA CI；queued／未完成不當成功或核准。

本卡完成的是離線工程與封閉交接，不是模型放行、兩租戶 governance 或母卡業務驗收完成。真實合格標記現值、同版來源／截止／內容、具名獨立標記核准、真實訓練授權、首版可執行回退、兩租戶正式報告與決策及 governance 均待原卡／Supervisor 接回，**SiteScore 維持停用**。

## 9. 第十輪：現行 dev 整合與第九輪退修（Pi）

- 第九輪退回候選 `01f3572af9bc14ee566c7de32ff1a2dce6db7676` 的四份機器收據保留，不重跑同版完整選取：宣告兩檔 116 例／562.678 秒 `e09e4586fc1cbe25`、授權 21 例／531.809 秒 `454c149e1e6bc3dd`、governance 236 例／572.041 秒 `a71d024766c09d6c`、SiteScore release 13 例／766.712 秒 `781574e8bd1ee600`，均 exit 0。獨審已核對該 SHA 33 項 Actions 成功、1 自動部署依條件略過；只屬歷史，不代表本候選已驗。
- 起始樹乾淨，正常 `git fetch origin dev`／`git merge --no-edit origin/dev` 合入 `b0c385360760ced4fee41853db00d540374107c0`，merge `b94a33ae4fb2003cdd96988679219ab0f263da73`，無衝突；未 reset、discard、覆寫或移除 task history。
- #2201 已合併：同名不同安裝的 inventory 分別斷言實際 `installer_sha256` 且彼此不同，v1 capability／整份收據仍無摘要且相同。改用固定 `2026-10-17` 截止、200 筆成熟合成 SiteScore 列，不使用晚於 observed_at 的 fixture。保留相同參數／安裝／來源識別集合、不同 labels 卻同 `query_sha256`／彙總 hash 的反例；安裝身分不是資料內容證明。§3、§4.1–4.2 同步區分固定快照採集與既有同來源唯讀契約重驗，保留 timeout／授權／來源邊界。

**未合併 v2 的跨版診斷（不是本候選的同版實測）**

核對時 #2225 `d5e5fdb95b007cbaf32e2ff598e246924c6c18be` 仍 OPEN，`origin/dev b0c385360760` writer／loader 仍 v1。本卡未採用該 PR 來源、未修改其實作。獨審在第九輪測試搭配該 v2 候選重現四例 2 pass／2 fail、exit 1／18.77 秒：版本替身先碰 pg_settings，安裝案例先因期間晚於觀察點拒絕，未跑到原摘要／整組相等斷言；不能當 v1 或現行 dev 的驗收結果。現行 dev 跨版四例是 3 pass／1 fail、exit 1／33.45 秒（原第769行錯誤摘要假設），兩者不可混記。

若 v2 後續合併，沿原入口接回：版本不符應為 `NOT_QUERIED`、兩數 null、保留拒絕原因且不讀資料列；新 capability 包含 installer SHA。缺 capability 的完整 v2 envelope 應在 loader 拒絕；歷史 v1 則由 registry 拒絕。本輪已將 v1 load 與 compose 分開核對，不能因 `ModelReadyReceiptError` 繼承 RuntimeError 而誤判拒絕層。不得將上述未合併契約先套到 v1，也不得把 v1 (0,0) 或無摘要斷言沿用到新 v2。若送審前 v2 已合併，須正常同步並依新契約以明確 SIMULATED fixture 重驗，不能沿用本版退出收據。（第二十七輪註：#2225 已於 `92a7e340f3d9` 合併，實際 v2 契約見 §3、§27，本段只作歷史。）

| 第九輪退修 | 本輪交付／仍缺 |
| --- | --- |
| 現行 installer 與資料內容、固定快照／重驗 | 原測試／§3、§4.1–4.2 修正；不新增產品採集或核准入口。真實來源、≥200、內容證明與具名核准仍缺 |
| submission-context 授權 | 共用兩租戶清單、步驟 8／§5 明列 GET／POST 均 EXECUTE；新增兩租戶正式 route 反例：executive 可讀清單但不能 submission-context 或 submit，expansion_user 可取 context；拒絕不產生 decision／評分工作。decision-context／清單才是 VIEW |
| retained／native Intake | 8a 與共用清單／§5 明列 retained gateSnapshots＋PromotionReviewPanel 非原生 caller digest；原生詳情未接同 UI，無既有授權證據即停，不借 payload、新增入口或改 owner。保留 SoD、原始報告唯一 pin／雙 target CAS、原生讀回授權及治理 writes_armed 界線 |
| release wiring／首版回退 | 步驟 5／§5 交既有 release owner：FULL／CANARY 的 high_risk.model.publish、同引擎 durable owner／queue 尚未接入 CLI；不能在 #2204 解除後試跑（可能先寫核准產物／模型卡）。首版回退仍是獨立缺件 |
| 最新已存部署 | §2 已核對 run 52133940710／d00527660d7a 的計數與 smoke；決策 0／0 不是標記，七月 v1 仍不是現值 |

**中間驗證（非送審 head）**：anchor `a817a6fdb7378326e5e662477e6063dd5ed37c95` 的六例 focused 選取收據 `b50cbfbbbd8f23d9`，exit 1／26.839 秒（5 passed、1 failed、0 skipped）。唯一失敗是本輪誤將 registry 例外斷言為非 `ModelReadyReceiptError`；實作 `_governed_disabled_binding` 自己也拋該型別。已改為先確認 v1 load 成功，再只包 compose 並驗精確型別／訊息，依呼叫階段區分而非憑類別猜測。其他五例含兩租戶 EXECUTE、安裝摘要、v1 版本及內容反例已通過；不將中間結果當最終全驗。

**本輪驗證與送審**：最後 task commit 後按 §8 四條原選取，另執行相關 PostgreSQL inventory／固定快照回歸（`tests/integration/test_model_ready_materialization.py -k 'inventory or fixed_snapshot or contract_reread or reinstalled_view'`），沿原 `verification_evidence` policy 留 exact SHA／命令／退出碼／耗時與實跑／略過數。PG 僅用既有 `intake_blank_db` 的本機 ephemeral PG16，明確移除 `INTAKE_TEST_DATABASE_URL`，不使用 live credentials 或連現行環境；缺依賴便如實 skipped，不搜尋主機或改採實庫。原四條測試只用合成／SQLite fixture。新 SHA 的收據、CI 與 Codex 獨審未齊前不宣稱已核准；沿 `task_finalize.sh` 正常推送 PR #2192 並原子送審，不 force push。

本輪沒有啟用 SiteScore、模型放行、資料採集、簽核、兩租戶業務寫入或執行 governance runner。真實證據及原有未接回項目仍交母卡／Supervisor；**SiteScore 維持停用，governance 未完成**。

## 11. 第十一輪：第十輪退修全項接回（Pi）

- 接回 `d64d05dba48c29ec0635a3c4e82e702dde44fef8`，起始工作樹乾淨；正常 fetch／merge 後 `origin/dev` 仍為 `b0c385360760ced4fee41853db00d540374107c0`（Already up to date）。只修改原 README 與 `tests/models/test_model_ready_receipt.py`。前十輪歷史及收據全部保留，舊 436 例／0 skipped／exit 0 **不證明繼承端點隔離，也不是新 SHA 通過**。
- 修改前以 scratch `probe_mlflow_inheritance.py`、無敏感內容的 `https://tracking.sentinel.invalid`／`https://registry.sentinel.invalid` 哨兵與預先安裝的 DNS／socket／HTTP 阻擋重現：裸 `LearningHubService()` 的**真實 client** 同時繼承兩個遠端 URI；只讀取 client 設定，不做 registry 操作、不接現場端點，零網路嘗試，命令 exit 0。這是缺陷重現，不是修正後 train 通過。
- 原完整模擬 fixture 現在建服務前明確固定 tracking／registry 的環境與 MLflow 程序設定為 `tmp_path` SQLite，核對 client 兩端（含實際 registry client），沿原本兩版 SiteScore train／register、backtest、普通核准與四類 promote 拒絕，並讀回真正 SQLite model versions／run。依既有 lineage tags 分別核對 domain `source_run_id` 與 MLflow `mlflow_run_id`，不混用兩種 ID。模型卡、MLflow lineage 產物各用測試專屬暫存目錄；原 GCS transport 保持記憶體。fixture teardown 對被吞掉的外連例外也以嘗試清單拒絕，不能靠僅設 tracking 或假 client 取得綠燈。以套件支援的 `MLFLOW_DISABLE_TELEMETRY=true`／`DO_NOT_TRACK=true` 在**建服務前**停用背景 telemetry，不以放寬 HTTP 攔截來取得零次；collection 的頂層 LearningHub import 已透過 `mlflow_cloud_run_auth.py:12` 引入 MLflow，不能宣稱 fixture 設定早於首次 import。實際回退仍只驗 `promote` 拒絕，不宣稱成功回退或首版回退可用。
- **保留失敗與重驗理由**：anchor `7cea98b4482f3309dbbab43e55b805213564e0e8` 首輪宣告兩檔 receipt `596c372c53e10a92` 為 exit 1、52.332 秒（JUnit 117 passed／1 setup error／0 skipped），新攔截抓到 MLflow telemetry 被吞掉的外連嘗試；未當成功。中間單例診斷另抓到新增斷言誤將 domain run ID 當 MLflow run ID（1 failed＋teardown error、exit 1）；修正 telemetry 設定及既有 tag 身分對照後，同一完整模擬單例重驗 exit 0、1 passed、14.79 秒（尚有修改的中間狀態，非最終 SHA 收據）。以下最終驗證須重新跑原完整選取，不能以單例替代。
- §3、步驟 5、§4.2、§5 已將 **promote 方法拒絕／正式 CLI 前置初始化與讀檔／正式 LearningHub request_release** 分列，方法內零副作用不外推為全入口封閉。正式 LearningHub API 的 SiteScore 專屬治理未接 #2204，交既有 `ODP-SITESCORE-LABEL-PROMOTION-GATE-261227-DEV-2` 與 release／標記 owner 核證；未合併修改不算已生效，所有入口禁止試放行。
- §4.4 8a／§5 依 `PromotionDecisionReceipt` 與兩個既有授權 GET 核對決議 ID、Intake／listing、租戶授權、版本與實際狀態（receipt 沒有 tenant_id，不能虛構）。只 review `PENDING_REVIEW`；`SCORE_QUEUED`／`COMPLETED` 接原工作／唯一報告，拒絕／失敗依原契約，未知即停。HTTP 202 不保證 pending，不重送既有決議。原始報告 pin／雙 target CAS、SoD、跨入口授權及 runner 界線均保留。
- #2192 舊 SHA 的唯一失敗檢查已查明：**Commit Status `task-review-gate`，不是 Actions job**。首次失敗 ID `62668223611`，2026-12-28T01:03:56Z，描述 `Review rejected or reopened. Task status is in_progress`；01:21:36Z 的 ID `62668897298` 同因。故無 failed job／attempt／首敗 step 可列。Actions `CI` run `52198201038` attempt 1 已 success，所有執行 job success、自動部署 job skipped；boundary `52198200847`、tooling `52198200868` 均 success。作者不能將退修狀態當審查核准，也不藉重跑 Actions 消除它。
- 核對時 #2225 仍 OPEN，head `d5e5fdb95b007cbaf32e2ff598e246924c6c18be`、未合併；§9 的 v1／v2 界線與跨版診斷繼續有效，不採用未合併來源。若新基準合入 v2，須重新整合及驗證，不能沿用本版收據。（第二十七輪註：已由 #2225 取代，見 §27。）

**本輪驗證計畫／送審條件**：最後候選 commit 後沿 §8 原選取執行宣告兩檔、授權、governance、SiteScore release，另保留原 PG16 選取 `offline uv run --frozen pytest -q tests/integration/test_model_ready_materialization.py -k "inventory or fixed_snapshot or contract_reread or reinstalled_view"`（`offline` 定義見 §8；第十八輪起取代只清除單一 DSN 的舊寫法）。原進程 exit code／耗時／完整 SHA／命令／選取由既有 `verification_evidence` 收據保存，JUnit 保存實跑與略過數；不以 deselected／skipped 冒充通過。smoke 僅核對 §2 既有已存部署證據，不重跑環境：本輪已從 `origin/dev` 重新讀取兩份 JSON 並重算 SHA-256，計數／smoke 摘要分別仍為 `ec2befaaf343a94cbb9235718ca1c0fc7feab0ba3a0bc66f88e03b82e0c3ca71`／`18a329de9eacd889e8e825241d1a3e485453d54ff3d1d682a2a25ce5d8d2468a`，決策 0／0、停用及七月靜態標記界線未變；不稱最新 live smoke 已跑。正式送審經 `task_finalize.sh` 正常推送 PR #2192 並原子綁新完整 SHA，請 Codex 對該 SHA 一輪列完所有缺口並核對必要 CI；未完成 CI 不當通過。

## 12. 第十二輪：回歸隔離與交接補正（Pi）

- 接回第十一輪退回的 `9cdaf0ecd55016371ad45c6c6f73dbafb2fdce59`，乾淨樹、正確 task 分支；fetch／正常 merge 後 `origin/dev` 仍為 `b0c385360760ced4fee41853db00d540374107c0`。#2225 仍 OPEN、head `d5e5fdb95b007cbaf32e2ff598e246924c6c18be`；v1／未合併 v2 界線不變（第二十七輪註：已由 #2225 取代，見 §27）。舊五份 exit 0 收據只屬舊 SHA，其中裸 integration 選取**未證明隔離**，不沿用為本輪通過。
- 只修改原 README 與指定測試。將原 `_local_learninghub` 的隔離責任抽到同檔 `_local_learninghub_factory`，原完整合成案例依然使用它；刪除被抽走的重複建構。§8 的 integration 回歸透過 pytest 既有 `-p` 機制載入本檔，autouse fixture **只對原 integration 模組且名稱含 sitescore 的每案**，把其既有 `LearningHubService` 建構呼叫接回此工廠。仍呼叫真實 service／adapter，保留傳入 repository、train／register 及 CLI 前置登錄，不假造 registry 結果、不替換產品入口。兩個哨兵覆蓋後固定每案 tmp_path tracking／registry SQLite、模型卡及 experiment lineage 目錄，建構時與 teardown 核對真實 client，DNS／socket／HTTP 攔截及嘗試清單拒絕任何外連。未選取的其他 release 測試不受此 fixture 控制，不外推其隔離。
- telemetry 的環境設定在 fixture **建服務前**，不是 collection 首次 MLflow import 前；已修正文句。驗證 bootstrap 另在子程序啟動前固定這兩個無敏感 telemetry 旗標與 tracking／registry 哨兵，不讀取既有端點；fixture 仍獨立覆蓋環境與程序設定。兩個回歸命令的原進程退出與 guard 嘗試清單才是本輪隔離實跑依據，不以 `FakeGcsTransport` 或舊通過摘要代替。
- 步驟 5、4.1、§5 分列 migration 及 production LearningHub 預設的**無模型篩選 saga 啟動復原**；共用 builder 可在 inventory／promote 方法前 claim、完成／補償與修改持久層、稽核、遠端／持久 alias。正式 API 的通用獨立性另明列 SHADOW `automated-validation-gate` 可同申請／核准人的例外。專屬 SiteScore gate 未接 API 的缺件及禁止試跑保持不變，交既有 release／標記 owner。
- 8a 分開歷史 POST receipt 與目前授權 GET：穩定 ID／歸屬須三份一致，舊版本原樣保存；兩個最新 GET 的 status／version／ETag、candidate／job 必須一致才分流，只 review 真正 PENDING_REVIEW。GET 未對齊、ID 已換或證據未知即停；拒絕／失敗原因未在 receipt 公開，交授權 owner／稽核證據，缺件明列。retained gate 驗已保存 hard-rule verdict＋目前 listing 欄位、原樣保存 UI digest；native 分支才重新評估 native hard rules。原始報告 pin、雙 target CAS、SoD、兩端授權及治理 scope／writes_armed 限制不變。4.2 的 storage.py 時鐘／彙總／半開查詢／hash 參照已對回現行行號。
- 中間 anchor `a29bd81a1a4ccdd8e5b07522c12233c18fdf5a5e` 的 integration＋plugin 原選取已實跑 13 passed／0 skipped、exit 0／66.484 秒，收據 `e85261d5f83dbdc5`；只屬該中間 SHA。之前 bootstrap 缺 module search path 退出 1，尚未啟動測試；再因保護路徑誤填 glob 被 policy 拒絕的 `e59325287c1f734e` 為 **not_executed／exit null**，不是測試失敗或通過。修正為 literal 排除路徑後才有上述實跑。最終 fixture 在每案 JUnit properties 保存 tracking／registry、模型卡／lineage 路徑、實際 service 數及零外連嘗試，讓 13 案（含純 spec 0 service）可逐案核對。
- 本輪最後候選 commit 後重跑 §8 四條（第四條**含明確 plugin**）及原隔離 PG16 選取，以既有 verification policy 留同 SHA 原始退出收據與 JUnit；不以中間 anchor 或舊收據代替。只讀既有部署證據，不執行 live smoke／部署／資料採集／實際放行。沿 `task_finalize.sh` 正常推送 PR #2192 並原子送審，必要 CI 未完成不宣稱已核准。

**仍缺且不由離線測試補過**：現行 PG16 真實合格標記 ≥200、同批來源／內容／實際截止、具名獨立主管與核准、真實訓練授權、正式 API 的標記治理驗收、首版可執行回退、兩租戶正式工作／報告／決策及 governance。§2／§4／§5 的既有責任與接回前提不變；本卡不登入、不採集真實資料、不實際訓練或放行、不代簽，**SiteScore 維持停用**。

## 13. 第十三輪：正式路徑與 MLflow 首次匯入前隔離修正（Antigravity3 協助租約；原負責人 Pi）

- 沿 `task/ODP-SITESCORE-ACTIVATION-READINESS-261227` 從 `0847ec8d945de1d8c992cb03c5de69983ca2b329` 接續 PR #2192；起始工作樹乾淨，`git fetch origin dev` 確認 `origin/dev` 仍為 `b0c385360760ced4fee41853db00d540374107c0`（0 behind / 23 ahead，無須 merge）。#2225 仍 `OPEN`、head `d5e5fdb95b007cbaf32e2ff598e246924c6c18be`，未合併；§9 的 v1／未合併 v2 相容性界線不變。本輪只修改原 README 與 `tests/models/test_model_ready_receipt.py`，不改產品程式、路由或 gate，不新增 API 或替代流程。
- 已於 `origin/dev` 重算三份既有摘要，皆不變：Dev 計數 `ec2befaaf343a94cbb9235718ca1c0fc7feab0ba3a0bc66f88e03b82e0c3ca71`、Dev smoke `18a329de9eacd889e8e825241d1a3e485453d54ff3d1d682a2a25ce5d8d2468a`、`model_ready_views.sql` `b57c67786a4f28fac238820800a50145f1209b7ee0c5f401126095d33d61899f`。未重跑環境 smoke 或連線任何資料庫。
- **首份報告正式 HTTP 路徑與母卡引用修正**：核對 `apps/api/oday_api/main.py:2479–2491`（`mount_versioned`）、`apps/api/app/routes/listings.py:1793–1812, :3821, :4008, :4191, :4248, :5590`、`packages/openapi-client/src/index.ts:1721–1775, :1800–1803` 與 `tests/contract/test_assisted_listing_promotion_api.py`，移除 §4.4 8a 的全部五處錯誤 `/listings` 前綴，更正為 `POST /api/v1/intakes/{intake_id}/promotion-requests`、`GET /api/v1/intakes/{intake_id}/promotion-decision`、`GET /api/v1/promotion-decisions/{promotion_decision_id}`、`POST /api/v1/promotion-decisions/{promotion_decision_id}/actions/review`、`GET /api/v1/jobs/{job_id}/receipt`；保留租戶／身分核對、歷史 POST 與目前一致 GET 分流、原始報告 pin／雙 target CAS、排隊與終態不重送。新增離線測試掛載 `create_assisted_intake_router()` 驗證上述 5 組正式路由存在且無 `/api/v1/listings/...` 路徑（皆回 `404`）。同步修正母卡引用：模擬訓練授權為 `dev-prerequisites.md` §4.5 `:263`；外租戶 `governance.foreign_exporter` 為 §4.4 `:179, :208`、`operations.foreign_reader` 為 §4.4 `:175, :209`（其他流程身分，與 5 個 `platform_admin` 皆不可算成 SiteScore 步驟 8／8a 已備妥，§4.4 `:186, :191–195`）；`product_ops/modeling/README.md` 引用修正為 `:204–218`。其餘已核對行號皆與 `origin/dev` 一致。
- **MLflow 首次匯入前 telemetry 隔離（修改前最小重現 → 修正）**：
  - 修改前於乾淨**非 CI** 子程序（移除所有 `CI`/`GITHUB_ACTIONS`/`PYTEST_CURRENT_TEST` 等 CI 與 MLflow 旗標，全新暫存 `HOME`／`XDG_CONFIG_HOME`，不讀現場設定）匯入 `tests.models.test_model_ready_receipt`（scratch `repro_mlflow_first_import.py`，v2 exit 0）：`is_telemetry_disabled=False`、`telemetry_client_is_none=False`、`installation_id_cache_is_none=False`，且在暫存 `XDG_CONFIG_HOME` 建立 `mlflow/telemetry.json`（keys: `created_at`, `created_version`, `installation_id`, `schema_version`）。第一次 probe 因誤寫屬性名 `_TELEMETRY_CLIENT`（實際為 `_MLFLOW_TELEMETRY_CLIENT`）exit 1，已更正為缺陷重現（不計為測試通過）。
  - 修正後（第十三輪歷史紀錄；第十四輪已進一步移至 `tests/conftest.py` 解決正常 pytest 收集的提前匯入，見 §14）：(1) §8 可重現指令與 `task_verification.py run` 啟動前皆明確設定 `MLFLOW_DISABLE_TELEMETRY=true DO_NOT_TRACK=true`（`verification_evidence.py:1281–1284` 以 `env=None` 傳遞父環境給子程序），保留原宣告命令與 `-p tests.models.test_model_ready_receipt`；(2) `tests/models/test_model_ready_receipt.py` 頂層在所有第三方／repo 匯入前捕獲外層旗標與 `"mlflow" in sys.modules` 並寫入上述兩旗標，`_local_learninghub_factory` 斷言 `is_telemetry_disabled() is True` 及 `_MLFLOW_TELEMETRY_CLIENT is None`，並寫入 JUnit properties 供逐案核對；(3) 新增乾淨非 CI 子程序測試，涵蓋外層設旗標、未設外層旗標直接匯入模組，以及透過 `verification_evidence.run_verification_command` 繼承兩旗標三情境，全部斷言零檔案寫入暫存 `HOME`／`XDG_CONFIG_HOME`；(4) 既有雙 SQLite URI、模型卡／lineage 暫存目錄、DNS／socket／HTTP 攔截及真實隔離 train／register 皆維持不變。
- **舊 SHA `0847ec8d945de1d8c992cb03c5de69983ca2b329` 之 PR #2192 檢查明細**：Actions 三個 workflow attempt 1 全數 `success`——`CI` run `52214021647`（所有執行 job `success`，僅條件式 `Request automatic dev release after checks` [job `161478536134`] `skipped`）、`EMGI consumer repository boundary` run `52214021648` `success`、`Tooling scope review gate` run `52214021650` `success`。唯一失敗項為 GitHub Commit Status `task-review-gate`（`Review rejected or reopened. Task status is in_progress`，ID `62672682759` @ `03:03:54Z`、`62672946641` @ `03:10:46Z`、`62673443017` @ `03:23:57Z`、`62673959004` @ `03:37:59Z`），非 Actions job／step 失敗，亦不可推定為審查核准（`62672705097` @ `03:04:29Z` 為 `Tier 0 dev PR` 自動狀態，非 Codex 獨審核准）。
- **本輪驗證與送審計畫**：最終 commit 後以 `MLFLOW_DISABLE_TELEMETRY=true DO_NOT_TRACK=true` 及全新空暫存 `XDG_CONFIG_HOME` 重跑原五組選取（宣告、授權、governance、含 `-p tests.models.test_model_ready_receipt` 的 release、隔離 PG16），另驗 `tests/contract/test_assisted_listing_promotion_api.py`；完整最終 SHA、五份退出收據 ID、JUnit 路徑、實跑數（預計原 436 例 + 新增 2 例 = 438 例、0 skipped）、各案隔離 properties 及零 `telemetry.json` 證據由 `.orchestrator/evidence/verification-odp_sitescore_activation_readiness_261227-*.json`、scratch JUnit 與 canonical 送審紀錄保存（避免文件自引用 SHA）。送審經 `task_finalize.sh` 正常推送 PR #2192 交 Codex 同分支獨立複審，請第一輪列齊全部問題並核對十二輪清單與必要同 SHA CI。真實標記、同批來源／內容證明、具名獨立核准、正式模型放行、首版可執行回退及兩租戶正式業務／治理證據仍未完成，**SiteScore 維持停用**。

## 14. 第十四輪：conftest 首次匯入隔離、retained UI 角色與 score admission／alias 證據補正（Antigravity4）

- **接手與基準核對**：沿 `task/ODP-SITESCORE-ACTIVATION-READINESS-261227` 從 `11842f30e6341e894d0acb58116132bf0d917f48` 接續 PR #2192，確認無其他併發協作寫入且起始工作樹乾淨。`git fetch origin dev` 確認 `origin/dev` 仍為 `b0c385360760ced4fee41853db00d540374107c0`（0 behind / 24 ahead，無須 merge）；#2225 仍 `OPEN`、head `d5e5fdb95b007cbaf32e2ff598e246924c6c18be`，v1／未合併 v2 界線不變（第二十七輪註：已由 #2225 取代，見 §27）。已重算三份 `origin/dev` 摘要皆未變：`dev-rebuild/acceptance-prerequisite-counts.json` `ec2befaaf343a94cbb9235718ca1c0fc7feab0ba3a0bc66f88e03b82e0c3ca71`、`dev-rebuild/cloud-run-smoke.json` `18a329de9eacd889e8e825241d1a3e485453d54ff3d1d682a2a25ce5d8d2468a`、`product_ops/modeling/sql/model_ready_views.sql` `b57c67786a4f28fac238820800a50145f1209b7ee0c5f401126095d33d61899f`。本輪只修改允許範圍三檔：`tests/conftest.py`、`tests/models/test_model_ready_receipt.py` 與本 README，不修改任何產品程式、正式路由、gate 或環境設定。
- **第十三輪問題 1 — 正常 pytest 收集提前匯入 MLflow（修改前最小重現 → 修正）**：
  - **修改前重現**：於乾淨非 CI 環境（`env -i PATH=... HOME=<tmp>/home XDG_CONFIG_HOME=<tmp>/xdg LANG=C.UTF-8 TZ=UTC`，無 `CI`、`GITHUB_ACTIONS`、`PYTEST_CURRENT_TEST`、`PYTEST_PLUGINS`、`MLFLOW_DISABLE_TELEMETRY`、`DO_NOT_TRACK`）執行 `uv run --frozen pytest --collect-only -q -p no:cacheprovider ... tests/models/test_model_ready_receipt.py tests/models/test_model_ready_geo_contracts.py`（收集 13 + 107 例），`tests/conftest.py:29` 提前匯入 persistence 觸發 `mlflow` 初始化並在暫存 `XDG_CONFIG_HOME` 建立 `mlflow/telemetry.json`（159 bytes；keys: `created_at`, `created_version`, `installation_id`, `schema_version`）。緊接著於同樣乾淨非 CI 環境單跑 `test_complete_simulated_release_evidence_leaves_sitescore_disabled`，在 `_local_learninghub_factory` 第 561 行以 `AssertionError: assert <TelemetryClient object> is None` 失敗（exit 1）。
  - **修正架構**：將唯一測試啟動隔離點置於 `tests/conftest.py` 頂層（任何套件／repo 匯入前）：定義並立即呼叫 `disable_mlflow_telemetry_for_tests()`（`os.environ.setdefault("MLFLOW_DISABLE_TELEMETRY", "true")`、`os.environ.setdefault("DO_NOT_TRACK", "true")`），同時移除 `tests/conftest.py:29` 的頂層 `assisted_listing_intake` 匯入，改在 `IntakeDatabase.apply_migration` 與 `apply_downgrade` 內延後匯入。`tests/models/test_model_ready_receipt.py` 改呼叫同一 `tests.conftest.disable_mlflow_telemetry_for_tests()`（覆蓋 `-p` plugin 與直接模組匯入路徑），並移除頂層及 `_local_learninghub_factory` 內被取代的重複設定。§8 與 §13 的保證範圍文字已同步校正。
  - **回歸升級**：`test_mlflow_first_import_telemetry_isolation_in_clean_non_ci_subprocess` 改為四情境：正常 pytest 執行宣告選取（**未預設外層 telemetry 旗標**）並解析 JUnit 斷言 `mlflow_preloaded_before_module=false`、`pre_import_mlflow_disable_telemetry=true`、`pre_import_do_not_track=true`、`mlflow_telemetry_disabled=true`、`mlflow_telemetry_client_is_none=true`、`offline_network_attempts=0`、`offline_service_count=1` 且暫存 `HOME`／`XDG_CONFIG_HOME` 零檔案；正常 pytest `-p tests.models.test_model_ready_receipt` 收集（未設外層旗標）零檔案；直接 `import` 模組（未設外層旗標）零檔案；`verification_evidence.run_verification_command` 繼承外層旗標零檔案。
- **第十三輪問題 2 與補充 — retained UI 角色、`REJECTED` vs `FAILED`、非空白 `reason` 與正式 `create_app` composition**：
  - §4.4 共用兩租戶清單、步驟 8a 與 §5 已同步校正：retained UI 的送審人與獨立 review 人（兩租戶各兩位不同的人）**兩者皆須具備已驗證的 `expansion-manager` persona**（`site_reviewer` 或 `executive`；單獨 `expansion_user` 僅映射 `expansion-staff`，`X-Operator-Role` 不可擴權，`security/dependencies.py:702–710, :761–792`）與各自後端 Intake／listing／candidate 權限（`intakePermissions.ts:32–44`、`AssistedIntakeSection.tsx:948–949, :1092–1104`、`PromotionReviewPanel.tsx:592–594`）；後端可接受的角色不能直接證成 UI 可用。
  - 明確區分 `REJECTED` 與 `FAILED`：`PromotionReviewPanel.tsx:343–349, :592` 只有 `READY` 無決議或 `status == "REJECTED"` 才開啟重提表單；`FAILED` 不可走同一 UI callback 或自行借造 digest，須交回已授權既有 owner（缺入口即停）；`SCORE_FAILED` 仍走原始 job 重試契約。
  - 補齊兩條 POST 分支（`POST /api/v1/intakes/{intake_id}/promotion-requests` 與 `POST /api/v1/promotion-decisions/{promotion_decision_id}/actions/review`）的 `reason` 均須為 3–4000 字且去空白非空（兩個 ownership 分支皆進 `intake_authorization.py:611–616`，純空白回 `422 RISK_ACKNOWLEDGEMENT_REQUIRED`）。
  - `test_assisted_intake_promotion_and_job_receipt_mounted_paths_have_no_listings_prefix` 改以正式 `create_app(assisted_intake_workflow_policy=SyntheticIntakeWorkflowPolicy())` 驗證五條正式路由與無 `/api/v1/listings/...` 前綴（皆回 `404`），並在 `finally` 呼叫 `reset_bound_persistence()` 防止 auth boundary 洩漏給同 worker 其他測試。**（第十六輪更正：此作法沒有隔離首次匯入時的建置，且會清掉 worker 原有綁定，已改為 §16 的子程序。）**
- **第十三輪問題 3 — 首份報告前置接回 `validate_score_admission`**（保留期限與模型准入的時點以第十六輪更正後的 8a 為準）：§4.4 共用清單、步驟 8a 與 §5 已補齊 `intake_score_delivery.py:348–388` 與 `intake_score_admission.py:93–205` 的全部准入核對（同版 `intake.source_registry` 政策／核准／效期／`production_enabled`／無 `kill_switch`、同租戶 Intake／listing／candidate snapshot 綁定與未過期、非手動擷取之 `PRODUCTION` parser release／`SUCCEEDED` parser run／schema 綁定，以及 `MANUAL_ENTRY` 禁帶 parser 欄位的例外）。`READY`、一般來源授權與 UI digest 皆不能證明 `enqueue` 成功；缺既有授權證據即停，保留 `enqueue` 原重驗，不新增入口或試寫。
- **（第十六輪更正：本段所稱 durable repository 實際是記憶體 `InMemoryLearningHubRepository`，沒有驗到持久儲存；以 §3、§16 為準）第十三輪問題 4 — 實際 SQLite MLflow 別名與 durable repository 證據對齊**：`test_complete_simulated_release_evidence_leaves_sitescore_disabled` 於 8 次被 #2204 拒絕的 `promote` 呼叫前後，同時核對 durable repository 全部 7 個 `ModelAlias` 成員（皆 `None`）與實際本機 SQLite MLflow registered model 別名（`get_registered_model(name).aliases == {}` 及逐一 `_get_remote_alias` 皆 `None`），並保留模型卡與記憶體 GCS 物件前後一致斷言。§3 已同步對齊結論範圍（僅限 `BoundedModelTrainingRelease.promote` 方法層，不外推為正式 CLI 初始化／saga 復原或 `LearningHubService.request_release` API）。
- **PR #2192 舊 SHA `11842f30e6341e894d0acb58116132bf0d917f48` 之 CI run `52220688556` 失敗首因查證**：
  - 失敗 job：`product-lint-unit (0)`（job `161485884916`，attempt 1），唯一失敗步驟 `Test product code`（`7 failed, 5515 passed, 23 skipped`, exit 1）；彙總閘門 `product`（`161499099900`）隨之失敗，`Request automatic dev release after checks`（`161499248610`）略過。其餘 workflow `EMGI consumer repository boundary`（`52220688583`）與 `Tooling scope review gate`（`52220688595`）皆 `success`；Commit Status `task-review-gate` 因第十三輪退修重開（`in_progress`）顯示失敗。
  - 全部 7 筆失敗皆位於 `tests/unit/test_network_listing_geocode_adoption.py::test_live_mount_*`（`[gw1]`）：`401 Unauthorized {"detail":"no_credentials"}`（同一 shard 內的跨測試 `_default_boundary` / `ODP_PRODUCT_MODE` 狀態外洩所致；`tests/models/test_model_ready_receipt.py` 未碰觸 `ODP_PRODUCT_MODE`、`ODP_AUTH_*` 或 `default_boundary`，且本輪升級的 `create_app` 測試已於 `finally` 呼叫 `reset_bound_persistence()`；同一 `product-lint-unit (0)` 在 `origin/dev` `b0c3853607` 的 run `52175722717` 與舊候選 `0847ec8d94` 的 run `52214021647` 皆為 `success`）。新 SHA 將重跑 PR #2192 全部必要 CI。
- **未完成與外部／他卡邊界（維持停用）**：來源收據 v2 與實際 runtime 拒絕由 `ODP-MODEL-READY-RECEIPT-ORIGIN-261227-DEV-2` 處理（第二十七輪註：已由 #2225 合併交付，見 §3、§27）；正式盤點逾時與血緣一致性由 `DEV-FIX-088C7968E3088C4F` 處理。真實合格標記（≥ 200、計數現值未知）、同批來源快照／內容證明、具名獨立標記核准、正式模型放行與首版可執行回退、兩租戶正式業務決策與治理證據仍缺。本卡不登入環境、不操作真實資料／訓練／放行／部署，**SiteScore 維持停用**。
- **本輪驗證與送審**：最終 commit 後將以全新空暫存 `HOME`／`XDG_CONFIG_HOME` 執行原五組選取（宣告、授權、governance、含 `-p tests.models.test_model_ready_receipt` 的 release、隔離 PG16）、`tests/contract/test_assisted_listing_promotion_api.py`（3 例）與 `tests/ops/test_assisted_listing_intake_migration.py`（確認延後匯入零回歸）；完整最終 SHA、各退出收據 ID、JUnit 路徑、實跑／略過數、零 `telemetry.json` 證據與新觸發 CI run 皆寫入 canonical progress／note（避免文件自引用 SHA），並經 `task_finalize.sh` 推送 PR #2192 原子送交 Codex 獨立複審。

## 15. 第十五輪：同步最新基準與正式送審（Claude）

- **接手**：第十四輪候選 `c5b2a10fc8393e9b3c7c9a714bbc6a1812f812be` 已完成修正與推送，但當時有未決事件，未能正式送審；Orchestrator 於 2026-12-28T19:09Z 裁定允許交付。本輪從該 SHA 接續，起始工作樹乾淨。
- **同步基準**：正常 merge `origin/dev` `9ab491138016adf2f9955367b776864dbd9f28bb`，merge `3f4a46655561e45478b682706f8740cabc8137eb`，無衝突，未 reset 或 force push。`b0c385360760..9ab491138016` 只改七檔：`.orchestrator/test_dispatch_engine.py`、`operatorNetworkClient.test.ts`、`run_product_e2e.sh`、`tests/e2e/_intakeScorePg.ts`、`tests/integration/test_native_matching_case_command_postgresql.py`、`tests/support/intake_score_synthetic.py`、`tests/tooling/test_product_e2e_bootstrap_contract.py`。沒有一檔是本文件引用的產品程式、SQL、前端元件、既有收據或 `dev-prerequisites.md`，因此 §2–§5 的行號、摘要與結論不變；`model_ready_views.sql` 的 SHA-256 重算仍為 `b57c67786a4f28fac238820800a50145f1209b7ee0c5f401126095d33d61899f`。
- **本輪修改**：只有本 README。`tests/conftest.py` 與 `tests/models/test_model_ready_receipt.py` 與第十四輪相同。
- **抽查第十三輪退修**：重讀 `intakePermissions.ts`、`PromotionReviewPanel.tsx`、`intake_score_delivery.py:348–388`、`intake_score_admission.py:93–205` 與 `mlflow_adapter.py:239–264`，§4.4 的 UI persona、`REJECTED`／`FAILED` 分流、准入條件及 alias 證據範圍均與程式一致。
- **第十四輪 SHA 的 CI**：`52230549008`、`52230549010`、`52230549014` 的必要檢查全部成功，自動部署依條件略過；第十三輪失敗的 `product-lint-unit (0)` 在此 SHA 通過。唯一失敗的是 commit status `task-review-gate`（任務處於退修狀態），不是 Actions job。這些結果只屬舊 SHA。
- **未合併的相依**：#2225 仍 OPEN，head 已從 §9 診斷的 `d5e5fdb95b00` 前進到 `1154098b8eb2`。§9 的跨版結果只適用舊 head，本輪未對新 head 重做；`origin/dev` 的 writer／loader 仍是 v1。#2225 合併後，本卡測試須依 v2 契約重新整合及驗證（第二十七輪註：#2225 已合併並一併改寫這些測試，見 §27）。盤點逾時的 #2230 也仍 OPEN。
- **驗證**：本輪 commit 後，對最終 SHA 重跑第十四輪的七組選取；收據 ID、實跑／略過數及 CI 狀態記於 PR 留言與 `.orchestrator/evidence/`，不寫入本檔以免自引用 SHA。
- **仍未完成**：PG16 合格標記現值未知（門檻 200）、同批來源與內容證明、具名獨立標記核准、正式模型放行、首版可執行回退，以及兩租戶正式決策與 governance。以上依 §4、§5 交回原卡與 Supervisor，**SiteScore 維持停用**。

## 16. 第十六輪：首次匯入隔離、PG16 命令、評分准入時點與別名證據更正（Claude）

- **接手與基準**：從第十五輪退回的 `3d8f0e5335b2a0ac20276048d76f7b605f0c1ee8` 接續，起始工作樹乾淨；正常 merge `origin/dev` `68d7134da1fe`（merge `1c95387808a785575201a676165f8589f565dbe0`），無衝突，未 reset 或 force push。`9ab491138016..68d7134da1fe` 的 17 檔屬 watchdog、staging Terraform、live gate 排空與其測試，沒有本文件引用的模型、Intake、SiteScore、授權或治理程式；`check_live_e2e_gate.py` 的 `GOVERNED_DISABLED_SERVICES` 仍在。三份既有摘要重算不變（計數 `ec2befaa…`、smoke `18a329de…`、`model_ready_views.sql` `b57c6778…`，全值見 §2.1、§4.2）。本輪改 README 與 `tests/models/test_model_ready_receipt.py`；`tests/conftest.py` 經核對不需再改。

**問題 1：首次匯入與掛載隔離**

- **修改前重現**（全新環境，只放不含秘密的哨兵：`ODP_PERSISTENCE=durable`、`ODP_DB_PATH` 指向暫存的「共用」檔）：
  - 掛載測試在該位置建立 `shared-sentinel.sqlite` 與 `shared-sentinel.mlflow.sqlite3`，且測試後 worker 原有的 persistence 與 audit 綁定都被清成 `None`。測試本身顯示通過，外層 540 秒上限在程序結束前到期（exit 124），所以此次只當缺陷重現，不當測試通過。
  - 收集宣告兩檔**不會**匯入 `main`，也不會建立綁定；問題出在執行階段。
  - **同類問題（退修未列）**：`default_boundary()` 只要沒有綁定，即使沒有任何登入設定，也會先呼叫 `build_persistence()`。單獨呼叫一次就建立了哨兵資料庫。因此同檔所有走 `_sitescore_api_harness` 路由的案例，也會碰到繼承的儲存。
- **修正**：
  - 正式掛載改在允許清單環境的全新子程序執行。DNS／socket 攔截在匯入 `main` 前裝好並先自我驗證；記錄 `main` 匯入時與明確呼叫 `create_app()` 的兩次建置，兩次都必須是記憶體 bundle、`fixture` provider、非 live，且零外連。明確建立的 app 以真實 OpenAPI 核對五條正式路由存在、錯誤前綴不存在，五個錯誤路徑實際回 `404`。
  - 父程序同時放入共用儲存、遠端 MLflow 與登入哨兵，測試後核對哨兵目錄為空、子程序 HOME／XDG 零檔案、父程序三個綁定仍是原物件。
  - 同檔其他案例改由 autouse fixture 隔離，以 `monkeypatch` 還原原綁定；已移除 `reset_bound_persistence()`。以 `-p` 載入時不影響其他模組。另有一例直接驗證隔離及還原。
  - 訓練案例沿用原 `_local_learninghub_factory` 與乾淨子程序案例，未更動其攔截與 SQLite 綁定；兩個子程序測試共用同一個乾淨環境 helper。

**問題 2：PG16 命令**：§8、§11 的命令都改為 `env -u INTAKE_TEST_DATABASE_URL …`，並補上 `tests/ops` 等同類選取的說明。（第十八輪更正：只清除這個變數不足以隔離 libpq，且 `tests/ops` 該檔本來就不讀它；現行命令以 §8 的 `offline` 為準。）第十五輪收據 `8bb0f87896210e4c` 只證明該次 exit 0，沒有證明當次使用哪個端點。

**問題 3：評分准入時點**：8a、共用清單與 §5 已分開 `enqueue` 的來源／輸入／parent／decision context 核對，與 worker 領取後的模型讀取、綁定、重驗；補上 `purge_after` 為 `NULL`、snapshot `legal_hold` 與 intake `legal_hold` 的各自語義。

**問題 4：別名證據**：§3 分列記憶體 `InMemoryLearningHubRepository` 與本機 SQLite MLflow registry，移除持久儲存的宣稱；測試加上 repository 型別斷言，避免再次混稱。

**既有版本與 v1 斷言**：`origin/dev` 的 writer／loader 仍是 schema v1（#2225 OPEN，head `1154098b8eb2`；#2230 OPEN，head `01af98579c29`）。三處 v1 斷言——缺整個 SiteScore 項目的分層拒絕、版本不符記為 0、capability 不含 `installer_sha256`——均直接由目前的 `build_receipt`／loader 產生結果，與現行程式一致；它們是現行 v1 行為，不是歷史樣本。唯一的歷史樣本是 2026-07-25 已簽入收據。#2225 合併後這三處須依 v2 重寫，本輪不採用未合併契約。（第二十七輪註：#2225 已合併並改寫這三處斷言，現行結果見 §3。）

**失敗追查**

- PR #2192 在 `3d8f0e5335` 的唯一失敗是 commit status `task-review-gate`（退修使任務回到 `in_progress`）。`CI` run `52466484623`（含 `product-db (0–2)`）、boundary `52466484554`、tooling `52466484532` 均為 success，自動部署依條件略過；沒有失敗的 job、attempt 或步驟可列。
- 收據 `c336c2b61fb49311`（220 通過、28 逾時、exit 1）保留為失敗紀錄。該收據之後，CLI、`shared/`、`modules/`、`tests/ops` 與 `uv.lock` 均無變動，本候選相對 `origin/dev` 也沒有任何產品程式差異；候選對該 CLI 子程序的唯一影響，是 `conftest` 設定的兩個 MLflow telemetry 旗標會被繼承。
- 逾時的等待點：28 筆都停在同一處，即 `run_inventory_cli` 以 `subprocess.run(..., timeout=45)` 啟動 `migrate --action inventory`（`tests/ops/test_assisted_listing_intake_migration.py:1667`）。該次 JUnit 未保留，收據只存最後 2000 字元，因此**絕對首個逾時案例名稱已無法取得**；收據中可辨識的最早案例是 `test_inventory_unknown_scope_history_not_hidden_by_selectors`。
- 以同一 CLI 只跑啟動（`--help`，不連資料庫）比較兩種環境，主機負載約 30（4 核）：

  | 環境 | 總時間 | 主執行緒 CPU | 等待分配 CPU | 結束碼 |
  | --- | --- | --- | --- | --- |
  | 基準（未設 telemetry 旗標） | 111.0 秒 | 12.5 秒 | 96.3 秒 | 0 |
  | 候選（繼承兩個旗標） | 105.4 秒 | 11.9 秒 | 91.5 秒 | 0 |

  兩者的等待點相同，都是排隊等 CPU，不是 SQL、鎖或網路；光是啟動就超過 45 秒。這說明高負載足以造成同樣逾時，且候選沒有增加啟動成本；它是事後量測，**不能證明當時 28 筆每一筆都是同一原因**。沒有放寬 45 秒限制，也不把該收據改記為通過。

**仍未完成（由其他卡或外部條件處理）**：PG16 合格標記現值未知（門檻 200）、同批來源與內容證明、具名獨立標記核准、正式模型放行、首版可執行回退，以及兩租戶正式報告、決策與 governance。來源收據契約由 `ODP-MODEL-READY-RECEIPT-ORIGIN-261227-DEV-2` 處理，view SQL 與盤點逾時由 `DEV-FIX-088C7968E3088C4F` 處理。**SiteScore 維持停用。**

**驗證**：commit 後對最終 SHA 重跑宣告兩檔、授權、governance、SiteScore release（含 `-p`）、PG16（含 `env -u`）、晉升 API contract 與 Intake migration；收據 ID、實跑／略過數及 CI 記於 PR 留言與 `.orchestrator/evidence/`，不寫入本檔以免自引用 SHA。

## 17. 第十七輪：繼承 `false` 旗標與 tracing 狀態復原（Claude）

- **接手與基準**：從第十六輪退回的 `5f502225b38a8cbdeda141cdb94a6fcd2b8c58a4` 接續，起始工作樹乾淨。先在基準 `68d7134da1fe` 完成修正（`4d84534257f32039bce12d10159e539267305348`）；驗證期間 `origin/dev` 前進，因此正常 merge `236504cee6ea7b2bf3cc18c31cbf7417d9658de3`（merge `6430c5943c2b2e888751543ab8ad6c1623b50d71`），無衝突，未 reset 或 force push。本輪改 README、`tests/conftest.py`、`tests/models/test_model_ready_receipt.py`；沒有修改產品程式或產品預設。

**問題 1：繼承的 `false` 旗標未被停用**

- **修改前重現**：全新環境，暫存 `HOME`／`XDG_CONFIG_HOME`，無 CI 變數，`MLFLOW_DISABLE_TELEMETRY=false`、`DO_NOT_TRACK=false`；阻止外連的哨兵經 `PYTHONPATH` 的 `sitecustomize` 在任何匯入前安裝。

  | 路徑 | 修改前 | 修改後 |
  | --- | --- | --- |
  | 直接匯入本檔 | telemetry 啟用、client 已建立，寫入 `mlflow/telemetry.json` | 停用、client 為空、零檔案 |
  | 普通 `pytest` 收集 | 寫入 `mlflow/telemetry.json` | 零檔案 |
  | `-p tests.models.test_model_ready_receipt` 收集 | 寫入 `mlflow/telemetry.json` | 零檔案 |

  修改前三條路徑**沒有**記錄到外連：MLflow 3.18.0 要等第一筆紀錄啟用 client 後才取設定。所以重現到的是「已啟用並寫檔」；外連能力另由下述對照案例證明。
- **修正**：既有的 `disable_mlflow_telemetry_for_tests()` 改為直接指定兩個旗標。**同類問題（退修未列）**：MLflow 內部的 `_MLFLOW_TESTING_TELEMETRY=true` 優先於兩個停用旗標，因此一併移除。
- **測試**：原首次匯入案例改為「普通 pytest 實跑、plugin 收集、直接匯入」乘以「旗標缺席、兩者皆 `false`、`false` 加內部開關」，共 9 例，每例核對零外連嘗試（含被吞掉的）與零設定檔。另加一個對照案例：不經 `tests/conftest.py` 時，同一哨兵確實看到 `telemetry.json` 與外連嘗試，證明零結果不是哨兵失效。原驗證執行器繼承旗標的情境獨立成一例。

**問題 2：fixture 清除外層 tracing 狀態**

- **修改前重現**：先放入 provider 與目的地哨兵，再呼叫 `mlflow.set_tracking_uri()`；呼叫後兩者都被清除。URI 改變時 setter 會執行 `mlflow.tracing.provider.reset()`，還原 URI 不會還原這些狀態。
- **修正**：`_local_learninghub_factory` 不再呼叫兩個 setter，改以 `monkeypatch` 直接把 tracking／registry 的程序設定與環境變數指向暫存 SQLite。內容移到同檔的 `_offline_learninghub`，fixture 只負責呼叫它，沒有第二套流程。
- **盤點**：全 repo（不含受保護路徑）呼叫 `set_tracking_uri`／`set_registry_uri` 的只有這一處；產品與其他測試都以 `MlflowClient(tracking_uri=…)` 建立 client，不會觸發 reset。
- **測試**：`test_offline_learninghub_preserves_outer_tracing_state` 共 4 例，涵蓋成功／例外，乘以 MLflow 的兩種 provider 模式。使用中與收尾後都核對：獨立與全域 provider、兩個初始化旗標、全域與 context 目的地、config 物件及 span processor、exporter 未被停止；收尾後另核對四個 URI 設定還原。實際建立 registered model、experiment、run 並讀回，證明兩端都用暫存 SQLite，外層哨兵資料庫未被建立。

**反向驗證**：在 scratch 副本逐一放回舊行為，新測試都會失敗——放回 setter，4 例全失敗；放回 `setdefault`，直接匯入的兩個 `false` 案例失敗；保留內部開關，該案例失敗。

**未涵蓋（交回 Supervisor）**：`modules/*/tests` 不在 `tests/` 底下，單獨執行時不會載入 `tests/conftest.py`。在相同的 `false` 環境收集 `modules/learninghub/tests`、`modules/avm/tests`、`modules/forecastops/tests`、`modules/sitescore/tests`，仍會寫入 `telemetry.json`。修正需要 repo 根層或各模組的 conftest，不在本卡 owned paths；CI 有 `CI` 變數，MLflow 會自行停用。執行這些測試時，請先在外層設定兩個旗標為 `true`。

**歷次清單複核**：§2 的實證與缺件、§3 的 v1 行為、§4 的接回順序（步驟 2→3→4 的內容證明、8a 報告身分、排隊與准入分界、步驟 9 治理前置）、§5 的負責人，以及 §8 的 PG16 命令，除下段的 view SQL 外，引用的產品程式在本輪基準沒有變動，結論不變。#2225（head `1154098b8eb2`）仍 OPEN；合併後，三處 v1 斷言須依 v2 重寫（第二十七輪註：已完成，見 §3、§27）。

**#2230 合併的影響**：#2230 於 2026-12-29T11:18:51Z 合併（merge `5ce4703ab81e`），改寫 `candidate_site_view` 的上游計算；`68d7134da1fe..236504cee6ea` 只有這一個產品檔變動。逐段比對，最後的 SELECT（含 `is_training_eligible` 的全部條件與排除原因）完全相同；上游改寫是否等價，由該卡的測試與審查負責，本卡沒有另行證明。

- 安裝摘要由 `b57c6778…` 變為 `aee60e21…`，`view_version` 字串不變。這正是 §4.2「版本字串相同，規則檔不一定相同」的實例，所以必須核對 `installer_sha256`。
- 依 §4.2 的重讀條件，以舊摘要讀回的計數不能沿用到安裝新版的環境。2026-07-25 的 0 筆原本就不可沿用，結論不變。
- §16 記載 #2230 為 OPEN，是當時的狀態。

**保留的失敗紀錄**：第十六輪本機收據 `c00e333e15f49922`（inventory 14 筆逾時）與 `5f053ea95e678fb2`（6 筆 setup error，本機內建 PostgreSQL 沒有 `postgis`）仍是失敗。獨立審查已核對同 SHA 的 CI：`product-db (2)` 實跑 248 筆 Intake migration，含 34 筆 inventory；`product-db (0)` 實跑 6 筆評分准入，均通過。CI 成功不改寫這兩份本機結果。本輪在 `4d84534257f3`（合併 #2230 之前）重跑的結果：

- 評分准入改用本機暫時的 PostGIS 16 容器，原 6 筆 setup error 的案例這次都實際執行並通過（共 31 筆，收據 `f8f206290f746f8e`）。
- inventory 選取兩次都失敗：第一次 34 筆中 12 筆（`b109d8f86cfe910e`，負載約 15–18），第二次 5 筆（`bfefdfe1eb7e57b9`，記有重試理由）。每一筆都是 CLI 超過寫死的 45 秒，沒有斷言失敗；兩次失敗的案例集合不同。沒有放寬逾時，也不當作通過。
- 同 SHA 的 CI `product-db (2)` 記錄 34 筆 inventory 全數通過。
- 同 SHA 的 CI run `52504890396` attempt 1 失敗於 `product-e2e-acceptance`：130 例中 1 例，`operator-shell-layout.spec.ts:2761` 的甘特圖按鈕對比。trace 顯示當時顏色是 `#bdbdbd`／`#5987ec`、字級 12.34px，即 CSS 過渡中的畫面（最終為白字／`#2563eb`、12px）。本分支沒有前端變更；修正屬 `ODP-P10-GANTT-VIEW-TOGGLE-CONTRAST-261227`。

**仍未完成（外部條件）**：PG16 合格標記現值未知（門檻 200）、同批來源與資料時點證明、具名獨立標記核准、正式模型放行、首版可執行回退，以及兩租戶正式報告、決策與 governance。本輪沒有讀取任何新的真實計數，**SiteScore 維持停用**。

**驗證**：commit 後對最終 SHA 重跑宣告兩檔、SiteScore release、PG16 inventory、評分准入、授權、governance 與晉升 API contract；Intake migration 的程式與測試在合併前後相同，最終 SHA 以 CI `product-db` 為準。收據 ID、實跑／略過數、退出碼、環境與 CI 記於 PR 留言，不寫入本檔以免自引用 SHA。

## 18. 第十八輪：libpq 端點、plugin 的 live-mode 設定與 Gate 2 條件（Claude2）

- **接手與基準**：從第十七輪退回的 `0a1dc3e9d1a543bddd3abb76fba7fe1b98bd3bd4` 接續，起始工作樹乾淨。正常 merge `origin/dev` `1159b5cddabd`（merge `06703c772`），無衝突，未 reset 或 force push。本輪改 README、`tests/conftest.py`、`tests/models/test_model_ready_receipt.py`，沒有修改產品程式。
- **新基準的影響**：`236504cee6ea..1159b5cddabd`（#2266，加盟主管報告稽核）沒有改 SiteScore、模型或 governance 流程，但在 `live_business_journeys.py` 插入程式。本文件對該檔第 2764 行之後的引用已逐一對回同一行內容並更新；`model_ready_views.sql` 的 SHA-256 不變。

**問題 1：PG16 臨時叢集仍會採用繼承的 libpq 位址**

- **修改前重現**：以只在本機 loopback 監聽、收到連線就關閉的哨兵埠，執行既有的 PG16 inventory 案例，不使用憑證，也不連外。

  | 繼承設定 | 修改前 | 修改後 |
  | --- | --- | --- |
  | `PGHOSTADDR`（加 `PGPORT`） | fixture 的第一筆管理連線就到哨兵，案例 error | 哨兵 0 次連線，案例通過 |
  | `PGSERVICE` 指向含 `hostaddr` 的 service 檔 | 同上 | 同上 |

- **修正**：`tests/conftest.py` 的 `intake_pg_server` 只在自行啟動叢集時，移除所有 `PG*` 變數，直到叢集停止、目錄刪除後才還原；啟動失敗或中途例外也會還原。明確傳入 `INTAKE_TEST_DATABASE_URL` 的路徑不變。
- **測試**：直接執行註冊的 fixture 函式，涵蓋位址、service 檔、兩者並存加例外三種情況。每次先證明同樣的連線參數確實會到哨兵，再核對建立資料庫、inventory、CLI 子程序、刪除資料庫及清理都在暫時叢集，哨兵 0 次連線、設定還原、目錄刪除。另有兩例：啟動失敗時還原設定，以及明確 DSN 仍採用指定伺服器且不啟動叢集。

**問題 2：release plugin 受外層 live-mode 設定影響**

- **修改前重現**：`ODP_REQUIRE_LIVE_DATA=true` 或 `ODP_PRODUCT_MODE=production` 時，`-p` 選取都在建立 `LearningHubService` 時就被 `requires an injected durable repository` 擋下，沒有跑到放行判定。`ODP_DEPLOY_ENV` 為 `production`／`staging` 及三者並存的情況，由新測試的對照步驟證明同樣被擋。
- **修正**：既有的 `_offline_sitescore_release_regression` 先套用同檔的 `_isolate_runtime_bindings`，再接上離線 LearningHub。只影響名稱含 `sitescore` 的案例，案例結束後還原；案例自己設定的合成 production 環境在其後生效，因此保留。
- **測試**：五種設定各一例，先證明未隔離時會被擋，再實跑原案例的放行拒絕，並核對未選取案例的設定與服務都不變。另以乾淨子程序走正式 `-p` 命令，在三項設定並存時執行兩個 `promote` 案例與一個 CLI 案例。

**同類問題（退修未列）**：把三項 live-mode 設定與 `PGHOSTADDR` 一起注入 §8 其他命令後：

| 選取 | 結果 | 處理 |
| --- | --- | --- |
| 地理契約、governance、PG16 inventory | 13、236、48 筆全數通過 | 不受影響 |
| 授權 | 21 筆中 11 筆失敗：稽核儲存要求正式 GCS 設定 | 測試檔不在本卡範圍，改由 §8 的 `offline` 在外層隔離 |
| 晉升 API contract | 收集時就 error：要求正式 PostgreSQL | 同上 |

兩者都是拒絕執行，沒有寫入或連外。README 的離線命令因此統一改用 `offline`，不再各自列出要清除的變數。

**問題 3：Gate 2 表不完整**（當時仍漏列版本必須相等、零營收規則與各期母體差異，第十九輪補正，見 §19）：§4.3 已依 `opening_outcome.py` 重寫，分列成熟標記數、三期預測配對覆蓋率、M6／M12 實際結果成熟覆蓋率、區間、P80、三期誤差與來源條件，並寫明各項分母，以及沒有成熟列時哪些項目有例外。沒有修改報表或產品契約。

**反向驗證**：移除 `PG*` 隔離時，位址、service、並存與啟動失敗四例都失敗；移除 plugin 的執行環境隔離時，五種設定都失敗。

**未涵蓋（交回 Supervisor）**：`tests/ops/test_assisted_listing_intake_migration.py` 的 `migration_pg_server` 自行啟動叢集，沒有 `PG*` 隔離。修正只需在該 fixture 沿用 `tests/conftest.py` 的 `_hide_inherited_libpq_settings`，但該檔不在本卡 owned paths；在修正前，請一律經 `offline` 執行。§17 所列 `modules/*/tests` 的 telemetry 缺口也仍未處理。

**仍未完成（外部條件）**：PG16 合格標記現值未知（門檻 200）、同批來源與資料時點證明、具名獨立標記核准、正式模型放行、首版可執行回退，以及兩租戶正式報告、決策與 governance。#2225（head `1154098b8eb2`）仍 OPEN，合併後三處 v1 斷言須重寫（第二十七輪註：已完成，見 §3、§27）。本輪沒有讀取任何新的真實計數，**SiteScore 維持停用**。

**驗證**：commit 後對最終 SHA 執行 §8 全部命令。收據 ID、實跑／略過數、退出碼與 CI 記於 PR 留言，不寫入本檔以免自引用 SHA。

## 19. 第十九輪：連線時區、Gate 2 完整判定與測試分母（Claude2）

- **接手與基準**：從第十八輪退回的 `67d809b0a3cf10ca09290ce315e53a65b4f58c3b` 接續，起始工作樹乾淨。`origin/dev` 仍是 `1159b5cddabd`，已包含在本分支，沒有需要合併的 commit。本輪只改 README 與 `tests/models/test_model_ready_receipt.py`，沒有修改產品程式、報表判定或准入規則。
- **來源身分**：`model_ready_views.sql` 的 SHA-256 重算仍為 `aee60e2196ce…`；本文件所有「檔案:行號」引用都存在於現行檔案範圍內。

**問題 1：同批資料選取沒有綁定連線時區**

- **重現**：在隔離 PG16 以正式 `PostgresEngine` 和 `PostgresModelReadySource`，對同一批 205 列、同一組帶時區界線，分別用資料庫預設 `UTC` 與 `Asia/Taipei` 讀取。逐列結果列於 §3 與 4.2。
- **修正**：4.2 的核對表、重讀條件、訓練對照，§2.2、步驟 2／3／4、4.1 與 §5 都加入有效 `TimeZone`。次日 `00:00Z` 的範例只在已證明為 `UTC` 時適用，未知或不同即停止。
- **同類問題（退修未列）**：快照 ID 會隨時區偏移改變；既有契約重驗不檢查時區，而且會拒絕只在讀取端臨時改時區的做法。兩者都已寫入 4.2，產品端的決定交回 §5 所列責任人。

**問題 2：Gate 2 判定不完整**

- **修正**：4.3 補上 `model_version` 必須等於 `candidate-site-view-v2`、配對營收總和為 0 時的 0／999 規則，並分開列出嚴格 90 日、M6、M12 三種母體。
- **測試**：沿既有的來源收據、評估、Gate 2 收據與驗證入口新增 14 例，沒有另建判定器：

  | 反例 | 結果 |
  | --- | --- |
  | 一致的 v1 來源，數值條件全過 | `MISSING_GOVERNED_LINEAGE`；驗證器也拒絕該收據。相同資料改為 v2 則通過 |
  | 三期各自的配對營收為 0 | 誤差 0 或 999。M6／M12 另放 50 筆有營收、無預測的列，證明未配對列不進分母 |
  | 100 筆只算 M6／M12 成熟的列沒有預測 | 配對覆蓋率 66.7% 不通過，實際結果覆蓋率 100% |
  | 同樣 100 筆，預測誤差很大 | 只有該期誤差不通過，90 日誤差仍合格 |
  | 70 筆嚴格成熟列還沒走到該期 | 實際結果覆蓋率 65% 不通過，配對覆蓋率 100% |

  合成資料即使通過 Gate 2，SiteScore 仍在停用清單內。

**反向驗證**：只在記憶體中改動產品程式，五種改動都使對應測試失敗：取消版本相等檢查、把 999 改為 0、M6 實際結果改用 M6 成熟列計數、M12 配對改用嚴格 90 日分母、選取 SQL 改為固定以 UTC 換算日期。

**問題 3：測試分母與本機／CI 差異**

- 第十八輪宣告兩檔的收據 `e2f7fcf2f83eca78` 只記退出碼與輸出尾段，送審時也沒有寫明 JUnit 位置，審查者因此無法核對 146 筆。本輪在當時的暫存目錄找到原檔（SHA-256 開頭 `5a9d5bb432516d47`，產生時間與收據相符）：實跑 146，失敗、錯誤、略過都是 0。這只補證 `67d809b0a3`，新 SHA 另行重跑。本輪起，每條命令的 JUnit 位置、雜湊與計數都列在 PR 留言。
- 第十八輪本機 inventory 的 15 筆失敗（收據 `b28474347c316ec1`，exit 1、1923.022 秒）保留為失敗。原始 JUnit 實跑 34、失敗 15，15 筆的訊息都是 CLI 子程序逾時。原因是 `tests/ops/test_assisted_listing_intake_migration.py:1667` 對該子程序設定 45 秒上限，當時 4 核主機負載約 15–19。
- 同一 SHA 的 CI run `52541733466` 已重新下載 `product-db (2)` 的原始 JUnit 核對：Intake migration 實跑 248 筆，其中 inventory 34 筆，失敗、錯誤、略過都是 0，單筆最長 16.0 秒。這證明該 SHA 在 CI 通過，不改變本機失敗的紀錄。

**仍未完成（外部條件）**：目標環境的有效 `TimeZone`、PG16 合格標記現值（門檻 200）、同批來源與資料時點證明、具名獨立標記核准、正式模型放行、首版可執行回退，以及兩租戶正式報告、決策與 governance。#2225（head `1154098b8eb2`）仍 OPEN，合併後三處 v1 斷言須重寫（第二十七輪註：已完成，見 §3、§27）。本輪沒有讀取任何真實計數或目標環境設定，**SiteScore 維持停用**。

**驗證**：commit 後對最終 SHA 執行 §8 全部命令。收據 ID、JUnit 計數、退出碼與 CI 記於 PR 留言，不寫入本檔以免自引用 SHA。

## 20. 第二十輪：PG16 裸宣告隔離、Gate 2 正式報表與 `full`／`LIVE` 治理分流（Antigravity4 協助租約；原負責人 Claude2）

- **接手與基準**：依 Orchestrator 裁定 v108 協助租約，沿 `task/ODP-SITESCORE-ACTIVATION-READINESS-261227` 從 `6cd0c76a9c5a74363690d1d4642fcb41f63b5be5` 接續 PR #2192（不改原負責人 Claude2），起始工作樹乾淨。`git fetch origin dev` 確認 `origin/dev` 仍為 `1159b5cddabd20ef75854038305b0b2706fc83b8`（0 behind / 38 ahead，無須 merge），`model_ready_views.sql` SHA-256 仍為 `aee60e2196ceb380b579ea429213ec87d0686555a337ca8e4f945d6f9b313c74`。僅修改三份允許檔案（`tests/conftest.py`、`tests/models/test_model_ready_receipt.py`、本 README），不改產品程式、契約或正式環境。

**問題 1：PG16 裸宣告選取隔離與 DSN 保證更正**

- **修改前重現**：以本機 loopback TCP 哨兵同時注入合成 `INTAKE_TEST_DATABASE_URL`、`PGHOSTADDR`、`PGPORT` 與 `PGSERVICE`／`PGSERVICEFILE`，執行未包裝 `offline` 的裸宣告選取（`-k test_pg16_session_time_zone_changes_the_selected_first_and_last_day`）：退出碼 `0`、**哨兵命中 `1` 次**、JUnit 2 筆全數 `skipped`（`INTAKE_TEST_DATABASE_URL unreachable`）。
- **修正**：在 `tests/conftest.py` 抽取共用的 `_ephemeral_intake_pg_server`（同時隱藏 `PG*` 與 `INTAKE_TEST_DATABASE_URL`，`server = None` 防護確保啟動失敗亦清理 `data_dir` 並還原環境）與 `_scratch_intake_database`，讓 `intake_pg_server`（保留其他測試明確 DSN 能力）與新增的 `isolated_intake_pg_server`／`isolated_intake_blank_db`（module-scoped，跳過 DSN 讀取）共用同一生命週期，移除重複流程。本卡兩組時區案例改綁 `isolated_intake_blank_db`。
- **測試與文件更正**：新增裸宣告子程序哨兵測試（攔截非 `AF_UNIX` 連線，斷言哨兵 0 次命中、2 筆實跑 0 失敗／錯誤／略過）、`isolated_intake_pg_server` 正常／異常退出還原與暫存目錄刪除測試，以及明確 DSN 缺乏 `hostaddr=` 時仍跟隨繼承 `PGHOSTADDR` 的對照案例。§8 已更正 DSN 端點保證說明。

**問題 2：Gate 2 預測來源驗證、正式報表入口與時效差異**

- **測試與報表實跑**：將 `_gate2_report` 接上既有正式報表入口 `product_ops/modeling/sitescore_outcome_benchmark.py:write_evidence_markdown` → `evaluate_sitescore_gate2_receipt_for_report`，逐列核對輸出 Markdown 與結構化分項判決完全一致，並重驗跨版（`v1` vs `v2`）、零營收配對（`0.000`／`999.000`）、M6／M12 不同母體。另新增：(1) 權威來源／registry、attestation／provider、雜湊與逐列 `(entity_id, prediction_as_of, model_version, horizon_code)` 綁定（重複、缺配、`prediction_as_of != opened_on`；兩種來源的雜湊要求不同，第二十二輪已分列，見 §4.3）；(2) 單筆畸形區間（缺 `p10/p90`、負界線、倒置、`p50` 越界）在覆蓋率 99.5% 或 100%（逐例見 §4.3）下仍導致 `MALFORMED_INTERVAL_BOUNDS` 與報表 `REJECTED_GOVERNED_DISABLED`／`MISSING_GOVERNED_LINEAGE`；(3) 空母體、僅 90 日成熟及零配對在正式報表顯示 `UNVERIFIED (NO_MATURE_LABELS)`／`UNVERIFIED (NO_MATCHED_PREDICTIONS)`（非 `PASS`）；(4) Gate 2 時效邊界（30 日／未來 300 秒）vs model-ready v1 不檢查時效。
- **文件補齊**：§4.3 已補上述預測來源、單筆區間、時效差異及正式報表分項判決說明，SiteScore 維持停用。

**問題 3：`full`／`LIVE` 與 Dev `SIMULATED` 治理交接分流**

- **文件更正**：全面搜尋 README 治理命令與交接文字，移除將 Dev `SIMULATED` 或 Dev 專用 `acceptance-prerequisite-counts.json` 接往 `full` release 的指示。§2.2、§4（步驟 8／9）、§4.4 與 §5 已分列正式驗收（`full`／`LIVE`、`LIVE` scope、兩租戶逐筆終態讀回、`check_live_e2e_gate.py` → `verify_receipt`；明記缺件，禁止實跑）與 Dev 診斷（僅限 `dev-admin`／`SIMULATED`）。
- **測試**：新增 `test_governance_full_release_rejects_simulated_and_requires_live_binding`，沿既有 `ReleaseBinding`、`parse_scope`、`run_journeys`、`verify_receipt` 驗證 `full` 拒絕 `SIMULATED`（`preflight:simulated_isolation`、0 筆寫入）、要求 `LIVE` scope 及 `business_journeys:evidence_class` 拒絕 `SIMULATED` 收據。

**保留歷史逾時紀錄與外部缺件**

- 先前 `6cd0c76a9c5a` 的本機 Intake inventory 收據 `f4574c83583e4c0b`（exit 1、34 筆中 18 筆原 CLI 45 秒逾時）與同版 CI `product-db (2)`（run `52574850446`、migration 248 筆含 inventory 34 筆全數通過、0 略過）維持分別記錄，不改記為本機通過。
- **仍未完成（外部條件）**：目標環境有效 `TimeZone`、PG16 合格標記現值（門檻 200）、同批來源快照／內容證明、具名獨立標記核准、正式模型放行與首版可執行回退、同版 `full` manifest／`LIVE` scope 授權及兩租戶正式決策終態與 governance。**SiteScore 維持停用。**

**驗證**：最終 commit 後對 exact HEAD SHA 執行原宣告兩檔（`task_verification.py run`）、裸宣告 PG16 哨兵對照、相關 Gate 2／PG16／授權／治理／release／migration 回歸；完整收據 ID、退出碼、耗時、JUnit 路徑／雜湊／計數及新 CI 連結記於 PR #2192 留言與 canonical 送審紀錄，避免文件自引用 SHA。

## 21. 第二十一輪：負責人接回、同步基準與送審（Claude2）

- **接回**：第二十輪的提交 `21a49ec30cdd` 當時只在本機，未推送。其父提交就是遠端的 `6cd0c76a9c5a`，工作樹乾淨，三檔都在允許範圍內，因此原樣保留並接續，沒有重設或重套。
- **基準**：正常 merge `origin/dev` `b5f88a072368`（#2273），得到 `71b46d2e3055`，無衝突。這次進來的只有 `apps/web` 與 `tests/e2e/*.spec.ts`，沒有改到本文引用的 Python 程式，行號不變。
- **複核第二十輪後的修正**：
  - §4.4 的正式 `full`／`LIVE` 指令原本帶 `--journey governance`，但正式驗收要求六個流程都在同一份收據（`live_business_journeys.py` 的 `business_journeys:complete_selection`），照原指令執行不可能通過。現已移除該選項，測試也加上只選 governance 會被這一項拒絕的斷言。
  - registry 證據的兩個反例原本只斷言「無效」，現在分別核對拒絕原因：預測收據雜湊不符、缺少指定的模型版本。
  - 修正第二十輪留下的三處 `ruff` 錯誤（匯入排序與未使用的匯入）。
- **仍未完成**：與 §20 所列外部條件相同，本輪沒有取得任何一項。**SiteScore 維持停用。**

**驗證**：對最終 SHA 的收據、JUnit 計數、退出碼與 CI 記於 PR 留言，不寫入本檔。

## 22. 第二十二輪：首次決策順序、六組副作用與來源分層（Claude2）

- **基準**：從 `0d27873e68c5` 接續，工作樹乾淨。正常 merge `origin/dev` `b1a6430c0ab1`（#2212），得到 `f2724edf0d71`，無衝突。這次進來的檔案不含本文引用的產品模型程式、`live_business_journeys.py` 或 `check_live_e2e_gate.py`；`deploy_cloud_run_waji.sh` 有改動，本文行號以新基準為準。
- **範圍**：只改本檔與 `tests/models/test_model_ready_receipt.py`。`tests/conftest.py`、產品程式與判定規則不變。

| 退修 | 處理 |
| --- | --- |
| 1. 首次決策有循環前提 | §4.4 新增階段 A／B／C，寫明每個 ID 何時產生；步驟 8／9、共用清單、scope 表與 §5 一併改為分階段。授權、人員、範圍與讀回能力仍須在首次寫入前備妥 |
| 2. 六流程的副作用界線 | §4.4 列出六組的必填紀錄、順序與寫入，寫明檢查是逐組進行；所有「零異動」說法都限定在該組。正式判決改為核對 `full_acceptance.status == "PASSED"`，並附指令 |
| 3. Gate 2 來源與報表混用 | §4.3 分列收據與 registry 的雜湊、筆數與 `store_id` 配對，並寫明附 manifest 的報表不讀 registry。五種單筆異常改為逐例列出分子與分母；§3、§20 的重複摘要同步更正 |

**另外查到的事項**

- run `52638365320` 的盤點已從原始 log 核對，分列於 §2.1：能證明 Dev 模擬資料當時 765 筆都不合格、合格且具標記 0 筆；不能證明不合格列原本有沒有標記，也不能證明真實標記數。
- `full` 部署腳本與步驟 7／9 的先後順序衝突（§4.4「正式判決」、§5）。
- 不附 manifest 的 Gate 2 報表可能沿用收據宣告的 `PASSED`（§4.3）。

**測試**

- 五種異常各自斷言有效上下界筆數與成熟列數（199／200 或 200／200），且都失去 lineage 並被報表拒絕。先前只斷言「≥ 0.70」，分不出這兩種情況。
- 來源層補上 registry 只需一個有效雜湊、可省略宣告筆數、實際筆數仍須相符，以及 `store_id` 配對。
- 新增 `test_gate2_manifest_report_needs_the_receipt_not_registry_evidence`：同一結果只有 registry 時被報表拒絕，附上收據或列內收據後才接受。
- 新增 `test_full_live_governance_refusal_leaves_the_other_five_journeys_running`：沿既有離線替身重現單組拒絕、其他五組照常寫入，以及 gate 預設結束碼 0 但完整驗收為 `BLOCKED`。

**保留的失敗紀錄**：上一版 `0d27873e68c5` 的 PG16 選取在本機失敗兩次（收據 `c6acff56386b0f8f`、`0216c78f96d90ea7`，都是 exit 1）。兩次都是 `test_postgresql_inventory_timeout_fails_and_leaves_connection_settings_alone` 在 150 毫秒的查詢上限下，連查欄位清單都逾時。這兩筆仍算失敗；同版 CI 通過該案例，兩者分開記錄。沒有修改該測試或它的時間上限。

**仍未完成（外部條件）**：真實來源的 PG16 合格標記數（門檻 200）、同批來源與時點證明、具名獨立標記核准、正式模型放行、首版可執行回退、六組 `full`／`LIVE` 同版授權，以及兩租戶正式決策與 governance。**SiteScore 維持停用。**

**驗證**：對最終 SHA 的收據、JUnit 位置與雜湊、實跑與略過數、耗時、退出碼及 CI 記於 PR 留言，不寫入本檔。

## 23. 第二十三輪：正式驗收參數、候選產生時序、請求分類與盤點用語（Claude2）

- **裁定**：Supervisor 對 v118 的裁定（2026-12-30）。只修本檔與其中各摘要；不增加測試、不另建驗證器、不重做已核銷的案例。
- **基準**：從 `1baafe595733` 接續，工作樹乾淨。正常 merge `origin/dev` `4a70a48a6e98`（#2261），得到 `02e13601c09f`，無衝突。進來的只有另一張卡的證據文件，沒有程式變更；`model_ready_views.sql` 的 SHA-256 仍為 `aee60e21…`。

| 退修 | 處理 |
| --- | --- |
| 1. 正式驗收指令缺必填參數 | §4.4 的 gate 指令補上部署環境、worker job、區域、專案與時限，並列出每個參數、權杖與角色的正式來源，以及缺少時的結果。SHA、manifest、收據、`--require-full-acceptance`、報告判讀與首次部署衝突保留 |
| 2. 首次交接的循環前提 | 送晉升前只核對授權、Intake、listing、來源與預期快照；候選實際快照改列為核准後由 `enqueue` 與 worker 核對。候選範圍改為先核對授權涵蓋面，候選 ID 產生後再逐人確認；`sources` 讀回資格提前到階段 A；唯一性、`decision_version` 與期間在階段 C 綁定及簽核前核對，並與原生決策的 `version` 分開。步驟 8／9、階段表、共用清單、scope 表與 §5 同步 |
| 3. 請求分類 | §4.4 逐組列出 GET／POST、預期被拒與預期落地的筆數。跨租戶探測只有 governance 是 POST，另有三筆匯出探測；`business_writes` 是送出數，不是落地數 |
| 4. 盤點用語 | 全文統一為「765 筆不合格、合格且具標記 0 筆」，並寫明無法判定不合格列原本有沒有標記 |

**離線核對**（沒有連線到任何環境，也沒有使用真實憑證）

- 從本檔取出 gate 指令，在 shell 以合成值展開後交給正式 `parse_args`：參數集合包含部署腳本使用的全部參數，設定檢查全部通過。拿掉 `--expected-deployment` 後，只有 `config:expected_deployment` 不通過，沒有送出任何 HTTP 請求或 worker 執行。既有 `test_expected_deployment_has_no_production_default` 通過。
- 請求分類表以既有六流程離線替身逐筆記錄，總數與收據的 `requests` 相同。

**保留的失敗紀錄**：`0d27873e68c5` 的兩次 PG16 逾時（`c6acff56386b0f8f`、`0216c78f96d90ea7`）仍是失敗，見 §22。

**仍未完成（外部條件）**：真實來源的 PG16 合格標記數（門檻 200）、同批來源與時點證明、具名獨立標記核准、正式模型放行、首版可執行回退、六組 `full`／`LIVE` 同版授權，以及兩租戶正式決策與 governance。**SiteScore 維持停用。**

**驗證**：對最終 SHA 的收據、JUnit 位置與雜湊、實跑與略過數、耗時、退出碼及 CI 記於 PR 留言，不寫入本檔。

## 24. 第二十四輪：逐人授權、末段失敗與登入副作用（Claude2）

- **裁定**：Supervisor 對 v123 的裁定（2026-12-30）。只修本檔與其中各摘要；不新增測試、不改產品。
- **基準**：從 `97e6c01ae1c2` 接續，工作樹乾淨。正常 merge `origin/dev` `2d40837611dc`（#2244），得到 `2747066f9017`，無衝突。進來的是 Playwright 收據、`check_live_production_data.py` 與 `shared/infrastructure/persistence/__init__.py` 的延遲載入；本文引用行號的檔案都沒有變動。

| 退修 | 處理 |
| --- | --- |
| 1. 階段 A 的 `sources` 讀回人漏一層模組授權 | §4.4 階段表、共用清單、步驟 9 讀取清單、§2.2、§4 步驟 8 與 §5 都改為逐人核對雙模組與範圍，並附模組與範圍組合的實際結果（角色組合的說法由 §25 更正） |
| 2. 末段失敗與政策探測判讀 | §4.4 改正「中途失敗時會較少」；`policy_rejected` 與 10 筆預期被拒分開，另列 `policy_outcome` 判讀表 |
| 3. 登入拒絕點與副作用 | §4.4 把帳號／操作密碼與初始密碼分列，新增 staging 登入四種情況（適用範圍由 §25 限定）；gate 的寫入與六組計數分開列 |

**逐人、逐階段、逐副作用核對**：原表已併入 §4.4。階段 A、B 的人員見「共用兩租戶前置清單」，請求與副作用見「正式呼叫對照表」。

**同類問題，退修未列但一併修正**

- 步驟 9 的 `ledger` 也要求雙模組與 `audit:VIEW`；`exports` 與 `evidence-packages` 的內層條件比路由多，不符時只會少列。原文只寫了路由的權限。
- gate 的 worker 可能執行不只一次；原文寫成一次（也可能是零次，見 §25）。
- gate 的版本、就緒或 worker 檢查不通過，不會擋下後面的登入與改密碼。

**離線核對**（合成資料與既有替身，沒有連線到任何環境，也沒有使用真實憑證；探測程式不在提交內）

- `sources`：沿既有步驟 8 隔離案例產生兩租戶各一筆終態決策，再以五種模組／範圍組合讀取。
- 六組：全部通過、政策讀回狀態錯誤、政策回應不完整、政策請求 503、政策成功後稽核失敗，都是 21 筆、4 次觸發；Intake 決定讀回失敗為 20 筆、3 次觸發。
- 登入：四種情況各記錄全部 `POST` 與 worker 執行次數；缺帳號與缺操作密碼分開驗，兩者都是 0 筆請求、0 次 worker。

**保留的失敗紀錄**：`0d27873e68c5` 的兩次 PG16 逾時（`c6acff56386b0f8f`、`0216c78f96d90ea7`）仍是失敗，見 §22。

**仍未完成（外部條件）**：真實來源的 PG16 合格標記數（門檻 200）、同批來源與時點證明、具名獨立標記核准、正式模型放行、首版可執行回退、六組 `full`／`LIVE` 同版授權，以及兩租戶正式決策與 governance。**SiteScore 維持停用。**

**驗證**：對最終 SHA 的收據、JUnit 位置與雜湊、實跑與略過數、耗時、退出碼及 CI 記於 PR 留言，不寫入本檔。

## 25. 第二十五輪：單一對照表、停止點、認證計數與權限聯集（Claude2）

- **裁定**：Supervisor 對 v128 的裁定（2026-12-30）。只修本檔與其中各摘要；不新增測試架構、不改產品。
- **基準**：從 `08f5a29f6428` 接續，工作樹乾淨。`origin/dev` 仍是 `2d40837611dc`，已包含在本分支，不需要新的 merge。

| 退修 | 處理 |
| --- | --- |
| 1. 政策請求送出與落地 | §4.4 新增「正式呼叫對照表」，計數一律寫成送出前加上。Intake 決定讀回先失敗是 20／3；最後的政策 `POST` 回 503 或內容不完整是 21／4，落地不明，按 `correlation_id` 查證且不重送。刪除「某一筆正式寫入停下時會較少」 |
| 2. 認證請求與登入 | `auth_requests` 改為按認證路徑計算，含 `GET /auth/session`；governance 四次登入共八次。expansion 的 Playwright 登入另列，不經 `LedgerHttp` |
| 3. worker 與管理員登入 | worker 改為零次、一次或多次，列出再次執行的條件（`attempts=1` 與批次的關係、檢查不通過時是否返回，由 §26 更正）。登入表限定為只有 `platform_admin` 且其他條件正常；讀取角色另有 4 筆預期 `403` 的業務 `POST` |
| 4. 階段 A 權限與階段 C 匯出人 | 階段 A 改看角色權限聯集，合格的兩角色組合有六種，`auditor`＋`expansion_user` 是其中之一。指定的兩組匯出人只列為階段 C 的治理要求，不擴權 |

**同類問題，退修未列但一併修正**

- 不只政策探測，**每一組**停在最後一筆寫入時，合計都是 21／4。明細一逐筆列出 21 個停止點。
- expansion 的畫面檢查失敗時，送審與核准都不會送出，合計 19／4。原文沒有這個停止點。
- 初始密碼缺件的說明原本寫「worker 照常執行」；worker 也可能是零次。
- §24 的逐人核對表與 §4.4 重複，已併入 §4.4。

**離線核對**（合成資料與既有替身，沒有連線到任何環境，也沒有使用真實憑證；探測程式不在提交內）

- 六組：把 21 筆寫入逐一改回 503，另加政策先落地再回 503、201 內容不完整、隔離狀態錯誤、Intake 決定讀回失敗、稽核失敗與畫面檢查失敗。替身收到的寫入筆數每次都等於收據計數。
- 認證：六組共 34 次，17 次 `POST /login` 與 17 次 `GET /auth/session`；瀏覽器檢查只在 expansion 執行 1 次，不在其中。
- 權限：列舉所有單一角色與兩角色組合，再以正式 `sources` 在兩租戶逐一讀取。
- gate：worker 零次的六種情況中，除了設定檢查不通過，其餘五種都照樣完成登入與改密碼。另驗再次執行的各項條件，以及兩種讀取角色。

**保留的失敗紀錄**：`0d27873e68c5` 的兩次 PG16 逾時（`c6acff56386b0f8f`、`0216c78f96d90ea7`）仍是失敗，見 §22。

**仍未完成（外部條件）**：真實來源的 PG16 合格標記數（門檻 200）、同批來源與時點證明、具名獨立標記核准、正式模型放行、首版可執行回退、六組 `full`／`LIVE` 同版授權，以及兩租戶正式決策與 governance。**SiteScore 維持停用。**

**驗證**：對最終 SHA 的收據、JUnit 位置與雜湊、實跑與略過數、耗時、退出碼及 CI 記於 PR 留言，不寫入本檔。

## 26. 第二十六輪：中途讀回、只記錄的檢查與批次計數（Claude2）

- **裁定**：Supervisor 對 v131、v132 的裁定（2026-12-30）。只修本檔 §4.4、對應明細與同檔摘要；不新增測試、不改產品。
- **基準**：從 `c5ebd79169cb` 接續，工作樹乾淨。正常 merge `origin/dev` `05c50890f2ff`（#2277），得到 `20535d6b24f9`，無衝突。進來的是 `heatzone_training_view` 的 SQL、它的量測腳本與三份測試。`candidate_site_view` 的定義與本文引用的行號都沒有變，但 `model_ready_views.sql` 的 SHA-256 由 `aee60e21…` 變成 `6e44fe58…`；現行值與歷史值分列於 §4.2。舊收據不跨版沿用。

| 退修 | 處理 |
| --- | --- |
| 1. 中途讀回與末筆政策請求 | 對照表第 7 列加入 expansion 的兩次中途讀回；第 9 列分開 intake 與其他五組；第 10、11 列與明細二分開「已計數」「已建立」「已隔離」。刪除「讀回失敗都是 21／4」的概括 |
| 2. 管理員檢查與實際返回 | 第 16 至 18 列更正，新增第 19 列；明細四新增「檢查不通過，不一定會停」表與送出順序 |
| 3. 重播、`attempts` 與批次 | 第 13 至 15 列與明細三重寫；補上 `next_batch` 與各種結束方式；刪除「`attempts=1` 就只有 1 次」 |

**離線核對**（合成資料與既有替身，沒有連線到任何環境，也沒有使用真實憑證；探測程式不在提交內）

| 停止點 | 結果 |
| --- | --- |
| expansion 求解後讀回 503／送審後讀回 503 | 19／4、20／4 |
| intake 決定的讀回失敗 | 20／3，`policy_outcome` 為 `null` |
| 其他五組的結尾讀回失敗；AdLift 工作失敗 | 都是 21／4 |
| 政策 `POST` 回 503；201 但沒有內容 | 21／4，沒有 `submission`；原決定的稽核仍然通過 |
| 政策已建立，但讀回 503 | 21／4，有 `submission`，`durable` 為 `false` |
| 初始管理員的 session 對不上帳號、稽核紀錄缺少，或兩者同時 | 跨租戶 `POST` 1 筆、登出 2 筆，照樣送出 |
| 帳號清單 503；API 身分的租戶不符 | 跨租戶 `POST` 0 筆、登出 0 筆 |
| 讀取角色的 session 對不上帳號，或缺角色授權稽核 | 跨租戶 `POST` 0 筆、登出 0 筆 |
| 首次登出 503；表單登入 503 | 前者仍送兩次表單登入與第二次登出；後者沒有第二次登出 |
| 檢查工作第一次 503，或 202 但內容無效／重播 503 | `POST` 1 筆／2 筆；worker 都是 0 批 |
| 前面有 8 筆工作（既有測試） | 3 批，最後是 `succeeded`／1 |

**保留的失敗紀錄**：`0d27873e68c5` 的兩次 PG16 逾時（`c6acff56386b0f8f`、`0216c78f96d90ea7`）仍是失敗，見 §22。

**仍未完成（外部條件）**：真實來源的 PG16 合格標記數（門檻 200）、同批來源與時點證明、具名獨立標記核准、正式模型放行、首版可執行回退、六組 `full`／`LIVE` 同版授權，以及兩租戶正式決策與 governance。**SiteScore 維持停用。**

**驗證**：對最終 SHA 的收據、JUnit 位置與雜湊、實跑與略過數、耗時、退出碼及 CI 記於 PR 留言，不寫入本檔。

## 27. 第二十七輪：收據 v2 敘述接回（Antigravity，`ODP-MODEL-READY-RECEIPT-ORIGIN-261227`）

- **裁定**：Supervisor 對 `ODP-MODEL-READY-RECEIPT-ORIGIN-261227` 的裁定 v9（2026-12-31）。#2225 只交付收據程式與測試，沒有同步由本卡持有的這份說明，以致本檔仍把 v1 寫成現行行為。本輪只改本檔，不改產品程式、測試或 7 月收據；獨立審查 Codex。
- **基準**：分支 `task/ODP-MODEL-READY-RECEIPT-ORIGIN-261227` 從 `origin/dev` `221e349431d9` 建立（含 #2225 合併 `92a7e340f3d9`、#2287 合併 `155c7d0fe3b3`），起始工作樹乾淨。
- **接手與同步（Claude，2026-12-31）**：Antigravity 的候選 `fbc7d9f37c2c` 沒有通過的驗證收據（一次選到 CPython 3.14 而無法安裝 `pgserver`，一次逾時 3600 秒，一次只留下空白紀錄），現由 Claude 接手送審。已正常 merge `origin/dev` `4082ae5b032d`（#2271、#2289），這兩個 PR 沒有改收據程式、`model_ready_views.sql` 或收據測試，所以本檔以 `221e349431d9` 為準的收據敘述與行號不變。接手時抽查了安裝檔與 7 月收據的 SHA-256、`storage.py`／`model_ready_receipt.py`／`model_ready_views.sql` 的主要引用行段，以及 `receipt_release_refusal` 的呼叫端，均與程式相符。
- **依據**：逐項對照實際程式與測試，不依舊報告：`models/model_ready/storage.py`（`ModelReadyInventory.measurement_status`／`to_dict`、`from_database_url`、`receipt_snapshot`、`inventory`）、`product_ops/modeling/model_ready_receipt.py`（`build_receipt`、`write_receipt`、`main`）、`models/shared_ml/model_ready_receipt.py`（`validate_model_ready_receipt`、`receipt_release_refusal`）、`models/shared_ml/production_contracts.py`、`production_runtime.py`、`current_model_admission.py`、`delivery_toolchain/e2e/check_live_e2e_gate.py` 的 `receiptEvidence` 核對（#2256），以及 `tests/models/test_model_ready_receipt.py`、`tests/models/test_model_ready_receipt_origin.py`。

下表與其後各輪退修紀錄是歷輪起草紀錄，保留原文；其中與現行 §3 R1–R14 不同的用語（例如「失敗不留檔」）已由 §3 取代，以 §3 為準。

| 位置 | 原敘述 | 處理 |
| --- | --- | --- |
| §3 開頭（原第 81 行） | writer／loader 仍是 v1，#2225 未合併 | 改為 v2 現況；寫明內附 v1 未變、停用狀態相同，以及未對應服務改為直接拒絕 |
| §3 行為表（原第 86–90 行） | 版本不符寫 0；載入不比對版本；沒有來源欄位；v1 收據沒有安裝摘要 | 改寫並新增：未查詢與實查為零（以 `measurement_status` 判讀）、版本不符、拒絕產生、統計沒有計數、`PARTIAL`、載入／放行／來源證明分層、安裝摘要與收據相等條件、同一快照與時鐘、來源摘要與 `row_scope`、缺欄位由哪一層拒絕、v2 一律拒絕放行與下游、不覆寫／失敗不留檔／顯式時限範圍 |
| §3 測試表（原第 106、107、113、115、116、117 行與 Gate 2 第 7 點） | 以 v1 收據描述結果 | 依現行測試的實際斷言改寫，另附 `test_model_ready_receipt_origin.py` 摘要 |
| §1、§2.1、§2.2 | 內附收據未標版本；Dev 讀數「不是 v1 收據」；缺件未說明 v2 能記什麼 | 標明內附為 v1 歷史證據；改為不是 model-ready 收據；補 v2 不記 `TimeZone`、沒有內容證明 |
| §4.1 `generate`（原第 161 行） | 可能套用 migration | 改為 `bootstrap=False`、同一快照讀取，並列出仍不能交給操作人的原因 |
| §4.2（原第 185 行、核對表、重讀條件、原第 238 行） | v1 `build_receipt`；v1 capability 沒有安裝摘要；兩時區 v1 收據相同 | 改為 v2 欄位與核對方式（含 `measurement_status`、重算摘要非簽名、收據相等限定條件與來源證明判讀）；新增「來源類別」列與重讀條件第 8 項；安裝摘要現值改為 #2287 之後的 `5699546c…`，`6e44fe58…` 列為歷史 |
| §4.3 時效表 | 只寫 model-ready v1 | 改為 v1、v2 都不檢查收據年齡，v2 另查資料期間 |
| §5 | 沒有 | 新增「是否、何時以 v2 收據取代內附 v1」 |
| 行號 | `storage.py`、`model_ready_views.sql`、`model_ready_receipt.py` 的舊行號 | 依 `221e349431d9` 更新。`model_ready_views.sql` 因 #2287 整段後移 3 行，引用的每一段都逐段比對內容相同 |
| §9 至 §19 的歷史紀錄 | #2225 OPEN、合併後須重寫 | 保留原文，只在各處加「第二十七輪註」 |

搜尋全檔的方法：以 `v1`、`v2`、`#2225`、`schema`、`未合併` 逐筆列出，再對照 loader 與測試判斷是否仍描述現行行為；不只改交接列出的第 81、86、88、89、107、113、115、116、161、185、238 行。`candidate-site-view-v1`、`sitescore.decision.v1`、`schema_version: 3` 等其他契約的版本字樣不屬收據，未改。

- **第一次退修修訂（Antigravity2，2026-12-31，裁定 v26）**：對 `6da58a16d04a36eef922bb0971d22be4632a4dce` 修訂四類敘述：(1) 計數先看 `measurement_status`；(2) 收據相等只限固定欄位的合成對照；(3) 分開載入、放行與來源證明，並寫明完整性驗證是重算摘要而非簽名；(4) 顯式時限只涵蓋部分查詢。只改本檔。其中 (1) 對 `PARTIAL` 與安裝摘要的說法、(3) 對 loader 拒絕條件的說法與程式不符，已由第二次退修更正；四類內容現在都併入 §3 R2、R4、R5–R9、R12。

- **第二次退修修訂（Antigravity，2026-12-31，裁定 v29）**：從 `2597154ecf578a9588f5a63234a37dd77b7a2512` 續作，正常 merge `origin/dev` `ddc0ceb1a7cb`（merge `4dcb275d61`，無衝突，未 reset 或強推）；`221e349431d9..ddc0ceb1a7cb` 沒有改收據程式、`production_contracts.py` 或收據測試，行號沿用。只改本檔。
  - **集中規則**：收據規則只在 §3「收據規則（R1–R14）」完整寫一次；§3 測試表、§4.1、§4.2、第 5 節與本節改為引用規則編號，刪除原本分散在 §3 行為表、§4.2 開頭與核對表、本節「v2 契約重點」與接回注意事項中的重複敘述。
  - **四項更正**：(一) registry 摘要缺失或無效時在查詢前回 `NOT_QUERIED`；統計缺 `eligible_count` 或 `labeled_count` 是 `MODEL_READY_INVENTORY_COUNTS_UNREADABLE`；`PARTIAL` 只指兩個主要計數已取得、但附加計量或替代來源的安裝摘要未知（R2–R4）。(二) 來源與播種只是 loader 的兩項檢查，schema、版本、計量與完整性各有拒絕條件；`SOURCE_*` 只在 `COMPLETE`、`clock=DATABASE` 且沒有 `blocked_reason` 時才是首個拒絕原因（R5、R6）。(三) 安裝摘要是 registry 記錄的安裝檔身分，須對照可信部署證據；重算摘要只表示內容與所載摘要相符，摘要相符後的矛盾欄位由驗證器拒絕（R8）。(四) `CONTRACT_CHANGED` 只指同來源契約重驗偵測到的變更；第一次讀到版本不符、摘要缺失或停用是 `NOT_QUERIED`；各能力的重驗不代表重新核對全部四項（R11）。
  - **第一次退修的四類更正仍在**：`measurement_status` 判讀（R2、R4）、收據相等的合成限定（R9）、載入／放行／來源分層與重算摘要非簽名（R5–R8）、顯式時限範圍（R12）。
  - **絕對化用語複查**：在全文搜尋「只有」「才」「一律」「任何」「證明」，逐句對照收據規則；涉及收據規則者已改寫或改為引用 R 編號，逐句對照表附於 PR 說明。§9 至 §19 的歷史紀錄維持原文。

- **第三次退修修訂（Antigravity，2026-12-31，裁定 v36）**：從 `55c333103ce8ce278b639672c927e19d40854958` 續作；`origin/dev` 仍是 `ddc0ceb1a7cb`，已包含在分支內，無需再合併。只改本檔。
  - **作法**：§3 R1–R14 改為「結論／程式（函式與行號）／測試」三欄，每條只寫交接時的判斷；列舉拒絕條件的句子標為摘要，完整條件以驗證器為準。§4.1、§4.2、第 5 節與本節刪去重述，改引用 R 編號。
  - **五項更正**：(一) `UNKNOWN` 是非模擬收據的固定輸出，本身不算不符；§4.2 改以同批是否有可驗證的獨立來源證據決定能否進入步驟 3，`SIMULATED` 不能當真實證據，所有 v2 仍依 R6 拒絕放行（R7、§4.1、§4.2）。(二) R5 標為摘要並引用驗證器，列出非空預期版本、摘要格式、合法量測狀態、附加計數型別與完整的期間拒絕情形；§4.2「時點」列不再自行列舉期間檢查。(三) R6 寫明 live gate 以三個停用項目整組判斷版本，只有整組 v1 投影才照 v1 整數檢查，混用或共同證據不同會被拒。(四) R13 寫明 `FileExistsError` 只在同路徑已有不同內容時發生，內容相同會成功且不替換檔案；「失敗不留檔」改為不發布半份收據，強制終止可能留下私有暫存檔。(五) R1 寫明四項能力各依 `ModelSpec.minimum_rows`，200 是 SiteScore 的值；R9 以 writer 是否綁得資料庫觀測界定 `CALLER`，包裝來源即使在外層 PG 交易內也是 `CALLER`。
  - **行號更正**：退修第 5 項引用的 `models/model_ready/contracts.py:282` 是 `listing_property_avm` 的 `minimum_rows`；四項生產能力是 `:191`（forecastops 90）、`:231`（avm 120）、`:329`（sitescore 200）、`:377`（heatzone 200），R1 以此為準。
  - **自查**：§3、§4.1、§4.2、第 5 節與本節每句現行行為敘述的逐句對照表（句子、函式與行號、測試）附於 PR 說明；並搜尋 `UNKNOWN`、`SIMULATED`、`CALLER`、`PARTIAL`、`FileExistsError`、`200`、「期間」「只有」「一律」逐處確認。

- **第四次退修修訂（Antigravity，2026-12-31，裁定 v40）**：從 `5594619c089692d2c0c4716262eb7beb3e1d3cf3` 續作，工作樹乾淨且與遠端一致；正常 merge `origin/dev` `03cd99888cf7`（#2303，無衝突，未 reset 或強推）。`ddc0ceb1a7cb..03cd99888cf7` 只改 network scoring 的 API、application 與兩個測試，沒有改收據程式、`production_contracts.py` 或收據測試，行號沿用。只改本檔。
  - **三項更正**：(一) §4.2 核對表加「核對時點」欄：資料庫與交易至來源快照身分與內容各列標「步驟 2 採集」，具名核准標「步驟 3，訓練前」，實際訓練快照標「放行核准前」。進入步驟 3 只看標為步驟 2 的項目，以及同批有無可驗證的獨立來源證據；同一唯讀交易重讀（重讀條件 4）也只比對這些項目。§4 步驟表、R7、第 5 節與本節接回注意事項改用同一順序。(二) R5 把非負整數要求限定在已知的附加計數；未知以 `null` 表示，各狀態可否為 `null` 依 R2／R4。(三) R9 把 `DATABASE` 限定為成功取得並通過檢查的資料庫觀測；`CALLER` 只限未嘗試綁定，或觀測 context 合法回傳 `None`。嘗試綁定但 SET、唯讀、`REPEATABLE READ` 或 PostgreSQL 16 檢查未通過，以及指定時點與已綁定時鐘不同，都拒絕產生收據，不會改標 `CALLER`。
  - **概括句補限定**：§4.2「連線有效時區」列、重讀條件 5、7、8，以及「可驗的來源快照或內容對照」段，改為寫明適用的步驟與失敗時的處理。
  - **自查**：逐句對照表加「適用條件」欄（適用步驟、量測狀態、失敗時是拒絕、停止或標示未知），涵蓋 §3、§4.1、§4.2、第 5 節與本節中含「任一、全部、須、只有、才、其他情況、一律、否則」的句子。四個情境的走查結論與測試名稱附於送審說明：同批證據齊備但尚無核准、`PARTIAL` 且附加計數未知、可開交易但隔離檢查未過、包裝來源且未綁定觀測。writer 端 SET 或隔離檢查失敗的拒絕只有程式依據（`storage.py:257–259, 273–281`），宣告的驗證選取內沒有直接測試；loader 端拒絕 `DATABASE` 配 `read committed` 的案例在 origin `:373–376`。

- **第五次退修修訂（Claude2，2026-12-31，依同日 12:29Z 裁定）**：從 `79bf853bfca1050b9669065cba98188184a71fd4` 續作，工作樹乾淨且與遠端一致；正常 merge `origin/dev` `100ee4c24352`（#2242，merge `97de97206a2d`，無衝突，未 reset 或強推）。`03cd99888cf7..100ee4c24352` 沒有改收據程式、`production_contracts.py`、`check_live_e2e_gate.py` 或收據測試，行號沿用。只改本檔。
  - **退修項**：§4.3 時效表「交叉一致」列漏寫兩種拒絕情形，改為引用 §3 R5 與驗證器 `:178–193`。前次對照表只涵蓋 §3、§4.1、§4.2、第 5 節與本節，所以沒有查到。
  - **三處觀察**：第 5 節直接寫出真實來源、目標環境與唯讀擷取路徑三項待決事項；§4.1「未知即拒」分成收據層與步驟 2 交接層，缺獨立來源證據或有效 `TimeZone` 屬後者，收據仍可為 `COMPLETE`／`UNKNOWN`；本節前言刪去一個不是舊說法的例子（所有 v2 收據現行確實都拒絕放行，見 R6）。
  - **全檔複查新找到的句子**：§2.2（同一快照與資料庫時鐘只在 `clock=DATABASE` 時成立）、§3 測試表舊時點收據（仍須符合其他載入條件）、§4 步驟 6（原寫「更新內附收據」，與 v1 不可改寫及現行 v2 全部拒絕放行不符）、§4.3 成熟標記數（補 `observed_count`）與 `observed_at` 格式列（v2 另須能解析）。R5 補列零觀測列填端點的測試。
  - **自查**：以 `v2`、`COMPLETE`、`PARTIAL`、`UNKNOWN`、`CALLER`、「期間」、`observed_at`、「只要求」「只有」「一律」逐一搜尋整份檔案，不以章節劃定範圍；§6 至 §26 與本節歷輪紀錄保留原文。逐句對照表附於送審說明。

**v2 契約重點**：已併入 §3「收據規則（R1–R14）」，本節不再重寫。何時必須重新盤點見 §4.2 重讀條件 1–8。

**7 月收據讀回（未改）**：`models/shared_ml/model_ready_inventory_receipt.json` 在 `221e349431d9` 與第二次退修的 merge `4dcb275d61` 的 blob 都是 `e97b9bbe86cd02054ed597ad1aab5ad0cf756205`（與裁定預期相同），檔案 SHA-256 `dfc6867bb1bc7719407fef81ca1dc3ea69bab7703b07b579e3e859ec62d2b6cf`，最後修改 commit `0ab41d363`（2026-07-28）。內容：`schema_version=1`、`observed_at=2026-07-25T15:20:00Z`、`inventory_version=pg16-production-model-inventory-2026-07-25-v1`、`auto_seeded=false`、`integrity.content_sha256=3f1c8ec4baa1e2f06f5c4e93e82a6258315012b46aacfd3f3e578221aa8b5f44`；`sitescore` 為 0／0（`candidate-site-view-v2`），`avm`、`heatzone` 為 0／0，`forecastops` 為 1303／1303。本輪 diff 不含此檔。

**#2192 文件接回注意事項（交下游 `ODP-SITESCORE-LABEL-PROMOTION-GATE-261227`）**

1. 內附收據仍是 v1，ForecastOps 照舊、其他三項照舊停用。v1 不可改寫或補欄位（§3 R13、R14）。
2. 現行程式對每份 v2 收據都回傳放行拒絕原因，包括 ForecastOps（§3 R6）。把內附收據換成 v2 前，須先由 Supervisor 與 release owner 決定（第 5 節）。
3. 計數與狀態依 §3 R2–R4 判讀，筆數門檻依 R1（各能力各自的 `minimum_rows`），放行拒絕順序依 R6。§4.2 標為「步驟 2 採集」的核對只接受 SiteScore 項 `COMPLETE` 且 `observation.clock=DATABASE` 的讀數（R4、R9）；`PARTIAL` 或 `CALLER` 的收據可以載入，但在步驟 2 即不符，不進入步驟 3。
4. 載入條件、來源類別與兩種摘要的證據界線依 §3 R5、R7、R8。`UNKNOWN` 本身不算不符；標為步驟 2 的項目都相符後，能否進入步驟 3 看同批有無可驗證的獨立來源證據（R7）。同批內容證明、連線 `TimeZone`、已授權真實來源與具名獨立標記核准仍缺，取得前維持未知與停用。

**本輪沒有處理、需另行判定**：`delivery_toolchain/e2e/check_live_e2e_gate.py` 在 `05c50890f2ff` 之後經 #2256、#2295 修改。本輪只核對它對 `receiptEvidence` 的處理與 §3 一致；§4.4 引用的該檔行號（如 `:973–982`、`:1030–1045`、`:2806–3006`、`:3239–3295`、`:3361`）以及明細三、四中 worker 與重試的敘述沒有重核，交 Supervisor 決定由哪張卡處理。

**仍未完成（外部條件）**：真實來源的 PG16 合格標記數（門檻 200）、同批來源與時點證明、具名獨立標記核准、正式模型放行、首版可執行回退、六組 `full`／`LIVE` 同版授權，以及兩租戶正式決策與 governance。**SiteScore 維持停用。**

**驗證**：本卡 verification 命令在最終 SHA 的收據、實跑與略過數、耗時與退出碼記於 PR 與送審紀錄，不寫入本檔。
