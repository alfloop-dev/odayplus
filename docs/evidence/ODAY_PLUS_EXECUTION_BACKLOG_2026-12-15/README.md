# ODay Plus 工作卡與驗收進度

**2026-12-27（Asia/Taipei）**　[本次複查](progress-review-2026-12-27.md) · [36 張工作卡](#cards) · [六條旅程](#journeys) · [16 個來源](#sources) · [JSON 索引](work-items.json)

**[12 月 29 日執行讀回](execution-readback-2026-12-29.md)**　Dev 訂單已完成第 1–57 步，第 58 步工具已合入，待原卡交付最終證明。模擬訂單 5,742 筆已逐筆核對，2,957 筆預測候選缺信心量測。六組正式旅程及獨立主機仍未准入。[驗證摘要](verification/execution-readback-2026-12-29.json) · [12 月 27 日讀回](execution-readback-2026-12-27.md)

**12 月 30 日工作卡修訂**　W04、W06、W08、W32 補齊 Google Places 的單筆驗證准入與原文拒收條件。W11 指定採用座標後的候選讀回入口。

目前先驗模擬營業資料、真實外部來源及獨立 Collector。**已合併的程式沿原入口驗收**，實際營運資料與商用品質留在 W26。原清理 [#1963](https://github.com/alfloop-dev/odayplus/pull/1963) 已合併，W27 不再派工。

| 可先進行 | 仍須補證 |
|---|---|
| 核對已完成的交易步驟、版本及各模型分母 | 360 筆開店資料不能代替合格標籤、訓練或啟用收據 |
| 按角色與紀錄準備五條業務旅程 | 第六條治理另需兩租戶完成的 SiteScore 決策。既有 Dev 收據兩邊各 0 筆 |
| 從已發布資料驗 ODay 讀取及撤回 | 獨立主機尚未准入，16 個來源均未啟用，三類真實跨主機收據仍缺 |
| 沿原卡複驗 Intake、F11 以及 staging 候選 | 遷移切換、正式視覺核准與 production GO 分別保留原條件 |

## 1. 閱讀與派工方式

- 12 月 27 日原盤點逐卡核對 [ODay Plus dev bf683659d769](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330) 與 [Data Platform dev 52c5378c3fa4](https://github.com/alfloop-dev/oday-data-platform/tree/52c5378c3fa465fbbd5fc52a1c164675078261e9)。PR 狀態以[查核快照](verification/progress-snapshot-2026-12-27.json)為準，接手前再比對現役任務與最新提交。
- `canonical_task_id` 指向既有任務。關聯編號可追查前次交付或在審工作，空值先查原負責人。索引沒有自動派工、改動看板、指定人選或批准結案。
- 檔案與測試供追查責任。共用入口由原負責人依序整合。Collector 四卡的可改範圍沿用 [DPF 任務定義](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/docs/design/emgi/v0.4.1/tasks/definitions/platform-integration.json)，另列唯讀參考。
- 卡片的依賴只表示整合所需輸入。先交可讀版本，再驗下游結果。每張卡的驗證命令供接手者重現，[原文件檢查](verification/progress-document-checks-2026-12-27.json) 的雜湊適用於[12 月 27 日提交](https://github.com/alfloop-dev/odayplus/tree/6f0021736c0d5abb6d76e67b5d2180fab3133225/docs/evidence/ODAY_PLUS_EXECUTION_BACKLOG_2026-12-15/)。12 月 29 日增補 W01、W02、W20、W21、W25、W32 的執行證據。各卡標示最近查核日期。

### 1.1 原始清理查核基準（保留歷史）

| Repository | 固定基準 | 本輪查核範圍 |
|---|---|---|
| ODay Plus | [`33a04ad810d3`](https://github.com/alfloop-dev/odayplus/tree/33a04ad810d378e46829439f298e2305e70a0de0) | 完整 5,743 tracked files；重點追 API/UI/worker/CLI/註冊/配置、相關測試及後續 PR |
| ODay Data Platform | [`e6a4c59ec83d`](https://github.com/alfloop-dev/oday-data-platform/tree/e6a4c59ec83d6bf840a4021768b8d27d29ae814d) | GitHub 全 tree 800 entries未截斷；source/kernel/product/policy/contracts/catalog 等相關檔案；未宣稱全檔執行 |
| 原盤點 | [#1927](https://github.com/alfloop-dev/odayplus/pull/1927) | 已於 12/14 00:19 台北合併；歷史12/13狀態保留，現在執行依本次更新 |

<a id="cards"></a>

## 2. 任務總表與交付順序

優先序沿用原卡。W11 和 W33 對應同一項交付。W10 與 W24 只在契約或佇列有變動時接續核對。已完成的 W27 保留原優先級供追溯。

| 工作卡 | 優先 | 下一步 | 接回原任務 |
|---|---|---|---|
| [W01 統一模擬資料批次與交接分母](#w01) | P0 | 核對資料 | `ODP-SIM-DATA-UNIFIED-001` |
| [W02 Forecast 四個期間的合格列與歷史更正](#w02) | P0 | 核對資料 | `ODP-SIM-FORECAST-COMPLETE-001` |
| [W03 開店回填、時點資格與可用模型](#w03) | P0 | 核對資料 | `ODP-PRODUCTION-MODEL-REGISTRY-001` |
| [W04 獨立 Collector 執行與停用驗收](#w04) | P0 | 主機准入 | `DPF-COLLECTOR-RUNTIME-001` |
| [W05 不可變資料包、來源簽章與 HTTPS Pull](#w05) | P0 | 主機准入 | `DPF-COLLECTOR-BUNDLE-001` |
| [W06 平台接收、來源驗證與保存證據](#w06) | P0 | 主機准入 | `DPF-COLLECTOR-INTAKE-001` |
| [W07 五種資料產品的持久發布與讀回](#w07) | P0 | 環境驗收 | `DPF-DATA-PRODUCTS-DURABLE-PUBLISH-261221` |
| [W08 16 個來源的准入、真實採集與缺口](#w08) | P0 | 來源准入 | `DPF-EXTERNAL-SOURCES-REAL-ACQUISITION-261221` |
| [W09 已發布資料經既有 transport 到 API 與畫面](#w09) | P0 | 環境驗收 | `ODP-EMGI-DATA-PLATFORM-TRANSPORT-261221` |
| [W10 EMGI 消費契約回歸](#w10) | P0 | 保留回歸 | `ODP-EMGI-CONSUMER-READBACK-261213` |
| [W11 地址搜尋、採用座標與保存讀回](#w11) | P0 | 環境驗收 | `ODP-NETWORK-FIND-AREAS-GEOCODER-WIRING-261221` |
| [W12 Listing Radar 照片、版本與歷程](#w12) | P1 | 環境驗收 | `ODP-LISTING-RADAR-PHOTOS-HISTORY-261221` |
| [W13 初評與重評的三項結果讀回](#w13) | P1 | 環境驗收 | `ODP-SITESCORE-V3-FEASIBILITY-ECONOMICS-WIRING-261221` |
| [W14 成熟度回歸、誤差門檻與暖機校準](#w14) | P0 | 模型驗證 | `ODP-SITE-HEAT-CALIBRATION-261213` |
| [W15 Forecast 根因證據與未支援因子](#w15) | P1 | 補齊證據 | `ODP-FORECAST-ROOT-CAUSE-STAGE-C-261221` |
| [W16 相似店與對照配對品質](#w16) | P1 | 模型驗證 | `ODP-SIMILAR-CONTROL-CONTEXT-MATCHING-261221` |
| [W17 同版財務假設、估值與規劃輸入](#w17) | P0 | 環境驗收 | `ODP-ECONOMICS-AVM-BASIS-261213` |
| [W18 NetPlan 跨期求解、核准與選定方案](#w18) | P0 | 環境驗收 | `ODP-NETPLAN-MULTIPERIOD-001` |
| [W19 調價與活動效果的成熟讀回](#w19) | P0 | 環境驗收 | `ODP-ACTION-OUTCOME-261213` |
| [W20 訓練、回測、發布與回滾的分模型收據](#w20) | P0 | 模型驗證 | `ODP-AI-MODEL-VALIDATION-001` |
| [W21 依既有 runner 分別驗收六條模擬營業旅程](#w21) | P0 | 分組驗收 | `ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001` |
| [W22 五項管理能力與 F11 分級驗收](#w22) | P1 | 分組驗收 | `ODP-P10-REMOTE-VISUAL-APPROVAL-001` |
| [W23 Intake 遷移、切換與有條件退役](#w23) | P1 | 遷移取證 | `ODP-INTAKE-MIGRATION-CUTOVER-RETIRE-261221` |
| [W24 已退役 external producer 的舊工作終態](#w24) | P1 | 保留回歸 | `ODP-LEGACY-EXTERNAL-CUTOVER-RETIRE-261221` |
| [W25 SSR 與 BFF 身分及租戶讀回](#w25) | P0 | 環境驗收 | `ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001` |
| [W26 後續真實營業資料校準與 full 驗收](#w26) | P2 | 後續階段 | 先核對原負責人 |
| [W27 原清理已合併，保留查核紀錄](#w27) | P0 | 已完成 | `ODP-EXECUTION-BACKLOG-CLEANUP-261215` |
| [W28 營運四燈的獨立訊號與處置](#w28) | P0 | 環境驗收 | `ODP-FOUR-OPS-DIMENSIONS-261221` |
| [W29 預測、選址、估值報告及附件讀回](#w29) | P1 | 環境驗收 | `ODP-DELIVERABLE-REPORTS-AVM-ATTACHMENTS-261221` |
| [W30 ServiceOps 事件、處置與結果回填](#w30) | P1 | 環境驗收 | `ODP-SERVICEOPS-EVENT-OUTCOME-BACKFILL-261221` |
| [W31 轉折指數與校準機率讀回](#w31) | P1 | 模型驗證 | `ODP-FORECAST-TURNING-POINT-SEMANTICS-261221` |
| [W32 三類真實來源的跨主機發布與撤回](#w32) | P0 | 主機准入 | `DPF-COLLECTOR-PUBLISH-001` |
| [W33 同一展店工作區的市場與候選上下文](#w33) | P1 | 環境驗收 | `ODP-NETWORK-FIND-AREAS-GEOCODER-WIRING-261221` |
| [W34 Intake 新鮮度的同版顯示與來源政策](#w34) | P1 | 環境驗收 | `ODP-INTAKE-CANONICAL-FRESHNESS-261221` |
| [W35 core-ops 候選的 staging 與正式發布證據](#w35) | P1 | 發布條件 | `ODP-STAGING-ADMISSION-P10-20261226` |
| [W36 main 與正式上線版本的對齊規則](#w36) | P2 | 發布條件 | 先核對原負責人 |

### 2.1 可以平行做與必須序列整合的工作

1. **資料與模型**　W01 先交版本與分母。W02、W03、W17 可平行核對。W13、W14、W18、W20 按所用資料及模型版本整合，W26 另驗商用表現。
2. **外部來源**　W04 至 W06 共用派送、簽章、接收與保存。W07 交發布版本，W09 與 W10 先驗消費契約。W08 按來源取證，W32 串回三類來源與撤回結果。
3. **產品流程**　W11 與 W33 共用找點入口，W12 驗照片來源。W28、W30 接事件與處置，W15、W31 接預測解釋。W19 交動作，W16 核對配對後再判讀效果。
4. **驗收與發布**　W21 逐組驗，W22 按層級驗，W23 沿原遷移程序。W35 驗實際部署，W36 的正式對齊需同版 production 收據。

## 3. 詳細工作卡

各卡的程式與文件連結指向固定版本。歷史依據可能屬於先前候選，執行前請先核對所用版本、角色與環境。

<a id="w01"></a>

### W01｜統一模擬資料批次與交接分母

**核對資料**　P0 ／ 資料工程 / ML 整合 ／ 2026-12-29 UTC ／ `ODP-SIM-DATA-UNIFIED-001`

**關聯任務**　`ODP-SIM-COHORT-RECONCILIATION-AMENDMENT-261221`、`ODP-DEV-ORDER-RUN-EXECUTION-261227`、`ODP-DEV-ORDER-DAY-RECOVERY-261227`、`ODP-DEV-SEED-TRAIN-ORIGIN-261227`

**已核對**　#2015 已沿 sim-unified-v1 補跨模組對帳，分開 10 店交易、360 店僅開店資料及每模型 3 列的隔離測試。#2194 記錄重讀核准。 作業 52187437923 確認當時 1–57 步完成，145 筆來源無缺漏及內容差異。

**待辦範圍**　工具 #2269 已合入 seed，離線檢查成功。#2261 原卡登錄使用者接受 33–57 步偏差及同意單獨執行第 58 步。按原看板等待 Orchestrator 處理退回事件 v47，由指派的 worker 確認沒有其他載入並先唯讀核對，再按核准範圍派出第 58 步，核對執行結果和最後唯讀收據。

**既有入口與保存責任**　既有 simulated_history_readback.py → backfill.py → DataPlaneRunner → canonical / model-ready，沿原 manifest 傳遞版本。

**檔案範圍與相關測試**

- [docs/evidence/runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/simulated_history_readback.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/evidence/runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/simulated_history_readback.py)
- [product_ops/data_platform/backfill.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/product_ops/data_platform/backfill.py)
- [apps/data_platform](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/data_platform)
- [models/model_ready/storage.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/models/model_ready/storage.py)
- [tests/integration/test_seed_snapshot_compatibility.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_seed_snapshot_compatibility.py)

**接續步驟**

1. 按原執行卡對齊 seed 與產品 SHA、as_of、tenant/store、scenario、內容摘要及觀測時鐘。先讀已完成進度，暫停或 exit 0 均需核對逐步結果。
2. 交付每個 cohort 的 manifest、實收與排除分母。由 W02、W03、W13、W17、W20 用相同版本回報消費結果。

**可驗收的完成條件**

- 同 seed/version 重跑內容一致。以 manifest、來源摘要及 tenant/store 對照作為下游可開始的條件。
- 10 店交易集、360 店 opening-only 集與合格模型列數分母分開報告，沒有把 360 店直接宣稱 360 個可訓練樣本。
- 錯租戶、未來事件、錯來源內容或版本不相容被現有 owner 拒絕；不把未知觀測補成零。
- 下游整合驗收由 W02、W03、W13、W17、W20 分別證明每個輸出可追溯同批 dataset、assumption、tenant/store。
- 未知觀測不補零；未來事件不被提前用於特徵。
- 三種資料集分母及排除原因分列。

**依賴**　無整張前置卡，按上述條件核對。

**驗證入口**

- `uv run --frozen pytest -q tests/integration/test_seed_snapshot_compatibility.py tests/integration/test_store_opening_backfill.py`

**入口與退役條件**　同一生成器與回填入口。W01 先交資料版本，跨模組輸出在各消費卡核對，避免相互等待。

**查核與歷史依據**　[simulated_history_readback.py @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/evidence/runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/simulated_history_readback.py) · [#2015](https://github.com/alfloop-dev/odayplus/pull/2015) · [#2058](https://github.com/alfloop-dev/odayplus/pull/2058) · [#2070](https://github.com/alfloop-dev/odayplus/pull/2070) · [#2194](https://github.com/alfloop-dev/odayplus/pull/2194) · [#2195](https://github.com/alfloop-dev/odayplus/pull/2195) · [#2196](https://github.com/alfloop-dev/odayplus/pull/2196) · [DPF #94](https://github.com/alfloop-dev/oday-data-platform/pull/94) · [DPF #96](https://github.com/alfloop-dev/oday-data-platform/pull/96) · [approval-record.md @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/evidence/runtime/ODP-DEV-ORDER-RUN-EXECUTION-261227/approval-record.md) · [#1932](https://github.com/alfloop-dev/odayplus/pull/1932) · [#1943](https://github.com/alfloop-dev/odayplus/pull/1943) · [#1960 討論](https://github.com/alfloop-dev/odayplus/pull/1960#issuecomment-7722659611) · [#1958 討論](https://github.com/alfloop-dev/odayplus/pull/1958#issuecomment-7735934902) · [simulated_history_readback.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/docs/evidence/runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/simulated_history_readback.py) · [第 23 步](https://github.com/alfloop-dev/odayplus/actions/runs/52046734122) · [唯讀重查](https://github.com/alfloop-dev/odayplus/actions/runs/52059073485) · [作業 52187437923](https://github.com/alfloop-dev/odayplus/actions/runs/52187437923) · [#2261](https://github.com/alfloop-dev/odayplus/pull/2261) · [#2269](https://github.com/alfloop-dev/odayplus/pull/2269) · [作業 52564844910](https://github.com/alfloop-dev/odayplus/actions/runs/52564844910)

<a id="w02"></a>

### W02｜Forecast 四個期間的合格列與歷史更正

**核對資料**　P0 ／ 資料工程 / ForecastOps ／ 2026-12-29 UTC ／ `ODP-SIM-FORECAST-COMPLETE-001`

**關聯任務**　`ODP-SIM-COHORT-RECONCILIATION-AMENDMENT-261221`

**已核對**　#1960 與 #2015 已涵蓋 4/8/12/24 週、成熟窗、合法零值與未知觀測。HistoricalCorrectionPolicy 預設排除受更正影響的起算點。 在隔離 PostGIS 的 10 店 210 日資料中，4、8、12、24 週各有 1,211、951、699、96 筆候選因缺 confidence 被快照拒絕。 #2271 經原 CLI 核對 5,742 筆訂單各一次，快照准入 0，退出 1 並保存缺值摘要。

**待辦範圍**　待具來源、版本與量測時點的預測信心。資料完整度不能填入 confidence。再用同一批次核對各期間、快照重載、跨模組讀回和重放。

**既有入口與保存責任**　model_ready_views.sql → models/model_ready/storage.py → expand_forecast_horizon_samples → 原訓練與回測。

**檔案範圍與相關測試**

- [product_ops/modeling/forecast_training.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/product_ops/modeling/forecast_training.py)
- [product_ops/modeling/sql/model_ready_views.sql](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/product_ops/modeling/sql/model_ready_views.sql)
- [models/model_ready/storage.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/models/model_ready/storage.py)
- [tests/integration/test_forecastops_train_runtime_contract.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_forecastops_train_runtime_contract.py)
- [tests/integration/test_model_ready_materialization.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_model_ready_materialization.py)
- [docs/evidence/runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/simulated_history_readback.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/evidence/runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/simulated_history_readback.py)
- [tests/integration/test_seed_snapshot_compatibility.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_seed_snapshot_compatibility.py)

**接續步驟**

1. 讀取 W01 同版資料，以單筆中段訂單更正核對受影響及健康起算點。
2. 按 horizon 保存來源、樣本數、排除原因及零營收案例，交 W20 使用。

**可驗收的完成條件**

- W21 能引用結案收據中的四週期合格列數與資料限制。
- 歷史中段更正依 EXCLUDE_AFFECTED_ORIGINS 排除受影響樣本，仍能載入其餘合格資料，成熟度門檻不變。
- 同來源/內容完整重放仍冪等。
- 歷史更正的受影響樣本與排除理由可讀回，健康 origin 的處理符合已決定政策。
- 不以把所有 observation_time 推進或固定時鐘掩蓋更正問題。

**依賴**　[W01](#w01)

**驗證入口**

- `uv run --frozen pytest -q tests/integration/test_forecastops_train_runtime_contract.py tests/integration/test_model_ready_materialization.py`
- `uv run --frozen pytest -q tests/integration/test_seed_snapshot_compatibility.py`

**入口與退役條件**　沿用同一歷史更正政策，保持實際觀測時鐘與成熟度判定。

**查核與歷史依據**　[forecast_training.py @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/product_ops/modeling/forecast_training.py) · [#1960](https://github.com/alfloop-dev/odayplus/pull/1960) · [#2015](https://github.com/alfloop-dev/odayplus/pull/2015) · [#1960 討論](https://github.com/alfloop-dev/odayplus/pull/1960#issuecomment-7722659611) · [#1941](https://github.com/alfloop-dev/odayplus/pull/1941) · [#1955](https://github.com/alfloop-dev/odayplus/pull/1955) · [forecast_training.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/product_ops/modeling/forecast_training.py) · [store.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/data_platform/store.py) · [信心欄位來源](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/product_ops/modeling/sql/model_ready_views.sql#L900-L901) · [#2271](https://github.com/alfloop-dev/odayplus/pull/2271)

<a id="w03"></a>

### W03｜開店回填、時點資格與可用模型

**核對資料**　P0 ／ 資料工程 / SiteScore ／ 2026-12-27 ／ `ODP-PRODUCTION-MODEL-REGISTRY-001`

**關聯任務**　`ODP-SITESCORE-ACTIVATION-READINESS-261227`、`ODP-SITESCORE-LABEL-PROMOTION-GATE-261227`、`ODP-MODEL-READY-RECEIPT-ORIGIN-261227`

**已核對**　Dev run 50615566198 已寫入 360 店開店資料。#1995、#2064 補 inventory 與 registry 工作，#2002 的 shadow 規則已實作。

**待辦範圍**　尚需同版來源回執、各模型合格且有標籤的樣本數、獨立核准及推論證據。#2192 為準備度候選。

**已合併，保留回歸**　`W20-TIER1-SHADOW-CONTRACT` [#2002](https://github.com/alfloop-dev/odayplus/pull/2002)

**既有入口與保存責任**　store_opening_backfill → SQL model-ready views → storage inventory → 既有 registry 與推論入口。

**檔案範圍與相關測試**

- [product_ops/modeling/store_opening_backfill.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/product_ops/modeling/store_opening_backfill.py)
- [product_ops/modeling/sql/model_ready_views.sql](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/product_ops/modeling/sql/model_ready_views.sql)
- [models/model_ready/storage.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/models/model_ready/storage.py)
- [models/shared_ml](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/models/shared_ml)
- [tests/integration/test_store_opening_backfill.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_store_opening_backfill.py)
- [tests/integration/test_seed_snapshot_compatibility.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_seed_snapshot_compatibility.py)
- [tests/integration/test_model_ready_geo_views.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_model_ready_geo_views.py)
- [tests/integration/test_model_registry_artifacts.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_model_registry_artifacts.py)

**接續步驟**

1. 核對產品、seed、安裝來源摘要、讀取時間與 view_name/version。分列 total、eligible、FALSE、NULL、缺標籤及各 split。
2. 接回原負責人補足未成熟項。依核准程序驗 SiteScore 候選標籤、模型啟用與實際決策，分開報告 HeatZone、AVM。

**驗收範圍**　按原任務標明的 Tier 與環境取證。未標明仍依 Tier 2，正式發布及高風險操作沿原核准規則。

**可驗收的完成條件**

- 360 開店對帳、訓練合格樣本與真正訓練結果各有獨立分母與收據。
- 錯租戶、錯版、同數量錯店、future leakage、artifact tamper 都不能被當成功；原型 registry 測試不冒稱品質。
- 模型與 UI 所用 snapshot 能對回同一來源及版本；若缺環境寫出實際缺項而非引用舊 billing。
- 360 店 opening-only、合格模型列數和真正 training run 分列。
- dataset/model/artifact hashes、來源查詢、模型版本及實際 inference 一致。
- 既有回填、PIT 與來源拒絕邊界保留。
- 360 店開店日期與 lineage 引用實際 run 50615566198，不能把此收據替代全模型訓練。
- inventory 以同一 view_name/version 回傳分母及排除原因；產品 SHA、seed workflow SHA、實際遠端讀回時間分列。
- SiteScore/HeatZone/AVM 的可用模型、artifact、alias、inference 另有實際收據，不以 ACTION=state 的 success 當成 train 完成。
- shadow 可接受有效的 automated-validation-gate 核准。CANARY/FULL 拒絕自動核准，保留獨立角色、版本、時間與回滾要求。

**依賴**　[W01](#w01)

**驗證入口**

- `uv run --frozen pytest -q tests/integration/test_seed_snapshot_compatibility.py tests/integration/test_store_opening_backfill.py tests/integration/test_model_registry_artifacts.py`
- `uv run --frozen pytest -q tests/data/test_pit_snapshot.py tests/integration/test_model_ready_geo_views.py`

**入口與退役條件**　已有開店回填證據，不重寫 360 店。來源核對、標籤晉升與 W20 訓練各留獨立收據。

**查核與歷史依據**　[store_opening_backfill.py @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/product_ops/modeling/store_opening_backfill.py) · [#1995](https://github.com/alfloop-dev/odayplus/pull/1995) · [#2002](https://github.com/alfloop-dev/odayplus/pull/2002) · [#2064](https://github.com/alfloop-dev/odayplus/pull/2064) · [#2192](https://github.com/alfloop-dev/odayplus/pull/2192) · [#2196](https://github.com/alfloop-dev/odayplus/pull/2196) · [run 50615566198](https://github.com/alfloop-dev/odayplus/actions/runs/50615566198) · [#1958](https://github.com/alfloop-dev/odayplus/pull/1958) · [#1899](https://github.com/alfloop-dev/odayplus/pull/1899) · [#1900](https://github.com/alfloop-dev/odayplus/pull/1900) · [#1958 討論](https://github.com/alfloop-dev/odayplus/pull/1958#issuecomment-7735934902) · [test_model_registry_artifacts.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_model_registry_artifacts.py) · [store_opening_backfill.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/product_ops/modeling/store_opening_backfill.py) · [storage.py @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/models/model_ready/storage.py#L240-L302) · [run 50615566198](https://github.com/alfloop-dev/odayplus/actions/runs/50615566198/job/156181455238) · [run 50617166281](https://github.com/alfloop-dev/odayplus/actions/runs/50617166281/job/156186450172) · [run 50617170261](https://github.com/alfloop-dev/odayplus/actions/runs/50617170261/job/156186460519) · [run 50617172978](https://github.com/alfloop-dev/odayplus/actions/runs/50617172978/job/156186469136) · [run 50617366007](https://github.com/alfloop-dev/odayplus/actions/runs/50617366007/job/156187076919) · [tiered-acceptance-policy.md @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/docs/evidence/runtime/ODP-CORE-OPS-PROD-READINESS-PACK-001/tiered-acceptance-policy.md) · [contracts.py @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/models/model_ready/contracts.py#L469-L530)

<a id="w04"></a>

### W04｜獨立 Collector 執行與停用驗收

**主機准入**　P0 ／ Data Platform / Collector runtime ／ 2026-12-30 UTC ／ `DPF-COLLECTOR-RUNTIME-001`

**關聯任務**　`DPF-COLLECTOR-DISPATCH-AUTHORIZATION-261221`

**已核對**　DPF #87、#90 已合併派送與執行。RuntimeIdentity 標為 OFFLINE_UNIT，通用 worker 未配置時退出 78。

**待辦範圍**　待獨立主機接通已核准的 EMGI 控制端、實際 HTTP／瀏覽器執行環境及逐工作出站條件。

**既有入口與保存責任**　EMGI 派送 → CollectorRunner.run / run_claimed → ReplayLedger 與逐請求 RequestGuard。

**檔案範圍與相關測試**

- [oday-data-platform:src/oday_data_platform/external/collector/runtime/](https://github.com/alfloop-dev/oday-data-platform/tree/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/external/collector/runtime/)
- [oday-data-platform:deploy/collector/](https://github.com/alfloop-dev/oday-data-platform/tree/52c5378c3fa465fbbd5fc52a1c164675078261e9/deploy/collector/)
- [oday-data-platform:contracts/emgi/collector-policy-job.schema.json](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/contracts/emgi/collector-policy-job.schema.json)
- [oday-data-platform:tests/collector/test_runtime.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/collector/test_runtime.py)
- [oday-data-platform:docs/runbooks/emgi-collector-runtime.md](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/docs/runbooks/emgi-collector-runtime.md)

**唯讀重用，不列入本卡改動**

- [src/oday_data_platform/external/acquisition/kernel.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/external/acquisition/kernel.py)　`LiveAcquisitionKernel.fetch_live_evidence`
- [scripts/capture_public_source_evidence.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/scripts/capture_public_source_evidence.py)　`SOURCE_LANES`

**接續步驟**

1. 沿 runbook 核對主機、映像、時鐘、授權、工作範圍與預算。記錄每次實際請求、租約及停止原因。
2. 分別驗重送、限額內重試、超限、過期、停用、撤銷。輸出只交 W05 封裝。

**可驗收的完成條件**

- 同 job 重送不重抓。有效重試須逐次通過授權與限額，停用、過期、撤銷或超限後不再發新請求。合法 HTTP／瀏覽器工作保留來源、時間、摘要。通用 runner 遇 Google Places 時在請求前拒絕。單筆驗證的審閱與准入依 W08 來源子卡。
- 實際主機/映像/程式版本與工作收據可讀，和本機模擬測試分開；部署前置的缺項逐項指出。
- 主機只執行 job，不持產品 DB/retention writer 權限、不直接回寫產品。

**依賴**　無整張前置卡，按上述條件核對。

**Data Platform 驗證入口**

- `uv run pytest -q tests/collector/test_runtime.py tests/external/test_live_acquisition_kernel.py`

**入口與退役條件**　EMGI 唯一排程與來源控制。主機只執行工作，沒有產品寫入權限。

**查核與歷史依據**　[DPF runner.py @52c5378](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/external/collector/runtime/runner.py) · [DPF collector-policy-job.schema.json @52c5378](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/contracts/emgi/collector-policy-job.schema.json) · [DPF #87](https://github.com/alfloop-dev/oday-data-platform/pull/87) · [DPF #90](https://github.com/alfloop-dev/oday-data-platform/pull/90) · [DPF #95](https://github.com/alfloop-dev/oday-data-platform/pull/95) · [DPF cross-host-readiness-audit.json @52c5378](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/docs/evidence/runtime/DPF-EMGI-CROSS-HOST-READINESS-261227/cross-host-readiness-audit.json) · [DPF #86](https://github.com/alfloop-dev/oday-data-platform/pull/86) · [DPF manifest.json @e6a4c59](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/docs/design/emgi/v0.4.1/tasks/manifest.json) · [e6a4c59ec83d6bf840a4021768b8d27d29ae814d?recursive=1](https://api.github.com/repos/alfloop-dev/oday-data-platform/git/trees/e6a4c59ec83d6bf840a4021768b8d27d29ae814d?recursive=1) · [DPF platform-integration.json @e6a4c59](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/docs/design/emgi/v0.4.1/tasks/definitions/platform-integration.json) · [通用 runner 的來源限制](https://github.com/alfloop-dev/oday-data-platform/blob/44da8c6d2b4aa77c1e2401b273219829afded74e/src/oday_data_platform/external/collector/runtime/runner.py#L142-L165)

<a id="w05"></a>

### W05｜不可變資料包、來源簽章與 HTTPS Pull

**主機准入**　P0 ／ Data Platform / Collector bundle ／ 2026-12-27 ／ `DPF-COLLECTOR-BUNDLE-001`

**已核對**　DPF #91 已合併 BundlePackager、BundleSigner 與限定範圍的 PullGrant。

**待辦範圍**　待在獨立主機以實際 HTTPS 與平台受信簽署者核對下載、續取及撤銷。

**既有入口與保存責任**　BundlePackager → BundleSigner.sign → 原 PullGrant 與下載服務 → 平台 W06。

**檔案範圍與相關測試**

- [oday-data-platform:src/oday_data_platform/external/collector/bundle/](https://github.com/alfloop-dev/oday-data-platform/tree/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/external/collector/bundle/)
- [oday-data-platform:contracts/emgi/collector-pull-bundle.schema.json](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/contracts/emgi/collector-pull-bundle.schema.json)
- [oday-data-platform:tests/collector/test_bundle.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/collector/test_bundle.py)

**唯讀重用，不列入本卡改動**

- [src/oday_data_platform/external/acquisition/retained_import.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/external/acquisition/retained_import.py)　`CaptureReceipt`
- [src/oday_data_platform/external/acquisition/retained_import.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/external/acquisition/retained_import.py)　`compute_bundle_seal`

**接續步驟**

1. 將來源、job、版本、頁序與內容摘要綁定簽章。只封裝該來源允許留存的內容。
2. 核對下載範圍、過期、撤銷、重啟及續取，向 W06 提供可核對的簽署者資訊與拒絕案例。

**可驗收的完成條件**

- 已授權讀取 exact bytes 與 digest 一致；未授權、過期、撤銷、錯 job 或變動內容均拒絕。
- 重啟、重讀與中斷續取的 immutable identity 不變；具體主機 HTTPS 收據和離線測試分開。
- 同摘要但簽署者不受信、簽章不符或來源與工作綁定錯誤均被拒絕。

**依賴**　[W04](#w04)

**Data Platform 驗證入口**

- `uv run pytest -q tests/collector/test_bundle.py`

**入口與退役條件**　沿原簽章與授權鏈。摘要只用於內容核對，Google Places 原文不得進包。

**查核與歷史依據**　[DPF signing.py @52c5378](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/external/collector/bundle/signing.py) · [DPF collector-pull-bundle.schema.json @52c5378](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/contracts/emgi/collector-pull-bundle.schema.json) · [DPF #91](https://github.com/alfloop-dev/oday-data-platform/pull/91) · [DPF #95](https://github.com/alfloop-dev/oday-data-platform/pull/95) · [DPF #86](https://github.com/alfloop-dev/oday-data-platform/pull/86) · [e6a4c59ec83d6bf840a4021768b8d27d29ae814d?recursive=1](https://api.github.com/repos/alfloop-dev/oday-data-platform/git/trees/e6a4c59ec83d6bf840a4021768b8d27d29ae814d?recursive=1) · [DPF platform-integration.json @e6a4c59](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/docs/design/emgi/v0.4.1/tasks/definitions/platform-integration.json)

<a id="w06"></a>

### W06｜平台接收、來源驗證與保存證據

**主機准入**　P0 ／ Data Platform / Intake ／ 2026-12-30 UTC ／ `DPF-COLLECTOR-INTAKE-001`

**已核對**　DPF #92 已合併 CollectorIntake 的 pull、accept、read 與受信驗證。

**待辦範圍**　待受管儲存、跨程序重啟及真實分頁的留存、隔離與重放收據。

**既有入口與保存責任**　CollectorIntake.pull / accept → verify_envelope、verify_content → 原 normalizer 與 retention → read。

**檔案範圍與相關測試**

- [oday-data-platform:src/oday_data_platform/external/collector/intake/](https://github.com/alfloop-dev/oday-data-platform/tree/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/external/collector/intake/)
- [oday-data-platform:contracts/emgi/collector-validated-intake.schema.json](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/contracts/emgi/collector-validated-intake.schema.json)
- [oday-data-platform:tests/collector/test_intake.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/collector/test_intake.py)

**唯讀重用，不列入本卡改動**

- [src/oday_data_platform/external/acquisition/retained_import.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/external/acquisition/retained_import.py)　`load_retained_import_bundle_with_seal`
- [src/oday_data_platform/external/acquisition/retained_import.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/external/acquisition/retained_import.py)　`compose_full_retained_import`
- [scripts/capture_and_retain_emgi_raw.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/scripts/capture_and_retain_emgi_raw.py)　`--bundle-path`
- [scripts/retain_emgi_raw_snapshots.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/scripts/retain_emgi_raw_snapshots.py)　`governed retention entrypoint`

**接續步驟**

1. 核對受信簽署者、工作、來源、版本、授權與實際 bytes。分別驗簽章錯、摘要錯、缺頁、重放及禁存來源。
2. 由另一程序讀回保存結果、隔離原因及處理量，再由 W07 或 W32 消費。

**可驗收的完成條件**

- 另一個 process 在重啟後讀到同一 retained result；相同 replay 不重抓、不重建 canonical。
- 缺頁、壞包、過期、授權撤銷等無法進已發布產品；intake 本身零 provider 請求。
- 允許保存原文的來源，核對 source → raw → canonical → retention 的數量、摘要、範圍與時間。通用 intake 遇 Google Places 必須拒收，確認留存與隔離均無原文。
- 即使摘要正確，未授權的來源簽章或工作綁定也不得進入正規化、留存或發布。

**依賴**　[W05](#w05)

**Data Platform 驗證入口**

- `uv run pytest -q tests/collector/test_intake.py tests/external/test_acquisition_retained_import.py tests/deploy/test_capture_retention_runner.py tests/deploy/test_raw_classification_enforcement.py`

**入口與退役條件**　平台不回頭抓取。原 retained import 只供重用，拒絕的禁存內容不進隔離區。

**查核與歷史依據**　[DPF service.py @52c5378](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/external/collector/intake/service.py) · [DPF collector-validated-intake.schema.json @52c5378](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/contracts/emgi/collector-validated-intake.schema.json) · [DPF #92](https://github.com/alfloop-dev/oday-data-platform/pull/92) · [DPF #95](https://github.com/alfloop-dev/oday-data-platform/pull/95) · [DPF #86](https://github.com/alfloop-dev/oday-data-platform/pull/86) · [e6a4c59ec83d6bf840a4021768b8d27d29ae814d?recursive=1](https://api.github.com/repos/alfloop-dev/oday-data-platform/git/trees/e6a4c59ec83d6bf840a4021768b8d27d29ae814d?recursive=1) · [DPF platform-integration.json @e6a4c59](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/docs/design/emgi/v0.4.1/tasks/definitions/platform-integration.json) · [Places intake 拒收驗證](https://github.com/alfloop-dev/oday-data-platform/blob/44da8c6d2b4aa77c1e2401b273219829afded74e/tests/collector/test_intake.py#L772)

<a id="w07"></a>

### W07｜五種資料產品的持久發布與讀回

**環境驗收**　P0 ／ Data Platform / 五個原 Data Product owners ／ 2026-12-27 ／ `DPF-DATA-PRODUCTS-DURABLE-PUBLISH-261221`

**各產品原卡**　`DPF-DP-COVERAGE-001`、`DPF-DP-MARKET-CELL-001`、`DPF-DP-CATCHMENT-001`、`DPF-DP-SITE-CONTEXT-001`、`DPF-DP-ACQUISITION-001`

**已核對**　DPF #88 已合併五種產品的持久發布。#93 的 Collector 接線目前涵蓋 Site Context 與 Coverage。

**待辦範圍**　缺目標儲存區兩地兩期的五產品讀回。另三種產品須各自核對輸入與發布範圍。

**既有入口與保存責任**　既有產品 assets → publish_all_data_products → DurableProductPublisher 與同一索引。

**檔案範圍與相關測試**

- [oday-data-platform:src/oday_data_platform/defs/products/coverage.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/defs/products/coverage.py)
- [oday-data-platform:src/oday_data_platform/defs/products/market_cells.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/defs/products/market_cells.py)
- [oday-data-platform:src/oday_data_platform/defs/products/catchments.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/defs/products/catchments.py)
- [oday-data-platform:src/oday_data_platform/defs/products/site_context.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/defs/products/site_context.py)
- [oday-data-platform:src/oday_data_platform/defs/products/acquisition.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/defs/products/acquisition.py)
- [oday-data-platform:tests/products/](https://github.com/alfloop-dev/oday-data-platform/tree/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/products/)
- [oday-data-platform:src/oday_data_platform/products/publication.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/products/publication.py)

**接續步驟**

1. 按 Coverage、Market Cell、Catchment、Site Context、Acquisition 原卡列出觀測範圍、期間與版本。由新程序驗實際 backing bytes。
2. 核對同版冪等、換版、撤回與缺件傳遞，交 W09 可讀版本。W32 只認列已有 Collector 接線的產品。

**可驗收的完成條件**

- 至少兩地兩期的資料可由另一 process 經原契約查到，重啟仍存在；不是 Dagster metadata 或 InMemory。
- 同 snapshot 冪等、換 snapshot 新版本、舊版可追溯；缺/舊/不完整資料狀態不被洗成 ready。
- component hash 可用實際 backing bytes 重算；跨產品共用 lineage/period/scope。

**依賴**　[W06](#w06)

**Data Platform 驗證入口**

- `uv run pytest -q tests/products/`

**入口與退役條件**　五個產品沿各自 owner 共用一條發布流程。不要另建發布器或把 metadata 當完整內容。

**查核與歷史依據**　[DPF coverage.py @52c5378](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/defs/products/coverage.py) · [DPF #88](https://github.com/alfloop-dev/oday-data-platform/pull/88) · [DPF #93](https://github.com/alfloop-dev/oday-data-platform/pull/93) · [DPF #97](https://github.com/alfloop-dev/oday-data-platform/pull/97) · [DPF #63](https://github.com/alfloop-dev/oday-data-platform/pull/63) · [DPF site_context.py @e6a4c59](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/src/oday_data_platform/defs/products/site_context.py)

<a id="w08"></a>

### W08｜16 個來源的准入、真實採集與缺口

**來源准入**　P0 ／ 各 DPF-SRC 原 owner；來源政策/排程 owner 整合 ／ 2026-12-30 UTC ／ `DPF-EXTERNAL-SOURCES-REAL-ACQUISITION-261221`

**已核對**　DPF #89、#95 已合併逐來源盤點。16 項設定均停用，14 項 NOT_ACQUIRED，2 項 NO_REAL_ENDPOINT。觀測筆數皆未知。

**待辦範圍**　12 項尚未接上 normalizer。CWA、TDX、RIS 各有局部限制，Google Places 原文禁存。逐項缺件見第 7 節。

**既有入口與保存責任**　EMGI 來源政策及派送 → 既有 adapter → W04 至 W06 → 來源對應產品。

**檔案範圍與相關測試**

- [oday-data-platform:src/oday_data_platform/external/sources/](https://github.com/alfloop-dev/oday-data-platform/tree/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/external/sources/)
- [oday-data-platform:src/oday_data_platform/defs/external/](https://github.com/alfloop-dev/oday-data-platform/tree/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/defs/external/)
- [oday-data-platform:src/oday_data_platform/external/policy/](https://github.com/alfloop-dev/oday-data-platform/tree/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/external/policy/)
- [oday-data-platform:tests/sources/](https://github.com/alfloop-dev/oday-data-platform/tree/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/sources/)

**接續步驟**

1. 沿 #1418 原准入範圍逐項對照端點、更新方式、配額、費用、出處、保存限制與實際主機准入。
2. 依逐來源子卡補正規化或受限處理。按實收、缺頁、隔離、撤銷及未觀測分列，每一類獨立取證交 W32。Google Places 子卡須讀回 no-raw 路徑的程式 SHA 與獨立審閱收據。

逐項工作、狀態及對應測試見[第 7 節](#sources)。

**可驗收的完成條件**

- 16 個來源各有明確已完成/剩餘項與證據，而非一個總 enabled=true；各表與原 task IDs 一致。
- 來源停用/撤銷/超額/缺頁可讀回，沒有把未知改零或估計改觀測。
- 外部資料真實取得；未取得/未准入不改標 SIMULATED。既有 #1418 核准不重問，實際主機、憑證、預算/retention 條件須具體落實。

**依賴**　[W04](#w04)、[W06](#w06)

**Data Platform 驗證入口**

- `uv run pytest -q tests/sources/ tests/external/test_source_update_policy.py tests/deploy/test_external_egress_off.py`

**入口與退役條件**　保留 16 個原任務與單一 EMGI 排程。不能用離線測試、其他來源的核准或歷史探測推定可上線。

**查核與歷史依據**　[DPF #89](https://github.com/alfloop-dev/oday-data-platform/pull/89) · [DPF #95](https://github.com/alfloop-dev/oday-data-platform/pull/95) · [DPF cross-host-readiness-audit.json @52c5378](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/docs/evidence/runtime/DPF-EMGI-CROSS-HOST-READINESS-261227/cross-host-readiness-audit.json) · [議題 #1418](https://github.com/alfloop-dev/odayplus/issues/1418) · [DPF #86](https://github.com/alfloop-dev/oday-data-platform/pull/86) · [Places 單筆路徑審閱條件](https://github.com/alfloop-dev/oday-data-platform/blob/44da8c6d2b4aa77c1e2401b273219829afded74e/docs/design/emgi/v0.4.1/tasks/manifest.json#L141) · [原 verifier PR #82](https://github.com/alfloop-dev/oday-data-platform/pull/82) · [0448211 的審閱狀態](https://api.github.com/repos/alfloop-dev/oday-data-platform/commits/0448211c1df8b88dfbe784b92fee2770f888fc5c/status)

<a id="w09"></a>

### W09｜已發布資料經既有 transport 到 API 與畫面

**環境驗收**　P0 ／ 產品後端 / 資料平台介面 ／ 2026-12-27 ／ `ODP-EMGI-DATA-PLATFORM-TRANSPORT-261221`

**已核對**　#2025 已接上 PublishedProductStoreTransport 與實際應用程式組裝。已有持久發布的讀取途徑。

**待辦範圍**　待部署版核對目標儲存根目錄、前綴、適用範圍及 API／UI 同版重啟讀回。

**既有入口與保存責任**　create_app → PublishedProductStoreTransport.from_environment → DataPlatformClient / MarketDataFacade → Market Intelligence API、UI。

**檔案範圍與相關測試**

- [apps/api/oday_api/main.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/api/oday_api/main.py)
- [modules/external_data/infrastructure/data_platform_client.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/external_data/infrastructure/data_platform_client.py)
- [modules/external_data/application/market_data_facade.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/external_data/application/market_data_facade.py)
- [infra](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/infra)
- [tests/contract/test_market_intelligence_api.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/contract/test_market_intelligence_api.py)
- [tests/integration/test_market_data_facade.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_market_data_facade.py)
- [tests/integration/test_listing_platform_observations.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_listing_platform_observations.py)
- [modules/external_data/infrastructure/published_product_store.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/external_data/infrastructure/published_product_store.py)

**接續步驟**

1. 取 W07 一份已發布且具權限的版本，保留 release、snapshot、hash、tenant 與期間，驗 API、畫面及重啟。
2. 核對過期、撤回、錯租戶、版本不符及讀取失敗。由 W32 另接原始來源與跨主機證據。

**可驗收的完成條件**

- 以既有發布版本驗 store → ODay API → UI 的 release/snapshot/hash。真實來源至畫面的整段收據由 W32 驗收，W09 不反向等待 W32。
- 程序重啟後資料仍由發布端取得；錯租戶、錯版本、來源撤銷、過期資料、傳輸失敗有明確且一致結果。
- 產品 app 不直接呼叫 provider 或 crawler；同一資料沒有兩個生產 facade。

**依賴**　[W07](#w07)、[W10](#w10)

**驗證入口**

- `uv run --frozen pytest -q tests/contract/test_market_intelligence_api.py tests/integration/test_market_data_facade.py tests/integration/test_listing_platform_observations.py`

**入口與退役條件**　沿既有 transport 與 facade。必要來源缺件時顯示 unavailable，不從產品直接抓取。

**查核與歷史依據**　[main.py @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/api/oday_api/main.py) · [#2025](https://github.com/alfloop-dev/odayplus/pull/2025) · [#1929](https://github.com/alfloop-dev/odayplus/pull/1929) · [#1947](https://github.com/alfloop-dev/odayplus/pull/1947) · [data_platform_client.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/external_data/infrastructure/data_platform_client.py) · [main.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/api/oday_api/main.py)

<a id="w10"></a>

### W10｜EMGI 消費契約回歸

**保留回歸**　P0 ／ 產品後端 / EMGI consumer ／ 2026-12-27 ／ `ODP-EMGI-CONSUMER-READBACK-261213`

**已核對**　#1929、#1947 的來源與範圍檢查已整合，#2025 已沿同一 facade 接回 transport。

**待辦範圍**　沒有另開驗證器的缺口。發布契約或部署設定改變時，需在同版重驗拒絕案例。

**既有入口與保存責任**　MarketDataFacade、DataPlatformClient 及原有 listing observations 讀取端。

**檔案範圍與相關測試**

- [modules/external_data/application/market_data_facade.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/external_data/application/market_data_facade.py)
- [modules/external_data/infrastructure/data_platform_client.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/external_data/infrastructure/data_platform_client.py)
- [tests/integration/test_market_data_facade.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_market_data_facade.py)
- [tests/contract/test_market_intelligence_api.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/contract/test_market_intelligence_api.py)
- [tests/integration/test_listing_platform_observations.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_listing_platform_observations.py)

**接續步驟**

1. 核對相同租戶、時間、版本、來源與 coverage 的可用及缺件回應。
2. 把契約回歸交 W09，跨主機與撤回結果交 W32。

**可驗收的完成條件**

- 原 PR 剩餘審查點關閉且必要 CI 通過；每個修正有合法控制與對應失敗例。
- 每項證據明確標註 OFFLINE/整合/已部署，沒有把 consumer 驗證等同 W09 transport。
- 保留已合併產品契約與原 owner。W09 核對已接通的 transport，W32 交真實來源及跨主機收據。
- 資料平台更動published契約時必須保持目前版本/租戶/時間/來源/coverage拒絕規則。

**依賴**　無整張前置卡，按上述條件核對。

**驗證入口**

- `uv run --frozen pytest -q tests/integration/test_market_data_facade.py tests/integration/test_listing_platform_observations.py tests/contract/test_market_intelligence_api.py`

**入口與退役條件**　保留消費端信任邊界，各自沿既有 owner 取證。

**查核與歷史依據**　[market_data_facade.py @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/external_data/application/market_data_facade.py) · [#1929](https://github.com/alfloop-dev/odayplus/pull/1929) · [#1947](https://github.com/alfloop-dev/odayplus/pull/1947) · [#2025](https://github.com/alfloop-dev/odayplus/pull/2025) · [合併 @507daff](https://github.com/alfloop-dev/odayplus/commit/507dafff4d236d21a0c661694f11fd93bef85c48) · [data_platform_client.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/external_data/infrastructure/data_platform_client.py)

<a id="w11"></a>

### W11｜地址搜尋、採用座標與保存讀回

**環境驗收**　P0 ／ 展店前端 / 產品後端 / EMGI ／ 2026-12-30 UTC ／ `ODP-NETWORK-FIND-AREAS-GEOCODER-WIRING-261221`

**關聯任務**　`ODP-EMGI-PROVIDER-ACCEPTANCE-261227`

**已核對**　#2031 已合併搜尋與採用流程。#2185 是 geocode 回歸，#2193 仍為外部來源驗收候選。

**待辦範圍**　待以獲准的地址變更核對真實 provider、候選保存及重新登入後的來源與座標。

**既有入口與保存責任**　FindAreasPanel 搜尋 → /api/v1/operator/network-listings/geocode/search。選取後 onSelect → NetworkFindAreasWorkspace.persistGeocodeAudit → adoptGeocodeCandidate → /geocode/adopt → NetworkListingService.adopt_geocode。

**檔案範圍與相關測試**

- [apps/web/features/operator/network/FindAreasPanel.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/network/FindAreasPanel.tsx)
- [apps/web/features/operator/NetworkFindAreasWorkspace.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/NetworkFindAreasWorkspace.tsx)
- [apps/web/features/operator/network/networkFindAreasLoader.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/network/networkFindAreasLoader.ts)
- [apps/web/src/lib/api/client.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/src/lib/api/client.ts)
- [apps/api/oday_api/main.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/api/oday_api/main.py)
- [modules/opsboard/application/network_listings.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/opsboard/application/network_listings.py)
- [apps/web/features/operator/network/__tests__/NetworkFindAreasGeocoder.test.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/network/__tests__/NetworkFindAreasGeocoder.test.tsx)
- [apps/web/features/operator/network/geocoder/geocoderClient.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/network/geocoder/geocoderClient.ts)
- [apps/web/features/operator/network/HeatZoneMap.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/network/HeatZoneMap.tsx)
- [apps/web/features/operator/network/geocoder/__tests__/geocoderClient.test.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/network/geocoder/__tests__/geocoderClient.test.ts)
- [apps/api/app/routes/operator_modules/network_listings.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/api/app/routes/operator_modules/network_listings.py)
- [tests/unit/test_network_listing_geocode_adoption.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/unit/test_network_listing_geocode_adoption.py)
- [tests/integration/test_live_geocode_provider_adapter.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_live_geocode_provider_adapter.py)

**接續步驟**

1. 核對 approved_geocode_provider 接回既有地理服務與來源准入。搜尋結果與選取操作分別記錄，無有效來源時拒絕保存。
2. 在指定熱區新增候選或更新既有候選時，記下採用回應的 candidate.id、candidate.listingId 與 geocodeReceipt。刷新或重新登入後，以同租戶 GET /api/v1/operator/network-listings，在 candidates 中按 id 找回同一筆，核對 listingId、經緯度、精度及 geocodeProvenance.providerRequestId。同鍵重送須讀回同一候選，其他租戶查無該筆。

**可驗收的完成條件**

- 搜尋地址→採用→保存→刷新→重新登入可讀回同一座標與來源；不只顯示成功 toast。
- 相同操作重試不重建候選；無權/來源不可用不保存不明來源座標。
- 地址新增/修改才呼叫需計費的來源，遵守 #1418 已核准條件。

**依賴**　無整張前置卡，按上述條件核對。

**驗證入口**

- `npm run typecheck --workspace=@oday-plus/web`
- `npm run test --workspace=@oday-plus/web -- features/operator/network/__tests__/NetworkFindAreasGeocoder.test.tsx features/operator/network/__tests__/NetworkFindAreasPackage10.test.tsx features/operator/network/geocoder/__tests__/geocoderClient.test.ts`
- `uv run --frozen pytest -q tests/unit/test_network_listing_geocode_adoption.py tests/integration/test_live_geocode_provider_adapter.py`

**入口與退役條件**　座標與來源由 NetworkListingService 保存。AreaPlanningDraftOwner 僅維護候選 ID 等規劃狀態。與 W33 共用 #2031。

**查核與歷史依據**　[FindAreasPanel.tsx @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/network/FindAreasPanel.tsx) · [#2031](https://github.com/alfloop-dev/odayplus/pull/2031) · [#2185](https://github.com/alfloop-dev/odayplus/pull/2185) · [#2193](https://github.com/alfloop-dev/odayplus/pull/2193) · [議題 #1418](https://github.com/alfloop-dev/odayplus/issues/1418) · [FindAreasPanel.tsx @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/FindAreasPanel.tsx) · [geocoderClient.ts @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/geocoder/geocoderClient.ts) · [採用後重啟讀回測試](https://github.com/alfloop-dev/odayplus/blob/2d40837611dc09a366caf184c8a9777f9396f167/tests/unit/test_network_listing_geocode_adoption.py#L868-L960)

<a id="w12"></a>

### W12｜Listing Radar 照片、版本與歷程

**環境驗收**　P1 ／ Listing 產品 / 前端 / EMGI ／ 2026-12-27 ／ `ODP-LISTING-RADAR-PHOTOS-HISTORY-261221`

**關聯任務**　`ODP-EMGI-PROVIDER-ACCEPTANCE-261227`

**已核對**　#2050、#2061 已合併照片及欄位歷程的讀取與顯示。

**待辦範圍**　待以核准刊登或人工補件驗原圖內容與來源版本，以及拒用、過期與缺圖狀態。

**既有入口與保存責任**　ListingRadarPanel → ListingPhotoHistory / listingHistoryClient → listings/{listing_id}/history、photos/{content_sha256} → 既有 listing_photos。

**檔案範圍與相關測試**

- [apps/web/features/operator/network/ListingRadarPanel.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/network/ListingRadarPanel.tsx)
- [modules/opsboard/application/network_listings.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/opsboard/application/network_listings.py)
- [modules/listing](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/listing)
- [modules/external_data/infrastructure/data_platform_client.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/external_data/infrastructure/data_platform_client.py)
- [tests/integration/test_listing_platform_observations.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_listing_platform_observations.py)
- [apps/web/features/operator/network/ListingPhotoHistory.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/network/ListingPhotoHistory.tsx)
- [apps/web/features/operator/network/listingHistoryClient.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/network/listingHistoryClient.ts)
- [apps/api/app/routes/operator_modules/network_listings.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/api/app/routes/operator_modules/network_listings.py)
- [modules/listing/application/listing_photos.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/listing/application/listing_photos.py)
- [tests/integration/test_listing_photo_provenance.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_listing_photo_provenance.py)
- [apps/web/features/operator/network/__tests__/ListingPhotoHistory.test.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/network/__tests__/ListingPhotoHistory.test.tsx)

**接續步驟**

1. 按同一 listing 讀回歷程、照片摘要與更新時間。人工補件與外部觀測分列。
2. 比較有圖、缺圖、撤銷、失效與跨租戶讀取，復查同一物件重送。

**可驗收的完成條件**

- 有圖、無圖、拒用、失效四種狀態可見；照片/欄位可回溯已發布或人工補件版本。
- 來源更新保留歷史，同一物件不重複建案；跨租戶附件不可讀。

**依賴**　[W09](#w09)

**驗證入口**

- `npm run typecheck --workspace=@oday-plus/web`
- `uv run --frozen pytest -q tests/integration/test_listing_platform_observations.py`
- `uv run --frozen pytest -q tests/integration/test_listing_photo_provenance.py`
- `npm run test --workspace=@oday-plus/web -- features/operator/network/__tests__/ListingPhotoHistory.test.tsx`

**入口與退役條件**　沿原 listing 與照片服務讀取。真實刊登來源的批准與採集交 W08。

**查核與歷史依據**　[ListingRadarPanel.tsx @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/network/ListingRadarPanel.tsx) · [#2050](https://github.com/alfloop-dev/odayplus/pull/2050) · [#2061](https://github.com/alfloop-dev/odayplus/pull/2061) · [#2193](https://github.com/alfloop-dev/odayplus/pull/2193) · [ListingRadarPanel.tsx @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/ListingRadarPanel.tsx) · [network_listings.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/opsboard/application/network_listings.py)

<a id="w13"></a>

### W13｜初評與重評的三項結果讀回

**環境驗收**　P1 ／ 展店後端 / SiteScore / 財務模型 ／ 2026-12-27 ／ `ODP-SITESCORE-V3-FEASIBILITY-ECONOMICS-WIRING-261221`

**關聯任務**　`ODP-SITESCORE-ACTIVATION-READINESS-261227`

**已核對**　#2027 已將 SiteScore v3、可行性與新店財務接入既有評分與決策保存流程。

**待辦範圍**　待以具資格的模型與輸入，從指定環境讀回同一 decision 的三項結果、缺件理由與稽核。

**既有入口與保存責任**　原初評 intake_score_worker、重評 score_execution → 評分、feasibility、economics → 既有 repository → GET 與 SiteScorePanel。

**檔案範圍與相關測試**

- [modules/opsboard/application/network_scoring.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/opsboard/application/network_scoring.py)
- [modules/sitescore/v3/application/service.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/sitescore/v3/application/service.py)
- [modules/site_feasibility/application/service.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/site_feasibility/application/service.py)
- [modules/site_economics/application/service.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/site_economics/application/service.py)
- [shared/infrastructure/persistence/factory.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/shared/infrastructure/persistence/factory.py)
- [tests/integration/test_sitescore_execution_api_composition.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_sitescore_execution_api_composition.py)
- [tests/integration/test_sitescore_execution_postgresql.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_sitescore_execution_postgresql.py)
- [tests/models/test_sitescore_v3_contract.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/models/test_sitescore_v3_contract.py)
- [modules/listing/application/intake_score_delivery.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/listing/application/intake_score_delivery.py)
- [modules/sitescore/application/score_delivery.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/sitescore/application/score_delivery.py)
- [modules/sitescore/application/intake_score_worker.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/sitescore/application/intake_score_worker.py)
- [modules/sitescore/application/score_execution.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/sitescore/application/score_execution.py)
- [apps/worker/oday_worker/handlers.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/worker/oday_worker/handlers.py)

**接續步驟**

1. 分別從初評與重評觸發，核對既有 job、來源、財務假設、參數與 assessment 文件。
2. 比較 PostgreSQL、GET、畫面、稽核及重試結果。驗過期工作拒絕、舊決策相容與缺欄位狀態。

**可驗收的完成條件**

- HTTP/既有 job → 實際計算 → PostgreSQL 結果 → GET/UI/audit 一條鏈可重啟讀回，非直接 new Service 的單元證據。
- 租戶、參數版、來源內容、未知數值、重試及舊 decision 相容性完整；新舊入口不各自保存決策。
- 刪除清單與保留相容責任明列，沒有留下兩套生產分數定義。
- 保留初評/重評各自生命週期；原job重試不重複保存，stale fence拒絕，重評不重新開啟原promotion/initial job。
- 從現有產品入口可觸發三服務，能 GET 讀回分數/區間、適配性、現金流、風險、來源與版本。
- 缺資料有逐欄原因，不用新 /v3 私有流程或第二個 candidate repository。

**依賴**　[W03](#w03)、[W09](#w09)、[W17](#w17)

**驗證入口**

- `uv run --frozen pytest -q tests/integration/test_sitescore_execution_api_composition.py tests/integration/test_sitescore_execution_postgresql.py tests/models/test_sitescore_v3_contract.py`

**入口與退役條件**　兩種生命週期共用評分與保存規則，保留各自去重與版本檢查。正向決策供 W21 治理使用。

**查核與歷史依據**　[network_scoring.py @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/opsboard/application/network_scoring.py) · [#2027](https://github.com/alfloop-dev/odayplus/pull/2027) · [#2192](https://github.com/alfloop-dev/odayplus/pull/2192) · [service.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/sitescore/v3/application/service.py) · [service.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/site_feasibility/application/service.py) · [service.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/site_economics/application/service.py) · [score_execution.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/sitescore/application/score_execution.py) · [network_scoring.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/opsboard/application/network_scoring.py)

<a id="w14"></a>

### W14｜成熟度回歸、誤差門檻與暖機校準

**模型驗證**　P0 ／ SiteScore / HeatZone ML ／ 2026-12-27 ／ `ODP-SITE-HEAT-CALIBRATION-261213`

**關聯任務**　`ODP-SITESCORE-90D-MATURITY-261221`、`ODP-SITESCORE-GATE2-REPORT-261227`

**已核對**　#2013 已修正 90 天店齡、觀測窗與收據，保留 M6/M12。#2190 的 Gate 2 誤差判定仍屬候選。

**待辦範圍**　待核對 MAE 超標時的報表、空間粒度及同批暖機基線。固定 HORIZON_RAMP 不能證明新曲線已校準。

**已合併，保留回歸**　`W14-90D-MATURITY` [#2013](https://github.com/alfloop-dev/odayplus/pull/2013)

**既有入口與保存責任**　opening_outcome 與原 receipt verifier → SiteScore benchmark，HeatZone 由 absorption_inputs → absorption。

**檔案範圍與相關測試**

- [models/sitescore/opening_outcome.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/models/sitescore/opening_outcome.py)
- [product_ops/modeling/sitescore_outcome_benchmark.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/product_ops/modeling/sitescore_outcome_benchmark.py)
- [product_ops/modeling/heatzone_benchmark.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/product_ops/modeling/heatzone_benchmark.py)
- [modules/sitescore/domain/scoring.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/sitescore/domain/scoring.py)
- [modules/heatzone/application/absorption_inputs.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/heatzone/application/absorption_inputs.py)
- [modules/heatzone/v3/absorption.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/heatzone/v3/absorption.py)
- [tests/models/test_sitescore_opening_outcome.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/models/test_sitescore_opening_outcome.py)
- [tests/models/test_heatzone_benchmark.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/models/test_heatzone_benchmark.py)
- [docs/evidence/models/sitescore_gate2_receipt.json](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/evidence/models/sitescore_gate2_receipt.json)
- [docs/evidence/models/sitescore/human-data-gate/DATA_HANDBACK.json](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/evidence/models/sitescore/human-data-gate/DATA_HANDBACK.json)

**接續步驟**

1. 沿 #2190 驗門檻上下與等號、90 天不足及合法零營收。核對來源粒度與時間，不相容時拒絕。
2. 以同 cohort、3 大 27kg 加 3 中 17kg 假設驗 m1/m3/m6/m12、吸收與稀釋，記版本及區間。真實曲線交 W26。

**可驗收的完成條件**

- m1/m3/m6/m12 每一輸出列都附來源、成熟樣本分母、baseline/enhance 版本與區間；不足只回 unknown/限制。
- 同一候選點的區位與租金改變可追到受影響特徵；不把行政區或捷運站 OD 當成街道經過人流。
- API/worker採用的曲線只有一個版本 owner，固定 ramp 被取代時同步移除生產重算路徑。
- 不足 90 天、有矛盾開店日期或觀測窗的列不能當 90d mature；合法零營收仍有效。
- M6/M12 已修規則、完整窗、as_of 拒絕回歸通過。
- 同版 receipt 可重算驗證且明列 baseline/校準版本與粒度。
- 模擬工程保留標準設備假設 3 大 27kg＋3 中 17kg 及其版本；baseline/enhance 在同一 cohort 比較，附不確定區間。真實暖機成效校準仍屬 W26。
- 不足 90 天或日期/觀測窗矛盾不得列成熟樣本；M6/M12 既有修正保持；相同資料可重算同版收據。

**依賴**　[W03](#w03)

**驗證入口**

- `uv run --frozen pytest -q tests/models/test_heatzone_benchmark.py tests/models/test_sitescore_opening_outcome.py modules/heatzone/tests/test_absorption_inputs.py modules/heatzone/tests/test_absorption.py`

**入口與退役條件**　沿用原成熟度及曲線 owner。W08 僅影響需真實外部觀測的校準。

**查核與歷史依據**　[opening_outcome.py @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/models/sitescore/opening_outcome.py) · [#1937](https://github.com/alfloop-dev/odayplus/pull/1937) · [#1981](https://github.com/alfloop-dev/odayplus/pull/1981) · [#2013](https://github.com/alfloop-dev/odayplus/pull/2013) · [#2190](https://github.com/alfloop-dev/odayplus/pull/2190) · [#1981 討論](https://github.com/alfloop-dev/odayplus/pull/1981#issuecomment-7763115867) · [opening_outcome.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/models/sitescore/opening_outcome.py#L1184-L1240) · [scoring.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/sitescore/domain/scoring.py#L37) · [absorption_inputs.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/heatzone/application/absorption_inputs.py#L417-L426) · [opening_outcome.py @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/models/sitescore/opening_outcome.py#L1184-L1245)

<a id="w15"></a>

### W15｜Forecast 根因證據與未支援因子

**補齊證據**　P1 ／ ForecastOps / 營運分析 ／ 2026-12-27 ／ `ODP-FORECAST-ROOT-CAUSE-STAGE-C-261221`

**已核對**　#2039 已接上 ScopedDiagnosticEvidenceReader 與 TraceableEvidenceRootCauseMethod。Seasonality、Competitor 仍明列 unknown。

**待辦範圍**　待逐因子核對 11 類診斷與畫面。季節性、競爭訊號只在有適用證據時補判定。

**既有入口與保存責任**　原診斷讀取端 → root_cause_evidence → root_cause → Forecast 與營運畫面。

**檔案範圍與相關測試**

- [modules/forecastops/application/root_cause_evidence.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/forecastops/application/root_cause_evidence.py)
- [modules/forecastops/domain/root_cause.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/forecastops/domain/root_cause.py)
- [tests/integration/test_forecastops_root_cause_evidence.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_forecastops_root_cause_evidence.py)
- [tests/integration/test_forecastops_diagnostic_evidence_postgresql.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_forecastops_diagnostic_evidence_postgresql.py)
- [tests/contract/test_root_cause_contract_disposition.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/contract/test_root_cause_contract_disposition.py)

**接續步驟**

1. 用同一模擬批次覆蓋施工、停機、促銷與反例，核對來源、時點、租戶、計算理由及重跑結果。
2. 對無資料或不支援因子保留 unknown，逐項標記需 W08 的外部訊號及其期間。

**可驗收的完成條件**

- 每種因子至少有支持、反例、缺資料情境；模擬施工/停機/促銷可追到具體事件與時間。
- 無資料維持 unknown，重跑同版本可重現；過期/未來/外租戶訊號不成為根因證據。
- UI 顯示依據與限制，沒有額外根因 repository 或獨立影子評估器。
- 每個非 unknown 判定可讀回原始 source id/version/time、計算與理由。
- 缺資料維持 unknown，不把相似趨勢或相關性冒稱因果。

**依賴**　[W01](#w01)

**驗證入口**

- `uv run --frozen pytest -q tests/integration/test_forecastops_root_cause_evidence.py tests/integration/test_forecastops_diagnostic_evidence_postgresql.py tests/contract/test_root_cause_contract_disposition.py`

**入口與退役條件**　沿原 Stage C 保存與顯示，不以相關性取代因果證據。

**查核與歷史依據**　[root_cause_evidence.py @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/forecastops/application/root_cause_evidence.py) · [#2039](https://github.com/alfloop-dev/odayplus/pull/2039) · [root_cause_evidence.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/forecastops/application/root_cause_evidence.py) · [root_cause.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/forecastops/domain/root_cause.py)

<a id="w16"></a>

### W16｜相似店與對照配對品質

**模型驗證**　P1 ／ ML / AdLift / 相似店檢索 ／ 2026-12-27 ／ `ODP-SIMILAR-CONTROL-CONTEXT-MATCHING-261221`

**已核對**　#2023 的 match_controls_with_diagnostics 已納入 StoreContext、觀測時點與混雜因素。

**待辦範圍**　待在同一干預案例讀回排除、有效分母、處置前平衡與 placebo 結果。

**既有入口與保存責任**　AdLift 既有 application → domain.incrementality.match_controls_with_diagnostics → Growth 報告。

**檔案範圍與相關測試**

- [modules/adlift/domain/incrementality.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/adlift/domain/incrementality.py)
- [modules/adlift/application/incrementality.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/adlift/application/incrementality.py)
- [modules/sitescore/domain/scoring.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/sitescore/domain/scoring.py)
- [tests/integration/test_adlift_incrementality.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_adlift_incrementality.py)

**接續步驟**

1. 以處置前的促銷、施工、停機與未知事件核對配對清單及排除理由。外部因子按 W08 可用程度揭露。
2. 對照 W19 同一 action 的報表，保存平衡、干預前趨勢、placebo 與樣本數。

**可驗收的完成條件**

- 有促銷/施工/停機的模擬控制店不會被當乾淨對照；未知事件反映不確定性。
- 配對理由及對照數能讀回，缺對照不得顯示有效因果效果。
- 計算只使用處置前可知資訊；不是使用未來 outcome 反選對照。
- 混雜事件影響的控制店有明確排除/降級，未知事件不當不存在。
- 相同輸入可重現控制集；有效對照數與效果分母一致。
- 沿既有 matcher 驗證配對前後平衡、有效對照數、干預前趨勢與 placebo；不得用未來 outcome 反選控制店。

**依賴**　[W01](#w01)、[W19](#w19)

**驗證入口**

- `uv run --frozen pytest -q tests/integration/test_adlift_incrementality.py`

**入口與退役條件**　共用既有 matcher。只需 W19 的 action 與觀測版本，配對完成才評估效果。

**查核與歷史依據**　[incrementality.py @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/adlift/domain/incrementality.py) · [#2023](https://github.com/alfloop-dev/odayplus/pull/2023) · [#1959](https://github.com/alfloop-dev/odayplus/pull/1959) · [incrementality.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/adlift/domain/incrementality.py#L490-L534) · [incrementality.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/adlift/application/incrementality.py)

<a id="w17"></a>

### W17｜同版財務假設、估值與規劃輸入

**環境驗收**　P0 ／ 財務模型 / 決策整合 ／ 2026-12-27 ／ `ODP-ECONOMICS-AVM-BASIS-261213`

**已核對**　#1939 與 #2015 已有財務內容綁定及模擬資料對帳。NetPlan 沿既有服務檢查財務基準。

**待辦範圍**　待指定批次讀回 Site Economics、AVM 及 NetPlan 的期間、幣別、版本與差異理由。

**既有入口與保存責任**　Site Economics 與 AVM 各自計算 → NetPlanEmgiIntegrationService._check_financial_basis → 規劃輸入。

**檔案範圍與相關測試**

- [modules/site_economics/domain/models.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/site_economics/domain/models.py)
- [modules/site_economics/domain/simulator.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/site_economics/domain/simulator.py)
- [modules/site_economics/application/service.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/site_economics/application/service.py)
- [modules/avm/domain/valuation.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/avm/domain/valuation.py)
- [modules/avm/application/valuation.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/avm/application/valuation.py)
- [modules/netplan/integrations/emgi.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/netplan/integrations/emgi.py)
- [tests/integration/test_netplan_economics_content_binding.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_netplan_economics_content_binding.py)
- [modules/avm/tests/test_avm_depreciation_contract.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/avm/tests/test_avm_depreciation_contract.py)

**接續步驟**

1. 固定同一 as_of 與假設摘要，核對各估值視角、現金流、缺成本及範圍。
2. 驗錯版、內容更動與舊核准失效。交 W13 及 W18 已核對的輸入，報表由 W29 核對。

**可驗收的完成條件**

- 財務服務/repository與NetPlan現有adapter有同版as_of、貨幣/期間、assumption及來源版本的讀回；本卡交出可供W13組裝的財務文件。UI/export一致性由W13/W29接續，不形成互等。
- AVM 不 import SiteEconomics 代算資產折舊；原契約測試維持。
- NetPlan 不用另一套手算財務數字，錯版/內容改動無法沿用舊核准。
- NetPlan adapter不重算SiteEconomics，solver只消費adapter已核對的版本化財務輸入；OpsBoard核准evidence沿原integrations/emgi.py查核，不新建approval store。
- 相同案例的參數/期間/hash一致，差異可由各估值視角的正式定義解釋。
- 未知成本不補零；缺假設顯示原因。

**依賴**　[W01](#w01)

**驗證入口**

- `uv run --frozen pytest -q tests/domain/test_site_economics.py modules/avm/tests/test_avm_depreciation_contract.py tests/integration/test_netplan_economics_content_binding.py`

**入口與退役條件**　AVM 獨立處理折舊，adapter 負責版本驗證。求解器不重算財務輸入。

**查核與歷史依據**　[models.py @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/site_economics/domain/models.py) · [#1939](https://github.com/alfloop-dev/odayplus/pull/1939) · [#2015](https://github.com/alfloop-dev/odayplus/pull/2015) · [ODP_AVM_DEPRECIATION_CONTRACT_2026-09-03.md](../../design/ODP_AVM_DEPRECIATION_CONTRACT_2026-09-03.md) · [emgi.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/netplan/integrations/emgi.py) · [simulator.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/site_economics/domain/simulator.py) · [valuation.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/avm/domain/valuation.py) · [test_netplan_economics_content_binding.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_netplan_economics_content_binding.py)

<a id="w18"></a>

### W18｜NetPlan 跨期求解、核准與選定方案

**環境驗收**　P0 ／ 最佳化 / NetPlan ／ 2026-12-27 ／ `ODP-NETPLAN-MULTIPERIOD-001`

**已核對**　#1931 的多期 CP-SAT 已合併，正式路徑含 _solve_ortools_cp_sat。

**待辦範圍**　待同版 API、worker、核准、UI 及重啟讀回，含不可行與逾時案例。

**既有入口與保存責任**　NetPlan production / planning → solver.netplan → 原方案與核准儲存 → 展店畫面。

**檔案範圍與相關測試**

- [modules/netplan/application/production.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/netplan/application/production.py)
- [modules/netplan/application/planning.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/netplan/application/planning.py)
- [solver/netplan/model.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/solver/netplan/model.py)
- [solver/netplan/lease.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/solver/netplan/lease.py)
- [solver/netplan/optimizer.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/solver/netplan/optimizer.py)
- [tests/integration/test_netplan_production_constraints.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_netplan_production_constraints.py)
- [tests/integration/test_netplan_hard_constraints.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_netplan_hard_constraints.py)
- [tests/solver/test_lease_admissibility.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/solver/test_lease_admissibility.py)

**接續步驟**

1. 使用 W17 的版本化輸入驗單期與多期，對照資本、人力、產能、租約、同址及遷移限制。
2. 保存求解狀態、每期方案、不可行原因及核准回讀。交 W21 expansion 使用實際 scenario。

**可驗收的完成條件**

- 由正式 API/worker 觸發真正 CP-SAT；每一硬約束都有可行與違反例。
- 單期契約保持，跨期不超資本/人力/產能、不越租約，不雙算收益或同時遷移與留守。
- 求解結果、infeasibility、核准與後續執行狀態持久化可讀，未把 local reference test 當正式 CP-SAT 證據。
- 同候選必要 CI 與獨審通過且合併。
- 跨期不重算收益、不超額、不雙重占點；不可行與 timeout 如實回報。
- 已保存結果、核准與 UI 選定方案綁同一版本。
- 已合併證據與指定環境驗收分列；求解結果、備選方案、核准及 UI 對上同一版本與期間，正常拒絕/timeout 如實呈現。

**依賴**　[W17](#w17)

**驗證入口**

- `uv run --frozen pytest -q modules/netplan/tests/test_netplan_production_execution.py tests/integration/test_netplan_hard_constraints.py tests/integration/test_netplan_production_constraints.py tests/solver/test_lease_admissibility.py`

**入口與退役條件**　沿用現有求解與核准入口，保持財務 adapter 分工。

**查核與歷史依據**　[production.py @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/netplan/application/production.py) · [#1931](https://github.com/alfloop-dev/odayplus/pull/1931) · [議題 #1952](https://github.com/alfloop-dev/odayplus/issues/1952) · [#1931 討論](https://github.com/alfloop-dev/odayplus/pull/1931#issuecomment-7766481270) · [run 49788208224](https://github.com/alfloop-dev/odayplus/actions/runs/49788208224) · [production.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/netplan/application/production.py) · [run 49788208224](https://github.com/alfloop-dev/odayplus/actions/runs/49788208224/job/153388946495) · [#1993](https://github.com/alfloop-dev/odayplus/pull/1993) · [production.py @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/modules/netplan/application/production.py#L501-L616) · [network_rebalance.py @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/modules/opsboard/application/network_rebalance.py#L49)

<a id="w19"></a>

### W19｜調價與活動效果的成熟讀回

**環境驗收**　P0 ／ PriceOps / AdLift / InterventionOps ／ 2026-12-27 ／ `ODP-ACTION-OUTCOME-261213`

**關聯任務**　`ODP-PRICEOPS-AUDIT-REASON-261221`、`ODP-SIMILAR-CONTROL-CONTEXT-MATCHING-261221`

**已核對**　#1959、#2023、#2028 已有動作結果、配對診斷與 PriceOps 稽核原因。

**待辦範圍**　待同一 action / campaign 串回已保存的報表、觀測成熟度、重試與角色讀回。

**既有入口與保存責任**　Growth / PriceOps → Intervention workflow 與 observation_worker → AdLift → Growth 報表。

**檔案範圍與相關測試**

- [modules/intervention/domain/lifecycle.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/intervention/domain/lifecycle.py)
- [modules/intervention/application/workflow.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/intervention/application/workflow.py)
- [modules/intervention/workers/observation_worker.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/intervention/workers/observation_worker.py)
- [modules/adlift/application/incrementality.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/adlift/application/incrementality.py)
- [tests/integration/test_intervention_workflow.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_intervention_workflow.py)
- [tests/integration/test_adlift_incrementality.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_adlift_incrementality.py)
- [tests/contract/test_intervention_lifecycle_audit_readback.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/contract/test_intervention_lifecycle_audit_readback.py)
- [apps/web/features/operator/growthViewModel.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/growthViewModel.ts)
- [apps/api/app/routes/operator_modules/growth.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/api/app/routes/operator_modules/growth.py)
- [apps/api/app/routes/adlift.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/api/app/routes/adlift.py)

**接續步驟**

1. 保留 action ID、操作者、reason 與來源版本，驗重送不重做。把處置前資料交 W16。
2. 驗未成熟、後續 sweep、混雜與對照不足，讀回 job、結果與 audit。效果判讀引用 W16 的配對分母。

**可驗收的完成條件**

- 一個模擬調價/活動能從建議走到結果讀回，同一 action 不重複執行。
- 對照不足/混雜嚴重不能標有效；未成熟案件在後續 sweep 被再次處理。
- 只完成 action-outcome 基礎，不以此啟動 bandit/RL 或宣稱真實收益提升。
- 同版來源身份、結果與稽核可讀回；重試不重建業務動作。
- 成熟度與因果可信度分別揭露；未啟用自動bandit作完成條件。
- 現用Growth畫面能由同一action/campaign追到已保存AdLift report/job，而非僅顯示demo效果欄。

**依賴**　[W01](#w01)

**驗證入口**

- `uv run --frozen pytest -q tests/integration/test_intervention_workflow.py tests/integration/test_adlift_incrementality.py tests/contract/test_intervention_lifecycle_audit_readback.py`

**入口與退役條件**　沿原干預生命週期，成熟度與因果可信度分開判讀，無須啟動自動決策。

**查核與歷史依據**　[lifecycle.py @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/intervention/domain/lifecycle.py) · [#1959](https://github.com/alfloop-dev/odayplus/pull/1959) · [#2023](https://github.com/alfloop-dev/odayplus/pull/2023) · [#2028](https://github.com/alfloop-dev/odayplus/pull/2028) · [#1938](https://github.com/alfloop-dev/odayplus/pull/1938) · [#1954](https://github.com/alfloop-dev/odayplus/pull/1954) · [#1959 討論](https://github.com/alfloop-dev/odayplus/pull/1959#issuecomment-7727625776) · [workflow.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/intervention/application/workflow.py) · [observation_worker.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/intervention/workers/observation_worker.py) · [incrementality.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/adlift/application/incrementality.py) · [growthViewModel.ts @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/growthViewModel.ts)

<a id="w20"></a>

### W20｜訓練、回測、發布與回滾的分模型收據

**模型驗證**　P0 ／ ML / LearningHub ／ 2026-12-29 UTC ／ `ODP-AI-MODEL-VALIDATION-001`

**關聯任務**　`ODP-MODEL-QUALITY-VALIDATION-BINDING-261221`、`ODP-PRODUCTION-MODEL-REGISTRY-001`、`ODP-DEV-SEED-TRAIN-ORIGIN-261227`

**已核對**　#2017 已修正品質缺值與 ValidationRun 身分綁定。#2002 允許 shadow 使用 automated-validation-gate，CANARY/FULL 仍須獨立核准。 #2230 的隔離效能測試在 180 秒上限內經 release 入口完成 SiteScore 盤點，耗時 29.07 秒。

**待辦範圍**　Dev 上次盤點逾時，數量未知。沿原卡重驗。Forecast v3 仍有 2,957 筆缺 confidence。#2206 工具待審，#2271 只改善拒絕收據。仍缺同版訓練、留出集、製品、推論與回滾證據。

**已合併，保留回歸**　`W20-SOURCE-QUALITY` [#2017](https://github.com/alfloop-dev/odayplus/pull/2017)、`W20-VALIDATION-IDENTITY` [#2017](https://github.com/alfloop-dev/odayplus/pull/2017)、`W20-TIER1-SHADOW-CONTRACT` [#2002](https://github.com/alfloop-dev/odayplus/pull/2002)

**既有入口與保存責任**　model-ready storage / contracts → 原 train 與 backtest → ValidationRun、registry → LearningHub release。

**檔案範圍與相關測試**

- [models/shared_ml/backtest.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/models/shared_ml/backtest.py)
- [models/shared_ml/registry.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/models/shared_ml/registry.py)
- [modules/learninghub/application/release.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/learninghub/application/release.py)
- [modules/learninghub/tests/test_backtest_release_gate.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/learninghub/tests/test_backtest_release_gate.py)
- [product_ops/modeling](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/product_ops/modeling)
- [tests/integration/test_model_registry_artifacts.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_model_registry_artifacts.py)
- [models/model_ready/contracts.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/models/model_ready/contracts.py)
- [models/model_ready/storage.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/models/model_ready/storage.py)
- [product_ops/modeling/release.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/product_ops/modeling/release.py)
- [tests/integration/test_model_training_release.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_model_training_release.py)
- [tests/integration/test_learninghub_release.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_learninghub_release.py)

**接續步驟**

1. 先由原模型和資料負責人確認 confidence 的量測來源、可用時點與版本。核對 inventory、prepare_model_rows 和快照逐筆傳遞，缺值仍拒絕。依 W02、W03、W14 對應模型取資料。核對實際安裝版本，分開 health、state、train、register、inference、rollback。
2. 保存 estimator、時間與地理分割、OOF 與 pre_cutoff_refit、各分群分母及基線差異。驗低品質、錯模型、錯版拒絕。
3. 以同一 artifact 驗重啟，核對 alias、回滾及審批角色。拒絕借用其他模型或環境的結果。

**驗收範圍**　按原任務標明的 Tier 與環境取證。未標明仍依 Tier 2，正式發布及高風險操作沿原核准規則。

**可驗收的完成條件**

- 訓練過程、artifact 與獨立留出資料有證據，測試手工指定 metrics 不算模型品質。
- 同版重啟可推論，rollback 回原 artifact；模型/資料版本錯配拒絕。
- SIMULATED business data 的誤差只做工程與情境比較；真實營運品質評估明列到 W26。
- 低品質/缺測資料不再因預設1.0被當成已量測高品質。
- 同snapshot但不同模型/版本的validation在共用寫入/發布owner拒絕，GET及runtime讀回仍一致。
- 每模型有dataset、artifact、code、model、baseline與分群/分期分母；failed候選無有效PASSED殘留。
- 實際訓練artifact與temporal pre_cutoff_refit、OOF指標來源清楚區分；遠端證據不挪用本機/fixture。
- Forecast、SiteScore、HeatZone、AVM 各自列明適用指標、樣本分母與不足；各模型的 baseline/enhance 使用相同時間／地理切分作比較，沿原訓練與 backtest owner 保存 split 版本。
- 遠端 ACTION=state/health、實際 train、register、inference/rollback 各有清楚證據，不以 workflow 名稱或 success 混算。
- 低品質/缺測資料不因 mapping 預設值變成 1.0；錯模型/版本 validation 在原共用寫入與發布邊界拒絕。
- 所有模型按同一時間／地理 split 比較 baseline/enhance，保留原卡對各模型分母、真實 estimator、重啟與 rollback 的要求。
- shadow 可接受有效的 automated-validation-gate 核准。CANARY/FULL 拒絕自動核准，保留獨立角色、版本、時間與回滾要求。

**依賴**　[W02](#w02)、[W03](#w03)、[W14](#w14)

**驗證入口**

- `uv run --frozen pytest -q modules/learninghub/tests/test_backtest_release_gate.py tests/integration/test_model_registry_artifacts.py`

**入口與退役條件**　品質及身分檢查沿既有寫入、發布與讀取邊界。shadow 的自動核准不延伸至 CANARY 或 FULL。

**查核與歷史依據**　[backtest.py @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/models/shared_ml/backtest.py) · [#2002](https://github.com/alfloop-dev/odayplus/pull/2002) · [#2017](https://github.com/alfloop-dev/odayplus/pull/2017) · [#2064](https://github.com/alfloop-dev/odayplus/pull/2064) · [#2192](https://github.com/alfloop-dev/odayplus/pull/2192) · [#2196](https://github.com/alfloop-dev/odayplus/pull/2196) · [#1956](https://github.com/alfloop-dev/odayplus/pull/1956) · [#1940](https://github.com/alfloop-dev/odayplus/pull/1940) · [#1935](https://github.com/alfloop-dev/odayplus/pull/1935) · [#1970](https://github.com/alfloop-dev/odayplus/pull/1970) · [#1970 討論](https://github.com/alfloop-dev/odayplus/pull/1970#issuecomment-7724741878) · [#1958 討論](https://github.com/alfloop-dev/odayplus/pull/1958#issuecomment-7735934902) · [test_model_training_release.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_model_training_release.py#L3406) · [test_model_training_release.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_model_training_release.py#L4554) · [contracts.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/models/model_ready/contracts.py#L117) · [release.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/product_ops/modeling/release.py#L1247) · [release.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/learninghub/application/release.py#L419) · [release.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/learninghub/application/release.py#L2306) · [learninghub.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/api/app/routes/learninghub.py#L675) · [test_model_registry_artifacts.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_model_registry_artifacts.py#L1156) · [#1995](https://github.com/alfloop-dev/odayplus/pull/1995) · [contracts.py @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/models/model_ready/contracts.py#L117-L150) · [release.py @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/product_ops/modeling/release.py#L1247-L1255) · [release.py @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/modules/learninghub/application/release.py#L419-L465) · [release.py @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/modules/learninghub/application/release.py#L2306-L2350) · [run 50617162498](https://github.com/alfloop-dev/odayplus/actions/runs/50617162498/job/156186445525) · [run 50617366007](https://github.com/alfloop-dev/odayplus/actions/runs/50617366007/job/156187076919) · [tiered-acceptance-policy.md @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/docs/evidence/runtime/ODP-CORE-OPS-PROD-READINESS-PACK-001/tiered-acceptance-policy.md) · [contracts.py @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/models/model_ready/contracts.py#L469-L530) · [量測定義](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/data/MODEL_READY_FIELD_LINEAGE.md#L73) · [快照品質檢查](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/learninghub/domain/dataset_snapshot.py#L462-L465) · [#2206](https://github.com/alfloop-dev/odayplus/pull/2206) · [作業 52189822589](https://github.com/alfloop-dev/odayplus/actions/runs/52189822589) · [#2230](https://github.com/alfloop-dev/odayplus/pull/2230) · [#2271](https://github.com/alfloop-dev/odayplus/pull/2271)

<a id="w21"></a>

### W21｜依既有 runner 分別驗收六條模擬營業旅程

**分組驗收**　P0 ／ QA / 產品整合 / 各流程 owner ／ 2026-12-29 UTC ／ `ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001`

**關聯任務**　`ODP-BUSINESS-SIM-E2E-001`、`ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001-DEV-13`

**已核對**　#1996、#1998、#1999、#2028 與 #2199 已合併。Dev 作業 52531949718 環境檢查 83/83。兩租戶啟用受邀帳號各 10、7 個。六組正式驗收均為 NOT_ADMITTED。舊版加盟主模擬實跑 40/41，缺回報稽核。

**待辦範圍**　核對既有受邀角色與新版授權範圍。沿原 runner 重跑 #2266 修正後的加盟主流程，補其餘五組業務紀錄及同版收據。兩租戶已完成的 SiteScore 決策各 0 筆，這一項只影響治理。

**已合併，保留回歸**　`W21-PRICEOPS-AUDIT-REASON` [#2028](https://github.com/alfloop-dev/odayplus/pull/2028)

**既有入口與保存責任**　delivery_toolchain/e2e/live_business_journeys.py 的 --journey 與 execution_admitted → 各業務 HTTP 與讀回 → check_live_e2e_gate.py。

**檔案範圍與相關測試**

- [delivery_toolchain/e2e/live_business_journeys.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/delivery_toolchain/e2e/live_business_journeys.py)
- [delivery_toolchain/e2e/check_live_e2e_gate.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/delivery_toolchain/e2e/check_live_e2e_gate.py)
- [tests/e2e/test_live_business_journeys.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/e2e/test_live_business_journeys.py)
- [tests/e2e/test_live_e2e_gate.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/e2e/test_live_e2e_gate.py)
- [tests/e2e/test_live_e2e_gate_dev_admin.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/e2e/test_live_e2e_gate_dev_admin.py)
- [tests/e2e/test_live_journey_evidence_coverage.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/e2e/test_live_journey_evidence_coverage.py)
- [apps/api/app/routes/priceops.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/api/app/routes/priceops.py)
- [modules/priceops/domain/pricing.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/priceops/domain/pricing.py)
- [shared/identity/invitation_provenance.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/shared/identity/invitation_provenance.py)
- [modules/priceops/application/pricing.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/priceops/application/pricing.py)
- [apps/web/features/operator/OperatorConsole.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/OperatorConsole.tsx)
- [apps/web/features/operator/GrowthWorkspace.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/GrowthWorkspace.tsx)
- [apps/web/features/operator/growthViewModel.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/growthViewModel.ts)
- [apps/web/features/operator/PriceOpsWorkbench.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/PriceOpsWorkbench.tsx)
- [apps/web/features/operator/priceOpsApi.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/priceOpsApi.ts)

**接續步驟**

1. 依 dev-prerequisites、#2166 與實際合併版核對邀請角色、外租戶本人可讀、反向拒絕、紀錄 ID 與部署版本。
2. 依第 6 節逐組驗證。同步路徑驗同筆狀態與稽核，非同步路徑才要求相應 job 終態與重放。
3. 治理另備兩租戶完成的決策、有效待核准單與匯出權限。保留各組收據後，再交同版全部六組的母卡驗收。

逐組前置及適用的工作終態見[第 6 節](#journeys)。

**驗收範圍**　按原任務標明的 Tier 與環境取證。未標明仍依 Tier 2，正式發布及高風險操作沿原核准規則。

**可驗收的完成條件**

- 六組各有操作、持久化、稽核與適用的重試／重啟證據。依 JourneySpec 核對非同步工作終態或政策隔離，同步操作不要求不存在的 worker。
- 403/404 必須能證明對應權限或存在性控制，不能單憑404就當跨租戶隔離成功。
- 報告分別標示資料來源=SIMULATED、執行環境、執行方式與驗收範圍，不冒稱真實營運準確率或 production GO。
- 6條實際HTTP/UI流程各有寫入ID、同範圍GET與audit讀回，且無跨租戶/店污染。
- 角色驗證、PriceOps action reason與模型/來源版本可逐筆追溯。
- SIMULATED工程驗收與LIVE/UAT/GO分開，不能用dev-admin部署綠燈替代。
- 由正確角色執行匯出／核准，不放寬角色或自我核准；逐次收據保存 runner hash、receipt seal、環境 SHA、原始命令及結果。
- 邀請、接受、角色組合及 scope 沿現行角色規則逐組核對。收據身分與實際操作一致，歷史角色數不能代替權限驗證。
- 每條業務流程均有同筆持久化與 audit 讀回；完整旅程通過須有實跑收據，不能把程式合併當驗收。
- 模擬資料工程、Tier1 staging 自動多角色驗收、Tier2 production 人工核准依當前政策分列；原角色與正式核准信任邊界保持。
- 治理完成須同時有本次決策及本次 canonical evidence export；獨立匯出角色與批准角色依原規則分工。
- Growth／PriceOps 讀寫 header 與已驗證 activeRoleId 一致，適用使用者可操作、無權角色仍拒絕。
- 正式母卡的同版全六旅程收據通過後才結案；本地 runner 測試、PR body 的局部瀏覽器實測不代替全流程收據。
- SIMULATED 限有效的 Dev dev-admin 與指定模擬租戶，LIVE 須 full。依各自 exporter 規則驗角色與來源，禁止改標或以平台管理員代替業務角色。

**依賴**　各組分開核對，見[第 6 節](#journeys)。

**驗證入口**

- `uv run --frozen pytest -q tests/e2e/test_live_business_journeys.py tests/e2e/test_live_e2e_gate.py tests/e2e/test_live_e2e_gate_dev_admin.py tests/e2e/test_live_journey_evidence_coverage.py`
- 依原卡準備指定環境後，用 delivery_toolchain/e2e/live_business_journeys.py 的 --journey 分組讀回，再交同版全六組收據。

**入口與退役條件**　沿 #1891 母卡與 #2199 接續。SIMULATED 使用適用的 Dev 准入規則，與 LIVE、full、正式 GO 各自驗證。沒有 W32 全域先決條件。

**查核與歷史依據**　[live_business_journeys.py @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/delivery_toolchain/e2e/live_business_journeys.py) · [#1891](https://github.com/alfloop-dev/odayplus/pull/1891) · [#1930](https://github.com/alfloop-dev/odayplus/pull/1930) · [#1996](https://github.com/alfloop-dev/odayplus/pull/1996) · [#1998](https://github.com/alfloop-dev/odayplus/pull/1998) · [#1999](https://github.com/alfloop-dev/odayplus/pull/1999) · [#2028](https://github.com/alfloop-dev/odayplus/pull/2028) · [#2125](https://github.com/alfloop-dev/odayplus/pull/2125) · [#2199](https://github.com/alfloop-dev/odayplus/pull/2199) · [run 52030009768](https://github.com/alfloop-dev/odayplus/actions/runs/52030009768) · [dev-prerequisites.md @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/evidence/runtime/ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001/dev-prerequisites.md) · [#2166](https://github.com/alfloop-dev/odayplus/pull/2166) · [#1926](https://github.com/alfloop-dev/odayplus/pull/1926) · [#1960 討論](https://github.com/alfloop-dev/odayplus/pull/1960#issuecomment-7722659611) · [#1982](https://github.com/alfloop-dev/odayplus/pull/1982) · [invitation_provenance.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/shared/identity/invitation_provenance.py#L64) · [priceops.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/api/app/routes/priceops.py#L1691-L1714) · [pricing.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/priceops/domain/pricing.py#L351-L361) · [live_business_journeys.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/delivery_toolchain/e2e/live_business_journeys.py) · [#1985](https://github.com/alfloop-dev/odayplus/pull/1985) · [invitation_provenance.py @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/shared/identity/invitation_provenance.py#L130-L165) · [priceops.py @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/apps/api/app/routes/priceops.py#L1691-L1717) · [pricing.py @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/modules/priceops/domain/pricing.py#L351-L362) · [#2001](https://github.com/alfloop-dev/odayplus/pull/2001) · [live_business_journeys.py @74e7143](https://github.com/alfloop-dev/odayplus/blob/74e714383a2f8cede75c030bd84f307c09a551fb/delivery_toolchain/e2e/live_business_journeys.py) · [growthViewModel.ts @1e178ad](https://github.com/alfloop-dev/odayplus/blob/1e178ad8d36c83d65088a9a884a9b2ce0745f02a/apps/web/features/operator/growthViewModel.ts) · [tiered-acceptance-policy.md @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/docs/evidence/runtime/ODP-CORE-OPS-PROD-READINESS-PACK-001/tiered-acceptance-policy.md) · [Dev 環境與角色計數](https://github.com/alfloop-dev/odayplus/actions/runs/52043670671) · [作業 52531949718](https://github.com/alfloop-dev/odayplus/actions/runs/52531949718) · [#2266](https://github.com/alfloop-dev/odayplus/pull/2266)

<a id="w22"></a>

### W22｜五項管理能力與 F11 分級驗收

**分組驗收**　P1 ／ Web QA / 治理產品 / 維運 ／ 2026-12-27 ／ `ODP-P10-REMOTE-VISUAL-APPROVAL-001`

**關聯任務**　`ODP-P10-GANTT-VIEW-TOGGLE-CONTRAST-261227`

**已核對**　#2002 已有非正式環境旗標稽核，#2008 已處理雷達與刊登別名，#2175 推進甘特圖。#2037 仍未合併。

**待辦範圍**　待對應版本、適用層級的視覺複驗與五項持久讀回。甘特圖切換對比及未通過的紀錄須保留。

**已合併，保留回歸**　`W22-TIER1-INTAKE-FLAG` [#2002](https://github.com/alfloop-dev/odayplus/pull/2002)

**既有入口與保存責任**　既有管理 controller 與 API → 持久化及 audit。F11 依 check_product_grade_ci_gates.py 的 REQUIRED_VISUAL_ROUTES 驗證。

**檔案範圍與相關測試**

- [apps/web/features/operator](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator)
- [apps/web/features/shell](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/shell)
- [modules/notifications](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/notifications)
- [tests/visual](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/visual)
- [apps/web/src/app/operator/operator-layout.css](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/src/app/operator/operator-layout.css)
- [tests/e2e/operator-shell-layout.spec.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/e2e/operator-shell-layout.spec.ts)
- [delivery_toolchain/e2e/check_product_grade_ci_gates.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/delivery_toolchain/e2e/check_product_grade_ci_gates.py)
- [tests/e2e/test_package10_product_grade_ci_gate.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/e2e/test_package10_product_grade_ci_gate.py)
- [shared/infrastructure/persistence/feature_flags.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/shared/infrastructure/persistence/feature_flags.py)
- [tests/integration/test_platform_feature_flags_durable.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_platform_feature_flags_durable.py)

**接續步驟**

1. 按五個能力 owner 讀回正反例，旗標核對 configuration_version、tenant、雙管理員與 tier1_non_production。正式環境仍查 require_intake_flag_activation。
2. 依原 Tier 重驗窄版鍵盤、別名頁籤與切換對比。Tier 2 核對 7 路由 × 390／1024／1440 的同版收據。

**沿用五項既有能力**

- `ODP-CAP-USER-ROLE-UI-001` ／ UserRoleManagementController　既有users/roles/invite/status/audit API的部署版角色scope/停用驗收；不新增帳號CRUD
- `ODP-CAP-FEATURE-FLAG-UI-001` ／ FeatureFlagsAdminWorkspace/featureFlagsAdapter與後端FeatureFlag registry　管理已實作；驗UI/API/job對同一config版本停用一致，不新增UI私有規則
- `ODP-CAP-MODEL-RELEASE-UI-001` ／ ModelReleaseController/LearningHubService　用實際model/dataset/alias讀回驗release/monitor/rollback；與W20共用同一原owner
- `ODP-CAP-NOTIFICATION-DELIVERY-001` ／ ShellNotificationCenter/NotificationService　inbox/ack/preferences與實際delivery receipt分別驗收，失敗重試與收件scope明確
- `ODP-CAP-TASK-ATTACHMENTS-001` ／ SurveyEvidenceWork/FranchiseeActions與原attachment API　原始binary保存/下載/hash/權限讀回，既有功能不重新開發；大小限制與到期拒絕均有正反例

待產生的正式收據位置為 `docs/evidence/operator_console_r7_remote_visual_approval.json`。

**驗收範圍**　按原任務標明的 Tier 與環境取證。未標明仍依 Tier 2，正式發布及高風險操作沿原核准規則。

**可驗收的完成條件**

- 現有功能每項有真 API/持久化/audit 與失敗重試證據，不重建第二套管理台。
- 通知 inbox 成功和 Email/Webhook 等實際投遞各自有收據，未投遞不標已送達。
- Tier 2 正式視覺驗收適用。F11 21 個截圖位置和當版資料一致；工程測試不代替具名正式視覺結論。
- Tier 2 正式視覺驗收適用。7 routes×3 widths、VDC-001~005、同session與同部署SHA證據完整。
- 5類既有能力有完整實際操作、持久化與拒絕案例；原檔非只有名稱。
- Tier 2 正式視覺驗收適用。F11 七條路由分別在 390／1024／1440 viewport 操作並保存 21 張同版畫面；附件沿原 API 驗原始 binary、下載 hash、權限、大小限制及到期拒絕。
- Tier 2 正式視覺驗收適用。21/21張畫面與七條REQUIRED_VISUAL_ROUTES完整，Intake detail有可讀的同範圍實體。
- radar/listings路由、頁籤與內容有明確對照；同版release identity成功讀回，失敗紀錄不得刪除假裝未發生。
- 窄版鍵盤Tab/Shift+Tab能到達所有合法導覽，焦點完整可見且可命中；不因移動頁首焦點而改變整頁滾動位置。
- Tier 2 正式視覺驗收適用。原獨立reviewer給出正式視覺結論；本機合成測試或自述JSON不作正式核准。
- 任務Tier、允許的驗收證據種類與正式收據一致；18/21局部紀錄、本機回歸與新文件均不直接算Tier通過。
- 依 DurableFeatureFlagRegistry 驗非正式環境稽核與正式環境 require_intake_flag_activation，雙管理員、租戶及版本檢查均保留。

**依賴**　[W25](#w25)

**驗證入口**

- `npm run typecheck --workspace=@oday-plus/web`
- 依原 #1433 strict visual receipt checker 與實際 REQUIRED_VISUAL_ROUTES 執行；不得自造核准 JSON
- `uv run --frozen pytest -q tests/e2e/test_package10_product_grade_ci_gate.py tests/integration/test_platform_feature_flags_durable.py`

**入口與退役條件**　沿既有 #2037 與視覺 checker。只有符合非正式環境 Tier 0/1 規定的 Intake 詳情可註明理由列不適用。

**查核與歷史依據**　[operator-layout.css @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/src/app/operator/operator-layout.css) · [#2002](https://github.com/alfloop-dev/odayplus/pull/2002) · [#2008](https://github.com/alfloop-dev/odayplus/pull/2008) · [#2037](https://github.com/alfloop-dev/odayplus/pull/2037) · [#2175](https://github.com/alfloop-dev/odayplus/pull/2175) · [#2180](https://github.com/alfloop-dev/odayplus/pull/2180) · [議題 #1433](https://github.com/alfloop-dev/odayplus/issues/1433) · [#1953](https://github.com/alfloop-dev/odayplus/pull/1953) · [StoreOpsWorkflowDialogs.tsx @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/StoreOpsWorkflowDialogs.tsx) · [CanonicalEvidencePanel.tsx @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/governance/CanonicalEvidencePanel.tsx) · [#1997](https://github.com/alfloop-dev/odayplus/pull/1997) · [OperatorConsole.tsx @724b932](https://github.com/alfloop-dev/odayplus/blob/724b932684ab6ef6881b7c7af08cc2d31859377c/apps/web/features/operator/OperatorConsole.tsx) · [operator-layout.css @724b932](https://github.com/alfloop-dev/odayplus/blob/724b932684ab6ef6881b7c7af08cc2d31859377c/apps/web/src/app/operator/operator-layout.css) · [operator-shell-layout.spec.ts @724b932](https://github.com/alfloop-dev/odayplus/blob/724b932684ab6ef6881b7c7af08cc2d31859377c/tests/e2e/operator-shell-layout.spec.ts) · [tiered-acceptance-policy.md @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/docs/evidence/runtime/ODP-CORE-OPS-PROD-READINESS-PACK-001/tiered-acceptance-policy.md) · [feature_flags.py @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/shared/infrastructure/persistence/feature_flags.py#L173-L193)

<a id="w23"></a>

### W23｜Intake 遷移、切換與有條件退役

**遷移取證**　P1 ／ Intake / Listing / 身分與資料遷移 ／ 2026-12-27 ／ `ODP-INTAKE-MIGRATION-CUTOVER-RETIRE-261221`

**已核對**　#2072 至 #2184 已合併 13 個階段，包含 #2181 控制流程及 #2184 演練。#2002 的分級旗標已實作。

**待辦範圍**　未見足以退役現用 operator 寫入的同環境回填、核對、影子驗證、灰度、切換核准與回滾證據。

**已合併，保留回歸**　`W22-TIER1-INTAKE-FLAG` [#2002](https://github.com/alfloop-dev/odayplus/pull/2002)

**既有入口與保存責任**　依遷移 runbook 的現行責任表，沿 operator、canonical_intakes、assisted_intake、既有身分服務及 worker 核對。

**檔案範圍與相關測試**

- [docs/operations/ODAY_PLUS_ASSISTED_LISTING_INTAKE_MIGRATION_ROLLOUT_RUNBOOK.md](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/operations/ODAY_PLUS_ASSISTED_LISTING_INTAKE_MIGRATION_ROLLOUT_RUNBOOK.md)
- [modules/opsboard/application/network_listings.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/opsboard/application/network_listings.py)
- [modules/external_data/application/assisted_intake.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/external_data/application/assisted_intake.py)
- [apps/api/app/routes/canonical_intakes.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/api/app/routes/canonical_intakes.py)
- [shared/infrastructure/persistence/factory.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/shared/infrastructure/persistence/factory.py)
- [apps/worker/oday_worker/handlers.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/worker/oday_worker/handlers.py)
- [apps/web/features/operator/network/intake](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/network/intake)
- [tests/ops/test_assisted_listing_intake_migration.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/ops/test_assisted_listing_intake_migration.py)
- [shared/infrastructure/persistence/feature_flags.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/shared/infrastructure/persistence/feature_flags.py)

**接續步驟**

1. 按 tenant、來源與版本記錄 backfill 數量及摘要，核對 reconciliation 差異。驗 shadow 不產生第二筆寫入。
2. 小範圍 canary 與 rollback 演練後依原核准切換。確認舊 caller、排隊及執行中工作均已收尾才刪除。

**可驗收的完成條件**

- 每種 URL/人工/no-URL/source intake 都能回到同一案件與身份 owner，沒有同案兩個 writer。
- 舊寫入完全無現用 caller/待處理job，backfill與核對分母完整後才刪；回滾窗口需求明列。
- 新的 HTTP/UI/worker 流程皆讀回相同終態與audit，必要授權/來源/版本檢查未因去重被刪。
- 依 DurableFeatureFlagRegistry 驗非正式環境稽核與正式環境 require_intake_flag_activation，雙管理員、租戶及版本檢查均保留。

**依賴**　無整張前置卡，按上述條件核對。

**驗證入口**

- `uv run --frozen pytest -q tests/ops/test_assisted_listing_intake_migration.py tests/integration/test_platform_feature_flags_durable.py`
- 沿 runbook 對應既有 canonical intake / identity SQL / worker / UI suites 選受影響測試；交 migration count/hash、shadow 差異、canary及rollback收據

**入口與退役條件**　切換前保留現用 operator 路徑。禁止雙寫、靜默 fallback 及復原隔離 matcher。只接 W21 的 Intake 相關證據。

**查核與歷史依據**　[ODAY_PLUS_ASSISTED_LISTING_INTAKE_MIGRATION_ROLLOUT_RUNBOOK.md @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/operations/ODAY_PLUS_ASSISTED_LISTING_INTAKE_MIGRATION_ROLLOUT_RUNBOOK.md) · [#2002](https://github.com/alfloop-dev/odayplus/pull/2002) · [#2072](https://github.com/alfloop-dev/odayplus/pull/2072) · [#2181](https://github.com/alfloop-dev/odayplus/pull/2181) · [#2184](https://github.com/alfloop-dev/odayplus/pull/2184) · [ODAY_PLUS_ASSISTED_LISTING_INTAKE_MIGRATION_ROLLOUT_RUNBOOK.md](../../operations/ODAY_PLUS_ASSISTED_LISTING_INTAKE_MIGRATION_ROLLOUT_RUNBOOK.md) · [#1968](https://github.com/alfloop-dev/odayplus/pull/1968) · [tiered-acceptance-policy.md @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/docs/evidence/runtime/ODP-CORE-OPS-PROD-READINESS-PACK-001/tiered-acceptance-policy.md) · [feature_flags.py @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/shared/infrastructure/persistence/feature_flags.py#L173-L193)

<a id="w24"></a>

### W24｜已退役 external producer 的舊工作終態

**保留回歸**　P1 ／ 產品整合 / EMGI cutover ／ 2026-12-27 ／ `ODP-LEGACY-EXTERNAL-CUTOVER-RETIRE-261221`

**已核對**　#2065、#2077 已退役舊 producer。保留的 external-fetch 路徑在首次嘗試轉入 dead-letter。

**待辦範圍**　不再派發刪除 producer 的工作。環境仍須核對既有 queue 的剩餘數、終態與無新增派送。

**既有入口與保存責任**　LEGACY_EXTERNAL_DATA_DISPOSITION.yaml → 原 scheduler／provider 邊界與 worker handlers 的終態處置。

**檔案範圍與相關測試**

- [modules/external_data/application/market_data_facade.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/external_data/application/market_data_facade.py)
- [modules/external_data/providers](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/external_data/providers)
- [modules/external_data/connectors](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/external_data/connectors)
- [modules/external_data/workers](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/external_data/workers)
- [services/provider-gateway](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/services/provider-gateway)
- [apps/api/oday_api/main.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/api/oday_api/main.py)
- [apps/worker/oday_worker/handlers.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/worker/oday_worker/handlers.py)
- [docs/design/emgi/v0.4.1/LEGACY_EXTERNAL_DATA_DISPOSITION.yaml](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/design/emgi/v0.4.1/LEGACY_EXTERNAL_DATA_DISPOSITION.yaml)
- [tests/integration/test_external_data_cutover_prep.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_external_data_cutover_prep.py)
- [tests/architecture/test_external_data_boundary.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/architecture/test_external_data_boundary.py)

**接續步驟**

1. 核對 disposition 與註冊，確認沒有新增舊工作。取既有 job 的首次失敗與 dead-letter 讀回。
2. 待排隊工作清空且回滾窗口結束，由原負責人決定終態處理的保留期。

**可驗收的完成條件**

- 新的 source job 只在 DPF/Collector 執行，產品 API/worker/scheduler 不再具有第二套抓取。
- 舊 queue 仍有明確終態，沒有刪 handler 後形成重試風暴；rollback責任已完成或有明確保留期限。
- 文件列出實刪檔、刪前caller、替代入口、配置/註冊清理及回歸，不能只在 README 標 deprecated。

**依賴**　無整張前置卡，按上述條件核對。

**驗證入口**

- `python3 delivery_toolchain/governance/check_code_boundaries.py`
- `uv run --frozen pytest -q tests/integration/test_external_data_cutover_prep.py tests/architecture/test_external_data_boundary.py`

**入口與退役條件**　保留必要的來源驗證與 terminal handler。W32 是真實資料驗收，無需等待它再刪一次。

**查核與歷史依據**　[market_data_facade.py @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/external_data/application/market_data_facade.py) · [#2065](https://github.com/alfloop-dev/odayplus/pull/2065) · [#2077](https://github.com/alfloop-dev/odayplus/pull/2077) · [LEGACY_EXTERNAL_DATA_DISPOSITION.yaml](../../design/emgi/v0.4.1/LEGACY_EXTERNAL_DATA_DISPOSITION.yaml) · [main.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/api/oday_api/main.py) · [handlers.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/worker/oday_worker/handlers.py)

<a id="w25"></a>

### W25｜SSR 與 BFF 身分及租戶讀回

**環境驗收**　P0 ／ Web/BFF / API 平台 ／ 2026-12-29 UTC ／ `ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001`

**關聯任務**　`ODP-NETWORK-FIND-AREAS-GEOCODER-WIRING-261221`

**已核對**　#1998 修正加盟主頁的 SSR 服務身分。#2031 已在找點工作區掛載 NetworkMarketIntelligencePanel，透過 BFF 讀取市場情報。 #2266 已隨 Dev 1159b5cdd 部署，身分與版本核對仍須保留。

**待辦範圍**　仍缺同版 Dev 的兩份畫面與後端對照。加盟主頁要核對本人門市和外店拒絕，市場情報要核對涵蓋範圍、候選、比較版本和切租戶後的資料清除。

**既有入口與保存責任**　加盟主頁 → getServerApiClient → getShellFranchisee。找點頁 → NetworkMarketIntelligencePanel → bffClient → proxyApiRequest。兩條路徑沿用 cloudRunIdentity，原 API 核對使用者、租戶、動作及資料範圍。

**檔案範圍與相關測試**

- [apps/web/src/lib/api/client.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/src/lib/api/client.ts)
- [apps/web/src/lib/auth/proxy.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/src/lib/auth/proxy.ts)
- [apps/web/src/lib/auth/cloudRunIdentity.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/src/lib/auth/cloudRunIdentity.ts)
- [apps/web/src/lib/auth/__tests__/proxy.test.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/src/lib/auth/__tests__/proxy.test.ts)
- [apps/web/src/app/franchisee/page.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/src/app/franchisee/page.tsx)
- [apps/web/src/lib/api/__tests__/client.test.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/src/lib/api/__tests__/client.test.ts)
- [apps/web/features/operator/NetworkFindAreasWorkspace.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/NetworkFindAreasWorkspace.tsx)
- [apps/web/src/features/market-intelligence/NetworkMarketIntelligencePanel.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/src/features/market-intelligence/NetworkMarketIntelligencePanel.tsx)
- [apps/web/src/features/market-intelligence/bffClient.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/src/features/market-intelligence/bffClient.ts)
- [apps/web/src/app/api/v1/[...path]/route.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/src/app/api/v1/[...path]/route.ts)
- [apps/api/app/routes/operator_modules/shell.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/api/app/routes/operator_modules/shell.py)
- [apps/api/app/routes/market_intelligence.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/api/app/routes/market_intelligence.py)
- [apps/web/src/app/__tests__/productionRoutes.test.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/src/app/__tests__/productionRoutes.test.ts)
- [apps/web/features/operator/network/__tests__/NetworkFindAreasGeocoder.test.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/network/__tests__/NetworkFindAreasGeocoder.test.tsx)
- [tests/integration/test_operator_live_domain_modules.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_operator_live_domain_modules.py)
- [tests/contract/test_market_intelligence_api.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/contract/test_market_intelligence_api.py)

**接續步驟**

1. 固定部署版本。對每個畫面分別沿用該業務角色的同一授權範圍，核對畫面、請求識別碼、後端回應和稽核。
2. 在 /franchisee 對照 SSR 與 BFF 讀取同一 storeId 的結果，並驗未授權門市遭拒。
3. 從找點頁開啟市場情報，對照 coverage、evidence、compare 的篩選條件、候選與版本。切換租戶及帳號後確認前次結果與延遲回應均不會顯示。
4. 驗證缺服務身分、權限不足及登出時的拒絕行為，保留既有 session 檢查。

**可驗收的完成條件**

- 同一使用者SSR與BFF讀同範圍資料，原API仍執行user/tenant/action授權。
- 缺服務設定/身分拒絕在既有邊界可診斷，secret未流向前端。
- 加盟主 SSR 及找點頁的市場情報 BFF 各有現役入口回歸，既有 BFF session 行為保持。
- 加盟主以同一使用者及範圍經 SSR 和 BFF 查詢同一私有 API，結果一致。市場情報逐筆核對畫面、BFF 與私有 API 的版本和授權範圍。兩條路徑分別留證。
- 修正後指定部署的驗收收據與PR測試收據分別記載；後端權限、租戶驗證及feature flag不因修復而放寬。

**依賴**　無整張前置卡，按上述條件核對。

**驗證入口**

- `npm run typecheck --workspace=@oday-plus/web`
- `npm run test --workspace=@oday-plus/web -- src/lib/auth/__tests__/proxy.test.ts`
- `npm run test --workspace=@oday-plus/web -- src/lib/api/__tests__/client.test.ts`
- `npm run test --workspace=@oday-plus/web -- src/app/__tests__/productionRoutes.test.ts features/operator/network/__tests__/NetworkFindAreasGeocoder.test.tsx`
- `uv run --frozen pytest -q tests/integration/test_operator_live_domain_modules.py tests/contract/test_market_intelligence_api.py -k "live_franchisee or cross_tenant_access_denied_without_admin or candidate_compare_get_success or get_site_evidence_chain_success or get_coverage_surface_success"`

**入口與退役條件**　身分取得共用。後端仍逐次檢查使用者、租戶、動作及旗標。

**查核與歷史依據**　[#1891](https://github.com/alfloop-dev/odayplus/pull/1891) · [Dev 角色計數](https://github.com/alfloop-dev/odayplus/actions/runs/52043670671) · [client.ts @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/src/lib/api/client.ts) · [#1998](https://github.com/alfloop-dev/odayplus/pull/1998) · [#2031](https://github.com/alfloop-dev/odayplus/pull/2031) · [client.ts @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/src/lib/api/client.ts) · [proxy.ts @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/src/lib/auth/proxy.ts) · [client.ts @1e178ad](https://github.com/alfloop-dev/odayplus/blob/1e178ad8d36c83d65088a9a884a9b2ce0745f02a/apps/web/src/lib/api/client.ts) · [client.test.ts @1e178ad](https://github.com/alfloop-dev/odayplus/blob/1e178ad8d36c83d65088a9a884a9b2ce0745f02a/apps/web/src/lib/api/__tests__/client.test.ts) · [run 50642048048](https://github.com/alfloop-dev/odayplus/actions/runs/50642048048) · [作業 52531949718](https://github.com/alfloop-dev/odayplus/actions/runs/52531949718) · [#2266](https://github.com/alfloop-dev/odayplus/pull/2266)

<a id="w26"></a>

### W26｜後續真實營業資料校準與 full 驗收

**後續階段**　P2 ／ 產品 / ML / SRE / 業務驗收 ／ 2026-12-27 ／ 先核對現役任務與原負責人

**已核對**　目前工程採 SIMULATED 營業資料，外部觀測另按來源驗證。dev-admin 與 core-ops 收據各有範圍。

**待辦範圍**　尚未驗證商用準確率、真實營運收益與 full profile。此項不阻擋本階段模擬工程。

**既有入口與保存責任**　原 data platform、訓練與 LearningHub release → full release checklist 與業務 UAT。

**檔案範圍與相關測試**

- [product_ops/data_platform](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/product_ops/data_platform)
- [product_ops/modeling](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/product_ops/modeling)
- [modules/learninghub](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/learninghub)
- [delivery_toolchain/e2e](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/delivery_toolchain/e2e)
- [docs/release/RELEASE_GATE_CHECKLIST.md](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/release/RELEASE_GATE_CHECKLIST.md)
- [docs/design/ODP_CORE_OPS_RELEASE_PROFILE.md](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/design/ODP_CORE_OPS_RELEASE_PROFILE.md)

**接續步驟**

1. 取得有准入的真實營運、成本及租約資料後，依模型保存時間與地理留出集、誤差及分母。
2. 沿正式流程核對各業務角色、故障、回滾、還原、同版 GO 與觀察期。

**可驗收的完成條件**

- 真實資料回歸與品質結論有獨立時間切分/分母/證據；不把SIMULATED結果改標真實。
- full profile各gate有同版依據，來源、模型與業務role UAT均可追溯。
- 故障/回滾/還原在指定環境實作驗證，既有core-ops範圍清楚保留。

**依賴**　[W20](#w20)、[W21](#w21)、[W22](#w22)、[W29](#w29)、[W32](#w32)

**驗證入口**

- 依 docs/release/RELEASE_GATE_CHECKLIST.md 的當版profile執行，不重用另一SHA或profile的收據

**入口與退役條件**　沿現有模型與發布流程。保留真實外部來源與模擬營業資料各自的標示。

**查核與歷史依據**　[RELEASE_GATE_CHECKLIST.md @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/release/RELEASE_GATE_CHECKLIST.md) · [run 52030009768](https://github.com/alfloop-dev/odayplus/actions/runs/52030009768) · [ODP_CORE_OPS_RELEASE_PROFILE.md](../../design/ODP_CORE_OPS_RELEASE_PROFILE.md) · [#1930](https://github.com/alfloop-dev/odayplus/pull/1930) · [DPF #86](https://github.com/alfloop-dev/oday-data-platform/pull/86)

<a id="w27"></a>

### W27｜原清理已合併，保留查核紀錄

**已完成**　P0 ／ 本次交付：Web / 後端整合 ／ 2026-12-27 ／ `ODP-EXECUTION-BACKLOG-CLEANUP-261215`

**已核對**　#1963 於 12/17 合併。原 18 個程式與測試檔淨減 1,774 行，清單及測試見第 5 節。

**待辦範圍**　此批清理沒有剩餘開發。W23、W24 與 W34 分別按各卡的遷移或驗收狀態處理。

**既有入口與保存責任**　舊引用、刪除差異、回歸及獨立審閱以原 PR 和 verification/ 為準。

**檔案範圍與相關測試**

- `apps/web/features/operator/adapters.ts (刪除)`
- `apps/web/features/operator/state.ts (刪除)`
- `apps/web/features/operator/policy.ts (刪除)`
- [apps/web/features/operator/index.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/index.ts)
- `apps/web/src/components/ClientApprovalForm.tsx (刪除)`
- `apps/web/src/components/ClientCreateCaseButton.tsx (刪除)`
- `apps/web/src/components/ClientRetryButton.tsx (刪除)`
- `apps/web/src/components/OfflineIndicator.tsx (刪除)`
- [modules/heatzone/application/absorption_inputs.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/heatzone/application/absorption_inputs.py)
- [modules/opsboard/application/network_scoring.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/opsboard/application/network_scoring.py)
- [modules/site_economics/domain/format_conversion.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/site_economics/domain/format_conversion.py)
- [tests/domain/test_canonical_measurement_nullable.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/domain/test_canonical_measurement_nullable.py)
- `apps/web/src/lib/feature-flags/FeatureFlagGuard.tsx (刪除)`
- `apps/web/src/components/DataSourceBadge.tsx (刪除)`
- `apps/web/src/components/__tests__/DataSourceBadge.test.tsx (刪除)`
- `apps/web/features/operator/network/intake/intakeFreshness.ts (刪除)`
- [apps/web/features/operator/network/intake/index.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/network/intake/index.ts)
- [apps/web/features/operator/network/intake/__tests__/IntakeProcessingDetail.test.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/network/intake/__tests__/IntakeProcessingDetail.test.tsx)

**歷史交付**

1. 引用原合併及驗證紀錄，不重新派工或將歷史測試計入本輪。

**驗收範圍**　只保留 #1963 清理收據與適用範圍。

**可驗收的完成條件**

- 原 PR #1963 有實際刪碼差異，沒有新增替代框架或改動有效角色、租戶、來源驗證。
- 刪後不存在指向已刪程式的active import/註冊；舊證據文件可保留歷史引用。
- 相關測試與靜態審查結果、排除範圍明列於清理收據，不自稱全repo已無任何死碼。
- 正式 task-review-gate、必要 CI 與合併 SHA 可追溯；不以本次文件交叉複查代簽 canonical review。
- 無新 caller 被刪；原本必要的租戶、來源、服務身分與資料語意檢查保留。
- 清理合併SHA與原PR可追溯；歷史『尚未合併』只保留為當時快照。
- 有現用caller的入口依遷移/切換證據退役，不因清理已merged直接刪除。

**依賴**　無整張前置卡，按上述條件核對。

**原始驗證入口**

- `npm run typecheck --workspace=@oday-plus/web`
- `python3 delivery_toolchain/governance/check_code_boundaries.py`
- `git diff --check`

**入口與退役條件**　歷史刪除清單不授權刪除現用路徑。

**查核與歷史依據**　[#1963](https://github.com/alfloop-dev/odayplus/pull/1963) · [合併 @87d0872](https://github.com/alfloop-dev/odayplus/commit/87d08723c1e425d41695e71c08032598628f5185) · [run 49696297133](https://github.com/alfloop-dev/odayplus/actions/runs/49696297133) · [run 49696296872](https://github.com/alfloop-dev/odayplus/actions/runs/49696296872) · [run 49696296865](https://github.com/alfloop-dev/odayplus/actions/runs/49696296865)

<a id="w28"></a>

### W28｜營運四燈的獨立訊號與處置

**環境驗收**　P0 ／ ForecastOps / StoreOps / 前端 / 資料工程 ／ 2026-12-27 ／ `ODP-FOUR-OPS-DIMENSIONS-261221`

**已核對**　#2020 已接營收、費用單位量、客服主題及設備停機。_LIGHT_SOURCES 引用 Forecast 的 LIGHT_DIMENSION_SPECS。

**待辦範圍**　待同一批模擬事件觸發各維度，核對告警、畫面與處置後重算。

**既有入口與保存責任**　Forecast 維度定義 → store_ops_materializer → 原 issue 與 StoreOpsForecastSection。

**檔案範圍與相關測試**

- [modules/forecastops/domain/forecasting.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/forecastops/domain/forecasting.py)
- [modules/opsboard/application/store_ops_materializer.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/opsboard/application/store_ops_materializer.py)
- [modules/opsboard/application/store_ops_forecast.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/opsboard/application/store_ops_forecast.py)
- [apps/web/features/operator/DesignAlignedWorkspaces.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/DesignAlignedWorkspaces.tsx)
- [apps/web/features/operator/StoreOpsForecastSection.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/StoreOpsForecastSection.tsx)
- [modules/intervention/application/workflow.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/intervention/application/workflow.py)
- [tests/integration/test_store_ops_current_forecast.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_store_ops_current_forecast.py)

**接續步驟**

1. 核對資料庫版本及各維分母，逐一驗正常、異常、缺訊、零分母、遲到及恢復。
2. 從明細與告警追到處置，核對下一次 materialize 不會重開已關閉案件。

**可驗收的完成條件**

- 每維都有正常、異常、缺資料、分母零/缺訊、遲到與恢復的模擬案例，四維可獨立觸發且互不冒充。
- 事件→policy→燈號/issue→任務→回填可追溯；關閉issue不被下次materialize覆寫。
- 不等待真POS/客服資料即可做工程驗收；也不把seed裡CS Intent 91%文案當已訓練證據。
- 四維都有可查計算與原始事件；沒資料顯unknown不可顯綠。
- 畫面、明細、告警與匯出共用同一定義，單一處置owner。

**依賴**　[W01](#w01)

**驗證入口**

- `uv run --frozen pytest -q tests/integration/test_store_ops_current_forecast.py tests/integration/test_forecastops_alerts.py`
- `npm run test --workspace=@oday-plus/web -- features/operator/__tests__/StoreOpsForecastSection.test.tsx`

**入口與退役條件**　沿同一維度定義。W15 根因與 W30 處置引用原始事件 ID。

**查核與歷史依據**　[forecasting.py @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/forecastops/domain/forecasting.py) · [#2020](https://github.com/alfloop-dev/odayplus/pull/2020) · [store_ops_materializer.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/opsboard/application/store_ops_materializer.py#L56-L67) · [forecasting.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/forecastops/domain/forecasting.py#L140-L168) · [StoreOpsForecastSection.tsx @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/StoreOpsForecastSection.tsx)

<a id="w29"></a>

### W29｜預測、選址、估值報告及附件讀回

**環境驗收**　P1 ／ 產品報告 / AVM / 治理匯出 / Web ／ 2026-12-27 ／ `ODP-DELIVERABLE-REPORTS-AVM-ATTACHMENTS-261221`

**已核對**　#1999 已回到 canonical 匯出，#2063 補預測與 AVM 報告及附件內容檢查。

**待辦範圍**　待逐格式、逐產品對帳同版 UI、下載內容、稽核與附件授權。未支援項須明列。

**既有入口與保存責任**　CanonicalEvidencePanel → 原 SiteScore evidence export。render_forecast_report、render_avm_report 與 VerifiedAVMAttachmentContent 各沿原服務。

**檔案範圍與相關測試**

- [apps/web/features/operator/StoreOpsForecastSection.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/StoreOpsForecastSection.tsx)
- [apps/web/features/operator/governance/CanonicalEvidencePanel.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/governance/CanonicalEvidencePanel.tsx)
- [apps/web/features/operator/avm/AVMDealRoomWorkspace.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/avm/AVMDealRoomWorkspace.tsx)
- [apps/web/features/operator/avm/avmDealRoomClient.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/avm/avmDealRoomClient.ts)
- [modules/avm](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/avm)
- [modules/opsboard/application/governance.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/opsboard/application/governance.py)
- [apps/api/oday_api/main.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/api/oday_api/main.py)
- [apps/api/app/routes/operator.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/api/app/routes/operator.py)
- [apps/api/app/routes/operator_modules/governance.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/api/app/routes/operator_modules/governance.py)
- [tests/integration/test_operator_live_domain_modules.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_operator_live_domain_modules.py)
- [modules/opsboard/application/store_ops_forecast.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/opsboard/application/store_ops_forecast.py)
- [modules/avm/application/report_export.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/avm/application/report_export.py)
- [modules/avm/application/attachments.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/avm/application/attachments.py)
- [modules/avm/tests/test_report_export.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/avm/tests/test_report_export.py)

**接續步驟**

1. 同一 decision、forecast 與 AVM 版本各自核對可支援格式，對照保存內容、下載摘要、history 與 audit。
2. 驗缺 provider、無權、到期及跨租戶拒絕，含重啟後原始 binary。W21 治理只取相應 canonical export。

**可驗收的完成條件**

- 同版UI/API/PDF/CSV/JSON對應數字一致，報告能辨SIMULATED與external observed資料。
- 原始附件能下載並核對hash；缺provider時維持unavailable而非空檔。
- 不另建第二個export queue、audit registry或PDF計算器；只擴原支援格式與內容。
- 下載的報告與畫面同版；缺資料標明，不產生假完整包。
- 原始附件實際可下載並核對hash；跨租戶、撤銷/過期依原policy拒絕。
- SiteScore JSON匯出可定位同一decision/version與本次export，重啟後history/snapshot/audit一致；不是只有metadata。
- 治理介面與canonical audit入口共用同一保存流程，不重複寫operator_domain_state的evidencePackages。
- 缺支援的格式/模組/來源維持unavailable，待支援內容逐一列入原W29；完整報告及原始附件仍需各自驗收。
- 必要CI、指定reviewer與同版遠端讀回完成後才認列該切片；不直接將W29整卡結案。

**依賴**　[W13](#w13)、[W17](#w17)、[W28](#w28)

**驗證入口**

- `npm run typecheck --workspace=@oday-plus/web`
- `uv run --frozen pytest -q modules/avm/tests/test_report_export.py tests/integration/test_operator_live_domain_modules.py tests/integration/test_store_ops_current_forecast.py`

**入口與退役條件**　沿原匯出入口與內容 owner。禁止新增第二個 queue、重算數字或重複寫入 evidencePackages。

**查核與歷史依據**　[StoreOpsForecastSection.tsx @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/StoreOpsForecastSection.tsx) · [#1999](https://github.com/alfloop-dev/odayplus/pull/1999) · [#2063](https://github.com/alfloop-dev/odayplus/pull/2063) · [CanonicalEvidencePanel.tsx @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/governance/CanonicalEvidencePanel.tsx#L251) · [AVMDealRoomWorkspace.tsx @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/avm/AVMDealRoomWorkspace.tsx#L139) · [StoreOpsForecastSection.tsx @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/StoreOpsForecastSection.tsx) · [#1996](https://github.com/alfloop-dev/odayplus/pull/1996) · [governance.py @3e5aade](https://github.com/alfloop-dev/odayplus/blob/3e5aade9fe5c0f09a6003a0abc109113f4cf7d55/modules/opsboard/application/governance.py) · [test_operator_live_domain_modules.py @3e5aade](https://github.com/alfloop-dev/odayplus/blob/3e5aade9fe5c0f09a6003a0abc109113f4cf7d55/tests/integration/test_operator_live_domain_modules.py) · [run 50634331022](https://github.com/alfloop-dev/odayplus/actions/runs/50634331022)

<a id="w30"></a>

### W30｜ServiceOps 事件、處置與結果回填

**環境驗收**　P1 ／ 營運產品 / Integration / 上游客服與IoT服務 ／ 2026-12-27 ／ `ODP-SERVICEOPS-EVENT-OUTCOME-BACKFILL-261221`

**已核對**　#2040 已接事件、命令及回填。upstreamConnection 仍為 not_verified。

**待辦範圍**　待模擬事件逐筆核對回覆與失敗分支。上游客服與設備通路仍無實際連線證據。

**既有入口與保存責任**　既有事件入口 → StoreOps issue / triage → store_ops_reviews 命令與結果 → UI 及 audit。

**檔案範圍與相關測試**

- [modules/integration](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/integration)
- [modules/opsboard/application/store_ops.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/opsboard/application/store_ops.py)
- [modules/opsboard/application/store_ops_materializer.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/opsboard/application/store_ops_materializer.py)
- [apps/web/features/operator/StoreOpsWorkflowDialogs.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/StoreOpsWorkflowDialogs.tsx)
- [apps/web/features/operator/DesignAlignedWorkspaces.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/DesignAlignedWorkspaces.tsx)
- [modules/intervention](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/intervention)
- [modules/opsboard/domain/store_ops_reviews.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/opsboard/domain/store_ops_reviews.py)
- [tests/integration/test_operator_live_domain_modules.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_operator_live_domain_modules.py)

**接續步驟**

1. 以同一事件重送並核對範圍、原附件與處置紀錄。
2. 分別讀回成功、拒絕、timeout、unknown，核對 UI 與稽核相符。實際通路收據分開保存。

**可驗收的完成條件**

- 模擬事件建立對應營運案件、處置後結果可回填；重送不重複執行，跨店scope正確。
- 已發命令、已執行成功與結果未知在UI與audit可區分；不以fixture accuracy宣稱已訓練。
- 外部客服/IoT實際串接是否完成有獨立證據，沒有混進本輪模擬工程完成度。
- 模擬事件→既有issue→命令→回覆→audit完整可重放。
- timeout/unknown/reject不誤報成功；附件hash與內容可讀回。

**依賴**　[W01](#w01)、[W28](#w28)

**驗證入口**

- `uv run --frozen pytest -q tests/integration/test_operator_live_domain_modules.py tests/unit/test_store_ops_review_persistence.py`

**入口與退役條件**　命令送出、執行結果與上游連線分列，不用推估準確率替代真實回覆。

**查核與歷史依據**　[store_ops.py @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/opsboard/application/store_ops.py) · [#2040](https://github.com/alfloop-dev/odayplus/pull/2040) · [DesignAlignedWorkspaces.tsx @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/DesignAlignedWorkspaces.tsx#L1524-L1533) · [governance.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/opsboard/application/governance.py#L1248) · [StoreOpsWorkflowDialogs.tsx @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/StoreOpsWorkflowDialogs.tsx) · [store_ops_materializer.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/opsboard/application/store_ops_materializer.py)

<a id="w31"></a>

### W31｜轉折指數與校準機率讀回

**模型驗證**　P1 ／ ForecastOps ML / 產品 ／ 2026-12-27 ／ `ODP-FORECAST-TURNING-POINT-SEMANTICS-261221`

**已核對**　#2041 已區分啟發式 turning_point_index 與有校準依據的機率輸出。

**待辦範圍**　待同一模型驗事件定義、留出分母、校準區間及畫面。未量測時只可報指數或缺件。

**既有入口與保存責任**　Forecast engine → production_model / forecasting → storeOpsForecastClient → 營運畫面。

**檔案範圍與相關測試**

- [modules/forecastops/domain/forecasting.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/forecastops/domain/forecasting.py)
- [apps/web/features/operator/storeOpsForecastClient.ts](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/storeOpsForecastClient.ts)
- [tests/integration/test_forecastops_feedback.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_forecastops_feedback.py)
- [tests/integration/test_forecastops_alert_precision.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/integration/test_forecastops_alert_precision.py)
- [modules/forecastops/application/production_model.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/forecastops/application/production_model.py)
- [modules/forecastops/infrastructure/forecast_engines.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/forecastops/infrastructure/forecast_engines.py)
- [product_ops/modeling/forecast_training.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/product_ops/modeling/forecast_training.py)

**接續步驟**

1. 以 W02 可用期間驗指數、缺值、合法零值與未校準時的顯示。
2. 以 W20 的相符版本核對模型、資料、區間、分母及時間，只有足夠證據才顯示校準機率。

**可驗收的完成條件**

- 消費端知道輸出是啟發式index還是經校準概率，不再不加區分地用同一名稱。
- 同版模型輸出有事件定義、資料分母、校準限制與時間來源；零值/未觀測不混淆。
- 輸出與UI明示已校準或未校準；不能只用名稱當機率證據。
- 機率/區間/engine/model/dataset來源綁同一輸出版本。

**依賴**　[W02](#w02)、[W20](#w20)

**驗證入口**

- `uv run --frozen pytest -q tests/integration/test_forecastops_feedback.py tests/integration/test_forecastops_alert_precision.py`

**入口與退役條件**　同一輸出版本保留來源及語意，畫面不自行把指數換算機率。

**查核與歷史依據**　[forecasting.py @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/forecastops/domain/forecasting.py) · [#2041](https://github.com/alfloop-dev/odayplus/pull/2041) · [forecasting.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/forecastops/domain/forecasting.py#L972-L1009) · [production_model.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/forecastops/application/production_model.py)

<a id="w32"></a>

### W32｜三類真實來源的跨主機發布與撤回

**主機准入**　P0 ／ Data Platform / Collector publication 整合 ／ 2026-12-30 UTC ／ `DPF-COLLECTOR-PUBLISH-001`

**關聯任務**　`DPF-EMGI-CROSS-HOST-READINESS-261227`、`ODP-EMGI-PROVIDER-ACCEPTANCE-261227`

**已核對**　DPF #93 已有 CollectorPublication，#95 的 7 項實機條件均未通過，#97 僅修離線 fixture。ODay #2193 是消費端候選。 以合成停車資料驗證 32 組同機跨程序讀回，停用來源後已發布版本仍可讀，撤回後才停止提供。 以資料平台 44da8c6d 與 ODay 1159b5cdd 再驗，16 個來源關閉，16 份核准收據均空。

**待辦範圍**　缺獨立主機與真實來源准入、三類端到端證據、停止及撤回讀回。相同範圍與期間的多來源組合仍受 would_drop_sources 限制。

**既有入口與保存責任**　CollectorPublication.publish / read / trace / withdraw → DurableProductPublisher → W09 MarketDataFacade → ODay 畫面。

**檔案範圍與相關測試**

- [oday-data-platform:src/oday_data_platform/external/collector/publication/](https://github.com/alfloop-dev/oday-data-platform/tree/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/external/collector/publication/)
- [oday-data-platform:contracts/emgi/collector-publication-readback.schema.json](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/contracts/emgi/collector-publication-readback.schema.json)
- [oday-data-platform:tests/collector/test_publication.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/collector/test_publication.py)
- [oday-data-platform:docs/runbooks/emgi-collector-handoff.md](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/docs/runbooks/emgi-collector-handoff.md)

**唯讀重用，不列入本卡改動**

- [src/oday_data_platform/external/policy/publication.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/external/policy/publication.py)　`PublicationPolicy.assert_publishable / PublicationPolicy.assert_accessible`
- [src/oday_data_platform/defs/products/site_context.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/defs/products/site_context.py)　`ODAY_SITE_CONTEXT_RETAINED_IMPORT_BUNDLE / published_site_market_contexts`
- [src/oday_data_platform/products/site_context/builder.py](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/products/site_context/builder.py)　`verify_component_manifest_lineage`
- [modules/external_data/application/market_data_facade.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/external_data/application/market_data_facade.py)　`consumer_handoff_read_only` ／ `ODP-LEGACY-FACADE-001`

**接續步驟**

1. 按政府 API、開放資料、核准 HTTP／瀏覽器分開核對工作、來源、時間、內容摘要、留存、發布、跨主機 API 與畫面。
2. 同一範圍需要合併時沿原 import manifest 保留每一來源與觀測時點，驗不得覆蓋其他來源。
3. 分別驗停用後不再抓取、撤銷授權後不再發布、既有 ledger 版本撤回後 ODay 不再展示。

**可驗收的完成條件**

- 各選一個已准入且允許留存的政府 API、開放資料集及核准 HTTP／瀏覽器來源，從產品讀回追到 source、job、獲准留存的 bytes、retention 與 publication。Google Places 的通用發布驗拒收與無原文落地，單筆驗證依 W08 只核對 place ID 與結論。
- 未達前置的來源逐項列缺件；本機fixture、歷史probe或GKEdaemon不能替代獨立主機驗收。
- 沒有第二個publisher、registry或Collector回寫產品DB；必要跨repocompatibility檢查通過。
- 三類各附一條獨立主機真實軌跡，逐一驗拒絕與撤回。同期間多來源須保留各來源時間與 lineage。

**依賴**　[W06](#w06)、[W07](#w07)、[W08](#w08)、[W09](#w09)

**Data Platform 驗證入口**

- `uv run pytest -q tests/collector/test_publication.py`
- ODay Plus 沿 W09 的 contract 與 integration 套件核對讀取及撤回。

**入口與退役條件**　共用既有 publisher。收回授權不等同既有版本已撤回，逐項保留前後讀回。其他產品沿原 set_publication_status。

**查核與歷史依據**　[DPF service.py @52c5378](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/src/oday_data_platform/external/collector/publication/service.py) · [DPF collector-publication-readback.schema.json @52c5378](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/contracts/emgi/collector-publication-readback.schema.json) · [#2185](https://github.com/alfloop-dev/odayplus/pull/2185) · [#2193](https://github.com/alfloop-dev/odayplus/pull/2193) · [DPF #93](https://github.com/alfloop-dev/oday-data-platform/pull/93) · [DPF #95](https://github.com/alfloop-dev/oday-data-platform/pull/95) · [DPF #97](https://github.com/alfloop-dev/oday-data-platform/pull/97) · [DPF cross-host-readiness-audit.json @52c5378](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/docs/evidence/runtime/DPF-EMGI-CROSS-HOST-READINESS-261227/cross-host-readiness-audit.json) · [DPF #86](https://github.com/alfloop-dev/oday-data-platform/pull/86) · [DPF #63](https://github.com/alfloop-dev/oday-data-platform/pull/63) · [e6a4c59ec83d6bf840a4021768b8d27d29ae814d?recursive=1](https://api.github.com/repos/alfloop-dev/oday-data-platform/git/trees/e6a4c59ec83d6bf840a4021768b8d27d29ae814d?recursive=1) · [DPF platform-integration.json @e6a4c59](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/docs/design/emgi/v0.4.1/tasks/definitions/platform-integration.json) · [平台准入清單 44da8c6d](https://github.com/alfloop-dev/oday-data-platform/blob/44da8c6d2b4aa77c1e2401b273219829afded74e/docs/evidence/runtime/DPF-EMGI-CROSS-HOST-READINESS-261227/cross-host-readiness-audit.json) · [Places 發布拒收驗證](https://github.com/alfloop-dev/oday-data-platform/blob/44da8c6d2b4aa77c1e2401b273219829afded74e/tests/collector/test_publication.py#L520-L542)

<a id="w33"></a>

### W33｜同一展店工作區的市場與候選上下文

**環境驗收**　P1 ／ Network 前端 / Market Intelligence ／ 2026-12-27 ／ `ODP-NETWORK-FIND-AREAS-GEOCODER-WIRING-261221`

**已核對**　#2031 已把市場情報經 marketIntelligenceSlot 放入找點工作區，與 W11 同一交付。

**待辦範圍**　待核對舊網址、重新載入、候選切換與帳戶/租戶切換時的真實資料及身分範圍。

**既有入口與保存責任**　operator 既有導航 → NetworkFindAreasWorkspace.marketIntelligenceSlot → MarketIntelligencePanel / MarketExplorer。

**檔案範圍與相關測試**

- [apps/web/src/app/operator/page.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/src/app/operator/page.tsx)
- [apps/web/src/features/market-intelligence/MarketIntelligencePanel.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/src/features/market-intelligence/MarketIntelligencePanel.tsx)
- [apps/web/src/features/market-intelligence/MarketExplorer.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/src/features/market-intelligence/MarketExplorer.tsx)
- [apps/web/features/operator/NetworkFindAreasWorkspace.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/NetworkFindAreasWorkspace.tsx)
- [apps/web/features/operator/OperatorConsole.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/OperatorConsole.tsx)

**接續步驟**

1. 以原網址及 deep link 進入，核對熱區、候選、比較與資料版本，確定只掛載一次。
2. 沿 W25 核對 SSR、BFF 與切租戶。採用座標後由 W11 核對保存結果。

**可驗收的完成條件**

- 從同一Network導航可完成市場資料→熱區→候選/比較，刷新與deep link保留同一上下文。
- 頁面不重複掛載第二份同責任panel，不造成兩套寫入/獨立session資料。
- 實際SSR與BFF身分一致、切租戶/帳號無舊資料殘留。

**依賴**　[W09](#w09)、[W11](#w11)、[W25](#w25)

**驗證入口**

- `npm run typecheck --workspace=@oday-plus/web`
- `npm run test --workspace=@oday-plus/web -- features/operator/network/__tests__/NetworkFindAreasGeocoder.test.tsx features/operator/network/__tests__/NetworkFindAreasPackage10.test.tsx features/operator/network/geocoder/__tests__/geocoderClient.test.ts`

**入口與退役條件**　與 W11 共用原任務，這一項只驗導航與上下文，無須另開工作區。

**查核與歷史依據**　[page.tsx @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/src/app/operator/page.tsx) · [#2031](https://github.com/alfloop-dev/odayplus/pull/2031) · [page.tsx @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/src/app/operator/page.tsx) · [MarketIntelligencePanel.tsx @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/src/features/market-intelligence/MarketIntelligencePanel.tsx)

<a id="w34"></a>

### W34｜Intake 新鮮度的同版顯示與來源政策

**環境驗收**　P1 ／ Intake / 資料品質 / Web ／ 2026-12-27 ／ `ODP-INTAKE-CANONICAL-FRESHNESS-261221`

**關聯任務**　`ODP-INTAKE-SOURCE-FRESHNESS-POLICY-261224`

**已核對**　#2052、#2088 已由 evaluate_snapshot_freshness 依 observed_at 判定。591、RAKUYA、HOUSEFUN 為 7 天，broker 為 14 天。

**待辦範圍**　待核對目標環境 000041、000042 與實際來源登記值。政策表列來源與當前存在的來源須分開稽核。

**既有入口與保存責任**　canonical_intakes → modules/listing/application/native_intake_source_freshness.py → IntakeProcessingDetail。

**檔案範圍與相關測試**

- [apps/web/features/operator/network/intake](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/network/intake)
- [apps/api/app/routes/canonical_intakes.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/api/app/routes/canonical_intakes.py)
- [modules/listing](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/listing)
- [tests/contract](https://github.com/alfloop-dev/odayplus/tree/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/contract)
- [apps/web/features/operator/network/intake/__tests__/IntakeProcessingDetail.test.tsx](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/web/features/operator/network/intake/__tests__/IntakeProcessingDetail.test.tsx)
- [modules/listing/application/native_intake_source_freshness.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/modules/listing/application/native_intake_source_freshness.py)
- [tests/contract/test_native_intake_source_freshness.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/contract/test_native_intake_source_freshness.py)

**接續步驟**

1. 按來源讀回觀測時間、政策版本、門檻與理由。驗剛好達門檻為過期，缺來源政策或時間異常維持 unknown。
2. 核對 API、UI、重載及切帳號顯示一致。結果只供顯示，不據此啟動抓取。

**可驗收的完成條件**

- 不同更新週期來源、剛更新/過期/未知/錯時間在API和UI一致。
- 重載、切帳號、舊snapshot版本不繼續顯示上一筆判定；不恢復第二個固定24h helper。
- 正式判定與舊 helper 退役分開驗收，未知來源不套預設天數，顯示狀態不改動准入。

**依賴**　無整張前置卡，按上述條件核對。

**驗證入口**

- `npm run typecheck --workspace=@oday-plus/web`
- `npm run test --workspace=@oday-plus/web -- features/operator/network/intake/__tests__/IntakeProcessingDetail.test.tsx`
- `uv run --frozen pytest -q tests/contract/test_native_intake_source_freshness.py`

**入口與退役條件**　沿 canonical owner 顯示同一判定，保留 W27 移除舊 24 小時 helper 的結果。

**查核與歷史依據**　[canonical_intakes.py @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/apps/api/app/routes/canonical_intakes.py) · [#2052](https://github.com/alfloop-dev/odayplus/pull/2052) · [#2088](https://github.com/alfloop-dev/odayplus/pull/2088) · [intake @72da41a](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/intake) · [canonical_intakes.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/api/app/routes/canonical_intakes.py) · [intakeFreshness.ts @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/intake/intakeFreshness.ts) · [#1963](https://github.com/alfloop-dev/odayplus/pull/1963)

<a id="w35"></a>

### W35｜core-ops 候選的 staging 與正式發布證據

**發布條件**　P1 ／ Release、Platform/Ops、各閘門 owner ／ 2026-12-27 ／ `ODP-STAGING-ADMISSION-P10-20261226`

**已核對**　#2180 記錄候選 6141dc09a9b7 的 staging build 51999207429。gate-0 通過、gate-2 有條件通過，gate-1、3、4、5、6 仍 blocked。

**待辦範圍**　未取得此候選的 staging 實際 web/API 版本、新鮮度與血緣補證、production GO 或 WATCH_PASSED。

**既有入口與保存責任**　原 build 及 manifest → release gate registry → check_candidate_ancestry → staging lifecycle → blue/green、watch。

**檔案範圍與相關測試**

- [.github/workflows/deploy-dev.yml](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/.github/workflows/deploy-dev.yml)
- [docs/evidence/gates/RELEASE_GATE_REGISTRY.json](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/evidence/gates/RELEASE_GATE_REGISTRY.json)
- [docs/evidence/gates/RELEASE_MANIFEST.json](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/evidence/gates/RELEASE_MANIFEST.json)
- [product_ops/deployment/staging_lifecycle.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/product_ops/deployment/staging_lifecycle.py)
- [product_ops/deployment/bluegreen_release.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/product_ops/deployment/bluegreen_release.py)
- [delivery_toolchain/release/check_runtime_admission.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/delivery_toolchain/release/check_runtime_admission.py)
- [shared/observability/watch_window.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/shared/observability/watch_window.py)
- [docs/release/RELEASE_GATE_CHECKLIST.md](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/release/RELEASE_GATE_CHECKLIST.md)
- [tests/ops/test_ephemeral_staging_lifecycle.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/ops/test_ephemeral_staging_lifecycle.py)
- [tests/ops/test_bluegreen_release.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/ops/test_bluegreen_release.py)
- [delivery_toolchain/e2e/check_release_gate_registry.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/delivery_toolchain/e2e/check_release_gate_registry.py)

**接續步驟**

1. 依原卡核對候選 C、證據版 E、准入收據與實際 digest。若非證據變更介入，重核候選與核准。
2. 補齊 staging 各 gate、測得的 web/API SHA、資料與回復收據。正式切換依原授權，沿同版 production GO 及 WATCH_PASSED 結案。

**驗收範圍**　按原任務標明的 Tier 與環境取證。未標明仍依 Tier 2，正式發布及高風險操作沿原核准規則。

**可驗收的完成條件**

- 同一 SHA／manifest digest 貫穿 build、staging、production 與各閘門收據。
- production 讀回版本、資料庫目標、觀察期與 rollback 目標均有收據。
- 觀察期以 WATCH_PASSED 收據為準；workflow 的「Verify production watch」在延後處理時也顯示 success（run 47809053296 即是），不能當作通過。
- core-ops 如實標示模型未就緒，不宣稱 full 產品驗收。
- 同一候選 SHA/digest 貫穿 build、staging、production、各閘門與 runtime readback。
- 具體 migration rollback/restore 證據；production predecessor 對上最新實際版本。
- WATCH_PASSED 真實收據，不以 workflow step success 取代（延後 watch 的步驟也可能 success）。
- core-ops/dev-admin/full 與 SIMULATED/LIVE 資料維度分別記錄；不宣稱未驗的模型或業務旅程。
- E 讀到本次有效核准，C→E ancestry 與允許 evidence 路徑檢查通過；dev 非 evidence 前進時舊核准不能沿用。
- Tier1技術驗收收據有完整SHA/角色/資料/持久讀回與適用視覺證據，不要求多個Human/Ops逐項簽章。
- Tier2Production維持完整GO/NO-GO、原高風險/憑證邊界與WATCH_PASSED；新候選不能挪用舊收據。
- 候選C與artifact/digest一致；E上批准可讀，C→E僅允許evidence差異。

**依賴**　無整張前置卡，按上述條件核對。

**驗證入口**

- `make release-gate-registry`
- `uv run --frozen pytest -q tests/ops/test_ephemeral_staging_lifecycle.py tests/ops/test_bluegreen_release.py`
- 實際 workflow/artifact/runtime readback

**入口與退役條件**　dev-admin、core-ops、full 分開。建置、部署、驗收與觀察各保留實際收據。

**查核與歷史依據**　[deploy-dev.yml @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/.github/workflows/deploy-dev.yml) · [#2180](https://github.com/alfloop-dev/odayplus/pull/2180) · [README.md @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/evidence/runtime/ODP-STAGING-ADMISSION-P10-20261226/README.md) · [run 51999207429](https://github.com/alfloop-dev/odayplus/actions/runs/51999207429) · [run 49467054557](https://github.com/alfloop-dev/odayplus/actions/runs/49467054557) · [run 49470683296](https://github.com/alfloop-dev/odayplus/actions/runs/49470683296) · [run 47775487887](https://github.com/alfloop-dev/odayplus/actions/runs/47775487887) · [run 47809053296](https://github.com/alfloop-dev/odayplus/actions/runs/47809053296) · [run 48015386038](https://github.com/alfloop-dev/odayplus/actions/runs/48015386038) · [run 49782232252](https://github.com/alfloop-dev/odayplus/actions/runs/49782232252) · [run 49784285503](https://github.com/alfloop-dev/odayplus/actions/runs/49784285503) · [run 49784285503](https://github.com/alfloop-dev/odayplus/actions/runs/49784285503/job/153387839395) · [RELEASE_GATE_REGISTRY.json @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/docs/evidence/gates/RELEASE_GATE_REGISTRY.json) · [README.md @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/docs/evidence/runtime/ODP-PRODUCTION-CLOSEOUT-23959BADB-1783/README.md) · [0033_store_opening_authority_lineage.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/infra/db/migrations/versions/0033_store_opening_authority_lineage.py) · [deploy-dev.yml @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/.github/workflows/deploy-dev.yml#L975-L988) · [deploy-dev.yml @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/.github/workflows/deploy-dev.yml#L1107-L1137) · [tiered-acceptance-policy.md @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/docs/evidence/runtime/ODP-CORE-OPS-PROD-READINESS-PACK-001/tiered-acceptance-policy.md) · [run 50642004213](https://github.com/alfloop-dev/odayplus/actions/runs/50642004213) · [run 50632601016](https://github.com/alfloop-dev/odayplus/actions/runs/50632601016) · [run 50637131272](https://github.com/alfloop-dev/odayplus/actions/runs/50637131272) · [run 50642603815](https://github.com/alfloop-dev/odayplus/actions/runs/50642603815) · [RELEASE_GATE_REGISTRY.json @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/docs/evidence/gates/RELEASE_GATE_REGISTRY.json)

<a id="w36"></a>

### W36｜main 與正式上線版本的對齊規則

**發布條件**　P2 ／ Release ／ 2026-12-27 ／ 先核對現役任務與原負責人

**已核對**　預設分支 main@574dde52b569 的 promote-dev-to-main.yml 仍監聽 dev 的 CI workflow_run。

**待辦範圍**　待原發布負責人確認正式 closeout 的實際觸發、首次對齊與祖先版本回滾政策。沒有新候選上線或 main 對齊證據。

**既有入口與保存責任**　預設分支的 promote-dev-to-main.yml → 既有 production closeout、GO、WATCH_PASSED 與版本檢查。

**檔案範圍與相關測試**

- [.github/workflows/promote-dev-to-main.yml](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/.github/workflows/promote-dev-to-main.yml)
- [delivery_toolchain/e2e/check_product_release_gate.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/delivery_toolchain/e2e/check_product_release_gate.py)
- [delivery_toolchain/e2e/check_release_gate_registry.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/delivery_toolchain/e2e/check_release_gate_registry.py)
- [tests/e2e/test_release_gate_registry.py](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/tests/e2e/test_release_gate_registry.py)

**接續步驟**

1. 沿現有 promotion 流程驗 dev 前進、staging GO、失敗或延後 watch、錯 SHA 均不升版。
2. 核對 W35 實際 production closeout 與載入的 workflow 版本。只允許核准的 fast-forward，祖先回滾政策未定時停止自動對齊。

**驗收範圍**　按原任務標明的 Tier 與環境取證。未標明仍依 Tier 2，正式發布及高風險操作沿原核准規則。

**可驗收的完成條件**

- main SHA 等於 production SHA 且對回 production GO/WATCH_PASSED。
- dev 前進不觸發 promotion。
- staging GO、watch 未通過/延後、SHA 不符均 fail closed。
- promotion fast-forward only；rollback 政策可測。
- main SHA 對上 production closeout SHA，並有該版本 production GO/WATCH_PASSED 收據。
- dev 前進不觸發正式版 promotion；staging GO/延後或失敗watch/SHA不符全部拒絕。
- fast-forward only，首次對齊與 rollback 行為遵守授權及保護規則。
- 失敗原因可讀且不把舊 receipt 或 registry 的 staging GO當作新 production驗收。
- 祖先 rollback 的原 owner 政策及回歸有明確記錄；未定案時自動 promotion fail closed，runtime／branch 差異與 rollback 收據可讀，禁止 force push。
- 實際 run 載入的預設分支 workflow SHA 對上核准版本；dev 準備或首次舊版對齊本身不算新自動邏輯已啟用。
- 正常向前對齊的main與production closeout同版且有Production GO/WATCH_PASSED；dev前進不自行推main。
- 祖先rollback政策及測試明列，未定案前自動promotion拒絕。
- Tier1收據與Tier2Production授權維持分離；既有失敗原因可讀而不透過跳過檢查修成success。

**依賴**　[W35](#w35)

**驗證入口**

- `uv run --frozen pytest -q tests/e2e/test_release_gate_registry.py`
- `make product-release-gate EXPECTED_SHA=<production SHA>`
- production closeout/promotion workflow readback；首次 fast-forward 僅負責人同意後

**入口與退役條件**　保留原保護與審批流程，不強推分支或另開發布機制。

**查核與歷史依據**　[promote-dev-to-main.yml @bf68365](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/.github/workflows/promote-dev-to-main.yml) · [promote-dev-to-main.yml @574dde5](https://github.com/alfloop-dev/odayplus/blob/574dde52b56992b5088aedc74332e2e90fb40b44/.github/workflows/promote-dev-to-main.yml) · [run 47809053296](https://github.com/alfloop-dev/odayplus/actions/runs/47809053296) · [run 49470692571](https://github.com/alfloop-dev/odayplus/actions/runs/49470692571) · [574dde52b56992b5088aedc74332e2e90fb40b44 @574dde5](https://github.com/alfloop-dev/odayplus/tree/574dde52b56992b5088aedc74332e2e90fb40b44) · [run 49784299841](https://github.com/alfloop-dev/odayplus/actions/runs/49784299841) · [run 49784299841](https://github.com/alfloop-dev/odayplus/actions/runs/49784299841/job/153375252189) · [promote-dev-to-main.yml @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/.github/workflows/promote-dev-to-main.yml) · [check_product_release_gate.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/delivery_toolchain/e2e/check_product_release_gate.py) · [check_release_gate_registry.py @72da41a](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/delivery_toolchain/e2e/check_release_gate_registry.py) · [run 50642610650](https://github.com/alfloop-dev/odayplus/actions/runs/50642610650/job/156265958522) · [promote-dev-to-main.yml @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/.github/workflows/promote-dev-to-main.yml) · [check_product_release_gate.py @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/delivery_toolchain/e2e/check_product_release_gate.py) · [tiered-acceptance-policy.md @ee8c9d1](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/docs/evidence/runtime/ODP-CORE-OPS-PROD-READINESS-PACK-001/tiered-acceptance-policy.md)

## 4. 重複入口與退役條件

| 責任 | 保留 | 避免重做或誤刪 |
|---|---|---|
| W01、W02、W03、W20 | 原始資料版本、時點、訓練與發布各自留證 | 不另造 seed 或用開店筆數替代訓練列數 |
| W04–W10、W32 | EMGI 派送，主機執行，平台驗簽與發布，ODay 驗範圍及版本 | 不增排程、產品抓取、保存副本或第二個發布器 |
| W11–W13、W33 | 座標由 listing 保存，市場情報共用上下文，初評與重評分別保留生命週期 | 不再做第二套地圖、座標儲存與決策入口 |
| W17、W18、W29 | 財務視角分工，NetPlan adapter 驗版本，solver 消費輸入，報表讀已保存結果 | 不重算假設、另設核准儲存或匯出佇列 |
| W21、W22、W25 | SSR/BFF 共用服務身分，後端保留租戶、角色、版本、來源與稽核 | 不把各層信任邊界當廢碼 |
| W23、W24 | Intake 現用寫入等核准切換。external-fetch 只處理舊工作終態 | 不雙寫、不新增舊工作、不提早移除終態處理 |
| W27、W34 | 原刪碼收據與 canonical 新鮮度分開驗 | 不重派清理，不復原固定 24 小時計算 |

## 5. 原始清理交付與驗證（12/15交付；12/17已合併）

### 5.1 已刪除清單

| 刪除目標 | 刪前證據 | 保留的現用路徑 |
|---|---|---|
| `apps/web/features/operator/adapters.ts` | 只被孤立index匯出，無任何消費；in-memory/sessionStorage adapter | OperatorConsole session/bootstrap/API |
| `apps/web/features/operator/state.ts` | 僅上述舊adapter與barrel引用；純前端案件/決策狀態副本 | 各既有command/read owner及API狀態 |
| `apps/web/features/operator/policy.ts` | 僅孤立barrel引用；同名函式的真caller其實引用navigation.tsx | navigation與後端RBAC/ABAC/action permission |
| `ClientApprovalForm.tsx` | 自身與歷史文件引用，無import/route/registry | AVMDealRoomWorkspace.ApprovalPanel |
| `ClientCreateCaseButton.tsx` | 同上，沒有產品caller | AVMDealRoomWorkspace.CreateCase |
| `ClientRetryButton.tsx` | 只有自身 | 原error reset與workspace重讀 |
| `OfflineIndicator.tsx` | 只有自身、layout未載入 | operatorDataMode/UnavailableGate/ShellStates |
| `FeatureFlagGuard.tsx` | 全repo無caller，原來未攔任何操作 | 既有flag administration及服務端enforcement |
| `DataSourceBadge.tsx` | 只有自身元件測試；API ready被稱API live | 現有data-mode狀態；來源/環境/證據分開的需求保留 |
| `intakeFreshness.ts` | 孤立export、自測，無runtime；舊R3B已結案，未找到現役接線指派 | **沒有等價verdict**；W34補canonical判定，不恢復固定24h規則 |
| `_none_safe_min` wrapper | 定義與直接自測，runtime不用 | `candidate_features.none_safe_min`，四個原斷言轉驗此owner |
| `_retain_complete_store_windows` | 全repo只有定義 | `assemble_zone_absorption`逐店逐日完整性檢查，保留整區拒絕 |
| `_optional_nonnegative_number` | 全repo只有定義 | `_optional_money → _require_money → _require_nonnegative_number`精度/量級檢查 |

前端另刪只驗DataSourceBadge的自測檔，並移除失效export與只驗未採用freshness helper的測試片段；不是刪現行權限/來源驗收測試。歷史文件與Git歷史保留，不為清理改寫過去證據。

### 5.2 實際改動量及原始證據（保留原執行日期）

程式/相關測試共 **18 個改動檔案，新增 7 行、刪除 1781 行，淨減 1774 行**。11個整檔刪除包含10個前端實作檔與1個只驗孤立元件的測試；後端刪3個私有helper。文件行數不混入減碼數。

程式diff SHA-256：`4a39bbd53f52c655abfa5472639ddca12402191fc1fe30b55cb662336569af73`；命令為 `git diff --binary --full-index 33a04ad810 67694885da75 -- <同範圍路徑>`，基準 `33a04ad810d378e46829439f298e2305e70a0de0`。複查方已於 2026-12-15 在完整 clone 重算一致（70,060 bytes）。見[diff範圍收據](verification/cleanup-diff.json)。


| 驗證 | 原交付結果（非12/16重跑） | 範圍與限制 |
|---|---|---|
| Web TypeScript | exit 0 | [typecheck原log](verification/frontend-typecheck.log) |
| 現有UI/route/component回歸 | 5 suites、184 tests passed、exit 0 | 既有routes/AVM/OperatorConsole/shell/Intake detail；[原log](verification/frontend-targeted-ui.log)、[命令/時間/exit](verification/frontend-receipt.json) |
| 後端必要回歸 | 7檔、181 tests、0 failure/error/skip、exit 0 | [JUnit](verification/backend-junit.xml)；**用 `-m 'not requires_live_env'` 排除了PostgreSQL live標記案例**，不能用skip=0稱全跑 |
| 獨立import/入口查核 | 518個現存tracked JS/TS；被刪module inbound=0，nonliteral import/require=0 | 同名symbols另核實原import來源；[AST證據](verification/frontend-import-audit.json)、[獨立審閱](verification/cleanup-independent-review.md) |
| 邊界inventory | 已執行原 `check_code_boundaries.py --write-inventory`；1760 files PASS | 原inventory重新生成後無內容差異，不放寬規則 |
| Python lint／差異格式／文件結構 | Ruff 0.15.20（lock版）、diff check、36卡唯一ID/依賴無環與README/JSON內容同步均通過 | [結構與命令收據](verification/structural-checks.json)；本地檔案/相對連結有效，沒有宣稱對所有外部連結發請求 |

後端命令（測試環境是隔離venv、主要版本依lock對齊，但**不是完整 `uv sync --frozen`**）：

```bash
<validation-python> -m pytest \
  modules/heatzone/tests/test_absorption_inputs.py \
  modules/sitescore/tests/test_candidate_features.py \
  tests/domain/test_canonical_measurement_nullable.py \
  tests/unit/test_network_scoring_gate_measurement_contract.py \
  tests/unit/test_network_scoring_read_observation_scope.py \
  tests/contract/test_operator_network_scoring_api.py \
  tests/integration/test_format_conversion.py \
  -m 'not requires_live_env' -q --junitxml=<receipt-path>
```

前端log有localhost:3000連線拒絕stderr，runner最終184 passed/exit0；因此只記作本地回歸，沒有寫成真正API/瀏覽器旅程驗收。本批未改schema、SQL或交易邊界，不為無caller刪除再造鏡像測試。程式審閱由未寫本批code的代理完成，**不等同GitHub指定reviewer approval或task-review-gate**。

本輪清理不宣稱整個repo已無任何死碼。仍有caller的遷移路徑、獨立契約與需要接線的功能，已在§4及各卡具體列管；不能只憑名稱或測試數刪除。

規劃另經一次只讀技術審查，已修正score job owner、NetPlan財務adapter責任、財務/接線互等、HeatZone路徑及Forecast adapter等5項finding；兩項事實補正亦已關閉。見[審查與逐項接回](verification/backlog-review-and-resolution.md)。這是工作卡品質檢查，不是各項功能已完成，也不是正式核准。


<a id="journeys"></a>

## 6. W21 六條旅程的前置與讀回

沿 [原 runner](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/delivery_toolchain/e2e/live_business_journeys.py)、[Dev 前置清單](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/evidence/runtime/ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001/dev-prerequisites.md) 和 [#2166](https://github.com/alfloop-dev/odayplus/pull/2166) 以 `--journey` 分組驗。`SIMULATED` 限指定 Dev 模擬租戶與有效的 `dev-admin`，API、Web 與封存版本須相符。外租戶由該租戶的管理員核對身分，平台管理員不得代替業務角色。每組須證明本人可讀與越權拒絕，保留 ID、同筆讀回及適用的稽核。

| 旅程 | 必要資料與角色 | 操作後要讀回什麼 | 要求已完成 SiteScore 決策 |
|---|---|---|---|
| `franchise` | 兩租戶的 store_id 與門市範圍 | 本人門市報表與同範圍結果，驗外店拒絕。 | 否 |
| `operations` | 兩租戶的 issue_id | 同步處置與狀態轉換，讀回同一 issue 與歷程。 | 否 |
| `growth` | 兩租戶的 plan_id、主租戶 campaign_id，核准人與建立者分開 | 核對 PriceOps 原因與角色，輪詢 AdLift job 並讀回保存報告。 | 否 |
| `intake` | 兩租戶的 intake_id、可寫 listing 的角色與留存政策 | 讀回案件與來源。另送政策反例，驗 transition、audit、outbox 及 QUARANTINED。 | 否 |
| `expansion` | 兩租戶的 scenario_id、avmready 門市、rebalance_store_id、兩種 class 及 approval_ref | 核對 NetPlan 求解終態與 completedAt，再驗再平衡、方案與核准。 | 否 |
| `governance` | 兩租戶各有待核准的 approval_id 及完成的 evidence_decision_id，另備 approval_ref | 核准與匯出依職責分開。驗本次決策、canonical export、下載與稽核。 | 是 |

[Dev 作業 52531949718](https://github.com/alfloop-dev/odayplus/actions/runs/52531949718) 未附完整業務收據，不能據此推論各旅程執行失敗。上表是接手時的核對順序。角色與來源以當次 runner、實際邀請及 API 讀回為準。單組通過只記該組，六組同版才可交母卡。LIVE 仍須 full。

<a id="sources"></a>

## 7. W08 逐來源子卡

依 [DPF 實機前置盤點](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/docs/evidence/runtime/DPF-EMGI-CROSS-HOST-READINESS-261227/cross-host-readiness-audit.json)，16 項設定全關閉，實收筆數全部是 `null`。`MARKET_EVENTS` 與 `BRAND_STORE_LOCATOR` 為 `NO_REAL_ENDPOINT`，其餘 14 項為 `NOT_ACQUIRED`。表中已具離線接線的來源仍須逐一驗證真實存取與發布。

| 來源與任務 | 觸發 | 目前接線 | 接續工作 |
|---|---|---|---|
| `CWA`<br>`DPF-SRC-CWA-EVENTS-001` | `SCHEDULED` | 未對應場址 | 沿原 parser 核對測站與警特報、逐 job 額度與 OGDL 出處。警特報 affected_counties 與產品 affected_regions 待對齊，天氣尚無 Site Context 元件。 [測試](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/sources/test_context_events.py) |
| `MARKET_EVENTS`<br>`DPF-SRC-CWA-EVENTS-001` | `SCHEDULED` | 未接正規化 | 取得具名真實公告端點，將發現、候選、核准分開。報導不可直接視為確認事件。 [測試](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/sources/test_context_events.py) |
| `TDX`<br>`DPF-SRC-OSM-TDX-001` | `SCHEDULED` | 僅停車離線 | 停車僅有離線發布。沿 OAuth 與官方代碼核對供給、即時剩位、速度、流量各自的量測來源、範圍與額度。 [測試](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/sources/test_transport_sources.py) |
| `OSM`<br>`DPF-SRC-OSM-TDX-001` | `SCHEDULED` | 未接正規化 | 沿bounded PBF reader固定graph/release與範圍；保留ODbL出處，部分資料不宣稱全台 [測試](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/sources/test_transport_sources.py) |
| `MOF`<br>`DPF-SRC-MOF-MOI-001` | `SCHEDULED` | 未接正規化 | 真批次讀回與出處；自然人欄位RESTRICTED、發布前遮蔽，保留實收/隔離分母 [測試](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/sources/test_mof_moi.py) |
| `MOI_RENTAL`<br>`DPF-SRC-MOF-MOI-001` | `SCHEDULED` | 未接正規化 | 既有5,744列單檔證據不是全台覆蓋；按縣市/季別讀完整頁/檔、門牌段與備註INTERNAL、逐期lineage [測試](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/sources/test_mof_moi.py) |
| `RIS`<br>`DPF-SRC-RIS-NLSC-001` | `SCHEDULED` | 總量未對帳 | 接續官方人口期別與 5/8/11 碼幾何關聯。對帳總量前維持 partial，列出未匹配範圍。 [測試](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/sources/test_ris_nlsc.py) |
| `NLSC`<br>`DPF-SRC-RIS-NLSC-001` | `SCHEDULED` | 未接正規化 | 重用22縣市/SHP/ZIP成果；邊界與行政碼版本核對，存真geometry並與RIS同版發布 [測試](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/sources/test_ris_nlsc.py) |
| `OVERTURE`<br>`DPF-SRC-POI-001` | `SCHEDULED` | 未接正規化 | 用固定開放release與bounded Parquet讀取；保留CDLA-Permissive/ODbL與欄位限制/來源 [測試](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/sources/test_poi_sources.py) |
| `FOURSQUARE`<br>`DPF-SRC-POI-001` | `SCHEDULED` | 未接正規化 | 只接核准Apache-2.0開放資料集及NOTICE，不替換成付費Places API；固定release去重讀回 [測試](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/sources/test_poi_sources.py) |
| `BRAND_STORE_LOCATOR`<br>`DPF-SRC-POI-001` | `SCHEDULED` | 未接正規化 | 預設 bucket 無可用端點。核准具名品牌官網與允許的存取方式，按每週頻率驗 parser、停止與範圍。 [測試](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/sources/test_poi_sources.py) |
| `TGOS`<br>`DPF-SRC-TGOS-001` | `ON_DEMAND` | 未接正規化 | 僅新增或變更地址觸發，核對精度、來源及地址版本。相同地址不輪詢、不批次刷新。 [測試](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/sources/test_tgos.py) |
| `GOOGLE_PLACES`<br>`DPF-SRC-POI-001` | `ON_DEMAND` | 拒收原文 | 單筆 verifier 的獨立審閱見 DPF #82（0448211c1df8，Codex2 通過 task-review-gate）。主機准入時核對實際接線與審閱範圍。單一候選核准且預算有效才執行，只留 place ID 與結論。原文禁入 log、bundle、cache、隔離與留存。 [測試](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/sources/test_poi_sources.py) |
| `LISTINGS`<br>`DPF-SRC-LISTING-001` | `EVENT_DRIVEN` | 未接正規化 | 現用預設FNP國產署標租、591僅在調查表；把核准商用店面channel及分頁/new/updated/removed規則接原pipeline；缺頁不當零物件 [測試](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/sources/test_listing_sources.py) |
| `MOBILITY`<br>`DPF-SRC-MOBILITY-001` | `EVENT_DRIVEN` | 未接正規化 | 區分TRTC站點分時進出、synthetic OD、街道人流估計；記空間/時間粒度及observed/estimated；專有電信資料不假設已取得 [測試](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/sources/test_mobility_sources.py) |
| `SURVEY`<br>`DPF-SRC-SURVEY-001` | `EVENT_DRIVEN` | 未接正規化 | 既有 asset 已改讀 read_published_surveys。核對正式提交、審核版本與已發布資料，拒絕未審紀錄並補事件讀回。 [測試](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/tests/sources/test_survey_ingestion.py) |

每項沿 W04、W06 核對真實來源、期間、地區、數量、授權、額度、保存及撤回。實際更新方式以表中排程、單次需求或事件為準。Google Places 的准入、審閱證據與允許保存的欄位見上表。逐來源機器欄位及測試檔見 [JSON](work-items.json)。

## 8. 交付與結案要求

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

保留原任務分級。未標明仍按 Tier 2 處理。持久化流程須驗證實際寫入、重啟與讀回。以 SIMULATED 資料驗證部署時，清楚標明來源、執行環境、版本及驗收範圍。

## 9. 查核範圍與歷史證據

- [12/27 交接報告](progress-review-2026-12-27.md)、[固定版本與部署摘要](verification/progress-snapshot-2026-12-27.json)、[本輪文件檢查](verification/progress-document-checks-2026-12-27.json)。
- [12/20 報告](progress-review-2026-12-20.md)、[12/16 報告](progress-review-2026-12-16.md)、[原盤點](../ODAY_PLUS_COMPREHENSIVE_PROJECT_STATUS_AUDIT_2026-12-13.md)、[工程基線](../../architecture/ODAY_PLUS_EXECUTION_BASELINE.md)。
- [來源核准 #1418](https://github.com/alfloop-dev/odayplus/issues/1418)、[舊入口處置](../../design/emgi/v0.4.1/LEGACY_EXTERNAL_DATA_DISPOSITION.yaml)、[原清理審閱](verification/cleanup-independent-review.md)。

本輪核對程式、測試、既有合併與已保存的收據。未重跑產品測試、啟用來源、寫入業務資料、訓練模型或執行部署。
