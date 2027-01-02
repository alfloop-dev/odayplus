# 模擬資料、六條旅程與 Collector 執行紀錄

[工作卡](README.md#cards) · [核對數字、版本、測試名稱與摘要](verification/execution-readback-2026-12-27.json) · [原盤點](progress-review-2026-12-27.md)

本紀錄接續 2026-12-27 的原盤點。時間均為 UTC。原快照保留當時的 PR 狀態，以下以個別作業的提交和收據為準。

| 工作 | 已取得的證據 | 仍缺的驗收 |
|---|---|---|
| [W01](README.md#w01)／[W02](README.md#w02)／[W20](README.md#w20) | Dev 訂單已完成 1–23 步。10 店本機資料有四個預測期間的候選列 | 原卡續做第 24–58 步。Forecast 缺預測信心量測，資料快照遭拒。工具分支待審 |
| [W21](README.md#w21)／[W25](README.md#w25) | Dev 部署計數、17 個角色位置及兩條現役讀取路徑已核對 | 尚缺管理員授權、邀請、各組紀錄和同版實機收據。只有治理另需兩個租戶的決策 |
| [W08](README.md#w08)／[W09](README.md#w09)／[W32](README.md#w32) | 已驗同機、跨程序的發布與撤回。來源均關閉 | 獨立主機、真實採集與跨主機驗收尚未准入 |

## 模擬資料與模型

### Dev 訂單與 seed 工具

- 原負責人的[第 23 步](https://github.com/alfloop-dev/odayplus/actions/runs/52046734122/job/160929295059)完成。五項 SECTION6 差異均為 0。34,451 筆訂單的觀測時鐘摘要不變，未結清的執行批次從 70 降至 69。
- 本次從既有 workflow [唯讀核對](https://github.com/alfloop-dev/odayplus/actions/runs/52059073485/job/160969564271)，04:58 的結果為已完成 1–23／58，下一步是 24。145 筆來源訂單零缺漏、零內容差異，未發現計畫外未結清或計畫中未記錄的批次。保留原卡的單步限制，未觸發第 24 步、改動停止標籤或重送寫入。
- [#2196](https://github.com/alfloop-dev/odayplus/pull/2196) 的補丁已進 dev。實際訓練工具的[草稿 #2206](https://github.com/alfloop-dev/odayplus/pull/2206) 以 `seed-dev-data-backfill` 為目標，逐版本傳入 `--data-origin simulated`。依[原重現程序](https://github.com/alfloop-dev/odayplus/blob/4484d010f2725d5f3b37a1cf453d37c818ae9b44/docs/evidence/runtime/ODP-DEV-SEED-TRAIN-ORIGIN-261227/README.md)載入 dev 程式後 29/29 通過。直接載入舊 seed 或只改 PYTHONPATH 都是 13 通過、16 失敗。工具仍待獨立審查及合入，未執行 Dev 訓練。工具 PR 的目標分支沒有自動 CI 結果，須由 Ops 確認適用檢查。

### 10 店隔離實測

使用 [ODay 4484d010](https://github.com/alfloop-dev/odayplus/blob/4484d010f2725d5f3b37a1cf453d37c818ae9b44/docs/evidence/runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/simulated_history_readback.py) 與固定版生成器 `181f614275c2`，資料版本 `sim-unified-v1`、種子 20261111、截止日 2026-12-02。兩輪歷史長度不同，分別留證，不與 Dev 批次合計。

1. 30 天的 manifest 共 816 筆來源訂單、816 筆交易與 816 筆來源追蹤，重放一致。開店資料的 360 店只供對照，可訓練樣本數仍為未知。
2. 210 天的原版 readback 使用本機隔離的 PostgreSQL 16 與 PostGIS 3.5，沿既有模擬 Mongo 查詢和真實 PostgreSQL 儲存流程執行。暫存庫執行中，pg_stat_user_tables 對原始訂單和交易表各估計 5,742 筆。這是執行中的統計，未取得最後的逐筆對帳結果。建立快照時收到 `DatasetQualityAdmissionError`，退出碼 1，未完成第二次寫入與快照讀回。暫存庫及容器已移除。

| 預測期間 | 4 週 | 8 週 | 12 週 | 24 週 | 合計 |
|---|---:|---:|---:|---:|---:|
| 缺 confidence 而遭拒的不同候選紀錄 | 1,211 | 951 | 699 | 96 | 2,957 |

上表以原始例外中的相異紀錄識別碼按期間統計。此次未建立可用的訓練快照。[正式 view](https://github.com/alfloop-dev/odayplus/blob/4484d010f2725d5f3b37a1cf453d37c818ae9b44/product_ops/modeling/sql/model_ready_views.sql#L896-L902) 依[欄位定義](https://github.com/alfloop-dev/odayplus/blob/4484d010f2725d5f3b37a1cf453d37c818ae9b44/docs/data/MODEL_READY_FIELD_LINEAGE.md#L73)保留未量測的 `confidence` 為 NULL。交易和血緣完整性由 `data_quality_score` 另行表示。[庫存檢查](https://github.com/alfloop-dev/odayplus/blob/4484d010f2725d5f3b37a1cf453d37c818ae9b44/models/model_ready/storage.py#L310-L329)和[快照檢查](https://github.com/alfloop-dev/odayplus/blob/4484d010f2725d5f3b37a1cf453d37c818ae9b44/modules/learninghub/domain/dataset_snapshot.py#L459-L466)都要保留。

由原模型與資料負責人確認量測來源、量測可用時點、版本及缺值政策。沿原 view、loader、prepare_model_rows 和快照驗證，先確認可量測的列數與拒絕原因，再核對同版快照、重放、留出集和模型製品。缺值不可填 1.0 或套用測試常數。

### 隔離對照與回歸

- 原有 [PostGIS 對照測試](https://github.com/alfloop-dev/odayplus/blob/4484d010f2725d5f3b37a1cf453d37c818ae9b44/tests/integration/test_seed_snapshot_compatibility.py#L3982-L4032)限定三店 210 天，在測試內另提供 `confidence=0.8`。對照通過。四個期間都有候選，重放結果一致，跨模組讀回沿用已保存的快照識別碼。該值只存在測試中，不能作為十店實測或 Dev 的量測證據。
- 另有 10 項歷史更正、零營收、缺測、成熟度和重放測試通過。訓練、登錄、推論、拒絕及回滾的定向測試 38 項通過。這些測試使用隔離資料和模型，未發布模型。
- 初次擴大回歸在無 Git 歷史或無法寫入模型目錄的環境中中止。修正測試環境後，固定生成器案例與 38 項中的 30 項覆蓋並通過先前的 31 項失敗案例。未完成全套回歸。

## 六條旅程與兩個畫面

[Dev 部署 52043670671](https://github.com/alfloop-dev/odayplus/actions/runs/52043670671) 對應 `bf683659d769`。02:53 的前置計數顯示，主租戶有 1 位受邀啟用的營運主管，外租戶有 5 位受邀啟用的平台管理員。兩租戶完成的 SiteScore 決策各 0 筆。03:01 的 dev-admin 環境檢查 84/84，full 驗收未附收據，六組均標為 `NOT_ADMITTED`。本次未在 Dev 操作任何一組業務旅程。05:29 查詢時，後續[部署 52062628538](https://github.com/alfloop-dev/odayplus/actions/runs/52062628538) 正在驗證前置條件，尚無驗收附件，未將先前計數套用到新版。

[#2199](https://github.com/alfloop-dev/odayplus/pull/2199) 已合併。[前置文件第 6.1 節](https://github.com/alfloop-dev/odayplus/blob/2d6dc66845bc7284ddd4d590bf2fd4bab32a902c/docs/evidence/runtime/ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001/dev-prerequisites.md)尚需確認可操作的管理員保管人、邀請及讀取身分稽核的授權。若現有營運主管可沿用，依該方案需邀請主租戶 7 人和外租戶 2 人，共 10 個業務帳號分擔 17 個角色位置。平台管理員不能代替業務角色。

- 按[六組原始條件](README.md#journeys)核對操作範圍、本人可讀紀錄、跨租戶拒絕和稽核。franchise、operations、growth、expansion、intake 可各自準備。governance 還需要兩租戶各一筆已完成的 SiteScore 決策、待核准單及分權匯出。
- [#1998](https://github.com/alfloop-dev/odayplus/pull/1998) 指向 [#1891](https://github.com/alfloop-dev/odayplus/pull/1891) 的驗收母卡。W25 已接回該卡，另連 [#2031](https://github.com/alfloop-dev/odayplus/pull/2031) 的找點工作區。查核的 Dev 封存資料未附下列兩組同版對照。

| 路徑 | 需補證據 |
|---|---|
| [加盟主頁](https://github.com/alfloop-dev/odayplus/blob/2d6dc66845bc7284ddd4d590bf2fd4bab32a902c/apps/web/src/app/franchisee/page.tsx) → SSR、BFF → shell/franchisee | 在相同身分與授權範圍，比對本人門市、回應和稽核。驗證讀他店遭拒 |
| [找點工作區](https://github.com/alfloop-dev/odayplus/blob/2d6dc66845bc7284ddd4d590bf2fd4bab32a902c/apps/web/features/operator/NetworkFindAreasWorkspace.tsx#L3192) → [市場情報](https://github.com/alfloop-dev/odayplus/blob/2d6dc66845bc7284ddd4d590bf2fd4bab32a902c/apps/web/src/features/market-intelligence/NetworkMarketIntelligencePanel.tsx#L112) → BFF | 查 coverage、evidence、compare 的候選與版本。驗證切換租戶後舊資料和遲到的回應都不顯示 |

本機以 `2d6dc66845bc` 的原 runner 和測試資料驗證六組流程與角色規則，12 項通過。擴大測試時一項部署呼叫逾時，以原限制重跑該項通過。另有 93 項 Web 與 6 項 API 測試通過。未完成全套 E2E，沒有取得同版 Dev 的瀏覽器、持久化、worker 及稽核收據。

## 獨立 Collector

[Data Platform 52c5378c](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/docs/evidence/runtime/DPF-EMGI-CROSS-HOST-READINESS-261227/cross-host-readiness-audit.json) 記錄 16 個來源全關，14 個未採集，2 個缺真實端點。七項實機驗收均未通過。現有執行身分限 `OFFLINE_UNIT`。沒有連接供應商、搬移憑證、變更來源旗標或新增排程。

在同一台主機分別啟動兩個專案的程序，使用合成 TDX 停車資料與搬移後的發布目錄，重新讀取 4 種停用原因 × 2 種撤回狀態 × 4 個階段。

| 階段 | ODay 讀回 |
|---|---|
| 正常發布 | 8/8 版本與摘要一致 |
| 已停用、尚未撤回 | 8/8 仍可讀取既有發布版 |
| 暫停或撤回後 | 8/8 停止顯示 |
| 恢復來源授權後 | 8/8 仍未重現已撤回版本 |

32 次跨租戶對照皆無資料。每次首次撤回更動 3 筆，重試更動 0 筆。原文件內容不變。Collector 套件首輪 1,749 項通過，4 項子程序逾時。該 4 項在相同時限的獨立重跑全部通過，未重跑整套。

沿 [EMGI 交接手冊](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/docs/runbooks/emgi-collector-handoff.md) 先取得 Ops 的主機代號、隔離、受控對外連線及服務身分准入紀錄。再由原負責人落實單次工作憑證、預算、來源義務、儲存、端點與正規化。最後驗政府 API、開放資料、核准 HTTP／瀏覽器三類真實採集，逐一核對跨主機讀回、畫面、停止、撤回和具名核准。來源原則核可不能取代實機准入。
