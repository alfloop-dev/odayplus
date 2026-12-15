# ODay Plus 全面專案盤點與下一階段執行基準

> **2026-12-15 執行更新：** 本文保留 12/13 的歷史盤點。開發派工請改讀 [詳細工作卡、單一入口及實際清理交付](ODAY_PLUS_EXECUTION_BACKLOG_2026-12-15/README.md)，以及同內容的 [work-items.json](ODAY_PLUS_EXECUTION_BACKLOG_2026-12-15/work-items.json)。新版逐項核對了後續合併與開啟中的 PR，列出 34 個工作項目、16 來源子卡、驗收條件、現行 owner／caller 與刪碼證據。
>
> 沿用使用者決定：**本階段營業資料先模擬，外部資料真實採集並使用獨立 Collector 主機**。真實營業資料／租約及商用準確率是後續校準，不列為目前工程前置。#1900 已合併，12/11 billing 記錄不代表現在仍受阻；統一模擬清單、財務基準與部分 Forecast／EMGI／干預修正也已合併。Collector 四卡已在 data-platform #86 編目，沿用 `DPF-COLLECTOR-*`，不要再按本文舊提案另開一套任務。

- 文件類型：Project Status Audit / Engineering Gap Assessment
- 盤點日期：2026-12-13（Asia/Taipei）
- 文件狀態：提交審查；不是產品驗收、release approval 或 production GO
- 產品 Repository：`alfloop-dev/odayplus`
- 資料平台 Repository：`alfloop-dev/oday-data-platform`
- ODay Plus 盤點基準：`dev@f26d33c2a8d12cad28b296646be5247b2145a6bc`
- ODay Data Platform 盤點基準：`dev@815476b620f24efc8d01d75752e749deabd87407`
- 盤點方式：唯讀檢查 GitHub branch、PR、workflow、程式路徑、設計文件與 runtime evidence；未執行新的資料寫入、外部來源擷取、模型訓練或雲端變更。

> **重要聲明**：本文件是截至指定 commit 與可讀取證據的工程盤點。程式存在、單元測試通過、SIMULATED 資料流程通過、Dev 部署成功、正式業務驗收通過，是五種不同的證據層級，不得互相替代。本文的「已實作」不代表所有環境均已部署；「已部署」不代表業務功能已完成驗收。

---

## 1. 執行摘要

ODay Plus 已經具備大型模組化產品的主要工程基礎：OpsBoard 前後端、業務模組、資料契約、權限與租戶隔離、持久化、工作佇列、稽核、模型治理、最佳化器及 GCP release 流程均已有相當數量的程式與測試。

目前主要問題不是缺少更多模組，而是部分模組尚未串成可驗證的端到端業務閉環，外部資料平台的採集與發布路徑也尚未以最新、完整的 runtime evidence 證明。

### 1.1 整體判斷

| 面向 | 盤點判斷 | 證據層級與限制 |
|---|---|---|
| 產品架構與模組骨架 | 已建立 | 以目前 dev tree、設計文件及程式路徑為據 |
| 前後端與 OpsBoard | 已有大量實作 | 有 component/API/contract tests；完整角色 UAT 仍須另驗 |
| 資料契約與持久化 | 已有核心實作 | 不代表所有模組資料來源均已完成整合 |
| SIMULATED 營業資料 | 已有實際資料管線驗證 | Forecast 有 10 店、4,789 筆交易的歷史收據；不代表模型品質已通過 |
| AI / OR 模組 | 主要模組已有程式框架與部分執行路徑 | 各模組模型品質、資料覆蓋與業務驗收成熟度不同 |
| EMGI 外部資料能力 | 有 adapter、provider、排程及資料平台程式 | 多數來源尚未證明已完成最新部署、全量接入及發布 |
| 獨立外部 Collector Host | 尚未找到 ODay 專屬部署完成證據 | 必須獨立建置／驗證，不可把既有 GKE daemon 等同第三地採集主機 |
| 六組業務 SIMULATED E2E | 歷史收據仍有實際失敗與缺件 | PR #1922/#1926 修補的是驗收工具與證據整理，不是重新跑通六條旅程 |
| Dev release | 12/13 workflow 成功 | 僅證明指定 dev SHA 的 release workflow 成功，不是 full profile、production GO 或完整產品驗收 |
| 完整產品驗收 | 尚未完成 | 尚需角色操作、六旅程、外部資料、模型與 UAT 證據 |

### 1.2 最重要的三個閉環

下一階段應聚焦完成：

1. **模擬營業資料 → Model-ready Dataset → 模型訓練／推論 → 營運決策 → 結果回填。**
2. **外部來源 → 獨立 Collector → EMGI 接收 → Raw / Canonical / Retention → Data Product → HeatZone / Listing / SiteScore。**
3. **使用者操作 → 權限檢查 → 業務寫入 → 持久化讀回 → Audit Evidence → 獨立驗收。**

---

## 2. 盤點範圍、基準與判定方法

### 2.1 Repository 與分支

| Repository | 本次盤點分支 | 基準 SHA | 職責 |
|---|---|---|---|
| `alfloop-dev/odayplus` | `dev` | `f26d33c2a8d12cad28b296646be5247b2145a6bc` | 產品、OpsBoard、AI/OR 模組、API、治理、release |
| `alfloop-dev/oday-data-platform` | `dev` | `815476b620f24efc8d01d75752e749deabd87407` | 資料擷取、Dagster、EMGI、資料轉換及發布能力 |

本次盤點以兩個 Repository 的 dev 為基準，不以 main 分支的舊版本推論最新開發進度。

### 2.2 狀態用語

| 狀態 | 定義 |
|---|---|
| 已實作 | 可在指定 commit 找到實際程式、API、worker 或 UI，不只是文件或空殼 |
| 已測試 | 有可追溯的測試結果；必須同時標明是 unit、integration、offline E2E 或 live |
| SIMULATED 已驗證 | 以明確標記的模擬資料走過指定資料／業務流程 |
| 已部署 | 有指定 SHA、環境、workflow 或 runtime receipt 證明部署完成 |
| 部分完成 | 核心路徑存在，但仍有已知功能、資料或驗收缺口 |
| BLOCKED | 缺少必要前置條件、外部證據或權限，不能宣稱完成 |
| 未證明 | 本次讀取到的證據不足以判斷，不等於程式一定不存在 |

### 2.3 證據分級

- E0：設計文件、需求或規劃。
- E1：程式碼、API、schema、worker 或 UI 實作。
- E2：單元、元件、契約與離線測試。
- E3：隔離環境整合測試、資料庫／registry 實際讀回。
- E4：指定環境的部署與 runtime receipt。
- E5：以核准角色、資料、模型及持久化結果完成的業務驗收與具名 UAT。

高階證據不能由低階證據推定。特別是 E2 不等於 E4，E4 不等於 E5。

---

## 3. 目標架構與 Repository 邊界

### 3.1 產品與資料平台的責任分工

| 層級 | 主要責任 | 不應承擔的責任 |
|---|---|---|
| ODay Plus Product | 業務流程、使用者權限、決策、AI/OR 推論與呈現、審核、Audit | 不應各模組自行維護重複的外部來源爬蟲 |
| ODay Data Platform / EMGI | 來源契約、採集治理、raw evidence、標準化、資料品質、retention、發布 | 不應替代 ODay Plus 的產品授權與最終業務決策 |
| 獨立 Collector Host | 執行獲准的外部 HTTP/browser 採集，輸出可驗證資料包 | 不持有產品資料庫憑證、不直接寫入 ODay Plus 業務資料庫、不繞過來源政策 |
| GCP Product Runtime | API、Web、worker、資料庫、模型 registry、release 與監控 | 不應因採集方便而讓產品主應用直接承擔任意網頁爬取 |

### 3.2 EMGI 與 legacy external data 邊界

ODay Plus 的 `docs/design/emgi/v0.4.1/LEGACY_EXTERNAL_DATA_DISPOSITION.yaml` 已建立 whole-tree 邊界規範：

- 新的 EMGI producer capability 歸屬 `alfloop-dev/oday-data-platform`。
- `odayplus` 是資料消費端，應透過版本化 contract/client/read facade 取得發布資料。
- `odayplus/modules/external_data/providers/**`、`connectors/**`、`workers/**` 等舊 producer 路徑列為 frozen legacy producer，不得擴張新採集能力。
- 人工輔助 Listing Intake、產品審核流程及產品本身的 SiteScore、HeatZone、NetPlan 等仍屬允許的產品範圍。

這個邊界必須維持，避免兩個 Repository 各自發展 provider registry、scheduler、credential 與 raw store。

參考：
- [Legacy External Data Disposition](../design/emgi/v0.4.1/LEGACY_EXTERNAL_DATA_DISPOSITION.yaml)
- [External Source Ingestion Architecture](../architecture/external-source-ingestion/README.md)

### 3.3 建議的資料流

```text
External Sources
  ├─ Government APIs / Open Data
  ├─ POI / OSM / Transport
  ├─ Approved Listings / Brand Sites
  └─ Mobility / Survey
          │
          ▼
Independent Collector Host
  ├─ Source-specific adapter
  ├─ Policy-bound job execution
  ├─ HTTP / Browser capture
  ├─ Rate limit / retry / circuit breaker
  ├─ Raw bytes + content hash
  └─ Signed/verified delivery manifest
          │ HTTPS pull bundle
          ▼
ODay Data Platform / EMGI
  ├─ Intake + provenance verification
  ├─ Raw snapshot / retention
  ├─ Contract validation / quarantine
  ├─ Canonical normalization
  ├─ PostGIS / BigQuery / object storage
  └─ Versioned Data Product Publisher
          │ Contract/API/client
          ▼
ODay Plus
  ├─ HeatZone / Listing Radar
  ├─ SiteScore / Site Economics / AVM
  ├─ ForecastOps / InterventionOps
  └─ NetPlan / PriceOps / AdLift / OpsBoard
```

此圖為目標責任分工，不代表上述每一個部署節點都已存在或已完成驗收。

---

## 4. SIMULATED 營業資料盤點

### 4.1 Forecast 歷史資料回填

目前已找到 `ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001` 的 SIMULATED readback evidence。

| 指標 | 收據結果 |
|---|---:|
| Tenant | 1 |
| Stores | 10 |
| Source orders | 4,789 |
| Canonical transactions | 4,789 |
| Order lineage rows | 4,789 |
| Taipei business-day order runs | 183 |
| Successful runs | 183 |
| Forecast store-day rows | 1,792 |
| Eligible training rows | 1,244 |
| Expanded horizon rows | 2,062 |
| 4-week horizon rows | 934 |
| 8-week horizon rows | 681 |
| 12-week horizon rows | 447 |
| 24-week horizon rows | 0 |

資料流程為：

`backfill.main → DataPlaneRunner → MongoSource → PsycopgCanonicalStore → ModelReadyViewInstaller → PostgresModelReadySource → expand_forecast_horizon_rows`

收據明確標示 SIMULATED，並且 `proves_training_or_model_quality=false`。因此：

- 可以認列資料回填、Canonical、Lineage、Model-ready view 與 horizon expansion 的模擬流程驗證。
- 不可認列為真實資料驗證。
- 不可認列為模型訓練完成或模型品質通過。
- 24 週 horizon 尚未有資料，因現有 180 天歷史與連續性不足以形成 168 天預測訓練區間。
- 一個 store 的 segment rows 低於最低樣本門檻。
- 只有失敗訂單的 store-day 可能沒有營收列，應釐清 0 revenue 與 no observation 的語意。

證據：
- [Forecast simulated history readback](runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/simulated_history_readback.json)
- [Forecast backfill README](runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/README.md)

### 4.2 SiteScore seed 與模型註冊

PR #1899 的交付說明記錄：

- SiteScore Dev seed 從 280 家擴充到 360 家。
- 修正開店日期 provenance，讀回檢查為 360 / 360。
- 640 筆 lineage 在重跑後維持一致。
- PostgreSQL 16 下完成相關整合檢查。
- 本機 MLflow registry 與持久化 product storage 有 12 個 SiteScore / HeatZone 情境測試。

但該 PR 仍為 open、未合併。PR 說明也指出：
- producer fix PR #1900 必須先合併。
- 需要恢復 Dev 專案 billing。
- Dev backfill、training、registry readback 仍 pending。

因此 SiteScore 的 360 店結果目前是 PR 所述的隔離／本機驗證，不得寫成 Dev 已經完成回填或模型已註冊。

證據：[PR #1899](https://github.com/alfloop-dev/odayplus/pull/1899)

### 4.3 統一模擬資料要求

建議將模擬資料分為兩個明確資料族群：

1. **Operational Simulation**
   - 門市、設備、交易、營業時間、價格、維修、停機、租金、成本、促銷與門市生命週期。
   - 固定 seed、as-of、資料版本、tenant/store identity。
   - 保留真實業務時間語意與來源 lineage。

2. **Scenario / Fault Injection**
   - 道路施工、設備故障、交易漏傳、促銷、競店進入、季節變動、租約到期、價格調整。
   - 每個注入事件有 scenario_id、注入時間、影響範圍、預期觀測欄位。
   - 不可將測試注入標記隱藏後當作一般訓練資料。

必要交付：
- 可重跑的 generator 與版本。
- 固定 seed 與 deterministic output。
- 10 店 Forecast 與 360 店 SiteScore 資料的身份與 lineage 對照。
- 24 週可用歷史與 segment 樣本門檻。
- 零營收、無觀測、資料缺失、設備停機等狀態分離。
- 所有模擬資料必須有 SIMULATED 標記，不能混作 real/live。

---

## 5. 六組核心業務流程盤點

### 5.1 歷史 SIMULATED 收據

原始業務收據來自 PR #1891 固定 commit：

`65db5e7488167d593406cf55ed221f140ed033e6`

收據時間：`2026-12-09T13:07:42.829222+00:00`  
Run tag：`sim3-20261209T130446Z-612919`  
Profile：`dev-admin`  
Tenant store population：15 stores  
Actors：7 個不同 subject、非 platform admin 的模擬角色。

角色包含：
- operations_manager
- marketing_manager / pricing_manager
- expansion_user
- site_reviewer
- executive
- franchisee
- operator_viewer

角色登入與 principal readback 成功，不等於已證明每個帳號由正式邀請／接受流程建立。歷史收據未提供足夠的 invitation provenance。

### 5.2 六旅程結果

| Journey | 已記錄的成功觀測 | 已記錄的失敗／缺件 | 判定 |
|---|---|---|---|
| Operations | 15 stores、27 issues；triage write 200；readback status triaged | 缺少每次寫入對應的 durable audit readback | BLOCKED |
| Growth | PriceOps create/simulate；AdLift job 202 並讀回 succeeded | optimize 422、submit 422、report read 404；缺少獨立核准與版本綁定 | BLOCKED |
| Expansion | NetPlan scenario create 201；scenario readback 200 | solve 500、submit 422、network rebalance store_count 0 | BLOCKED |
| Governance | Snapshot 200；evidence package readback 200 | export 403；沒有成功的業務決策／授權匯出 | BLOCKED |
| Franchise | Own-store read、report write、report readback 成功 | 缺少 durable audit readback | BLOCKED |
| Intake | Operator intake list 200；權限拒絕 403 | manual submit 503、blocked source probe 503、readback null | BLOCKED |

原收據只有 Operations 與 Franchise 有 `passed=true`，另外四旅程沒有 `passed` 欄位。六旅程整體仍因證據不足判定 BLOCKED。

### 5.3 12/13 新增的工程修補

- PR #1922 已合併：增加六旅程缺件判斷的離線 regression tests；合流後測試結果為 569 tests、0 failures、0 errors、0 skipped，並補 lint 與 boundary inventory。
- PR #1926 已合併：接回六組 SIMULATED 假設表，核對 #1891 歷史收據 SHA、角色範圍、旅程結果及缺件，明確保留 BLOCKED 判定。

這兩項是驗收程式與歷史證據品質的改善，不是重新執行六條旅程，更不是六組旅程已通過。

證據：
- [PR #1891 原始 SIMULATED 收據](https://github.com/alfloop-dev/odayplus/pull/1891)
- [PR #1922 離線驗收回歸](https://github.com/alfloop-dev/odayplus/pull/1922)
- [PR #1926 SIMULATED 假設表與收據核對](https://github.com/alfloop-dev/odayplus/pull/1926)

### 5.4 六旅程完成條件

每一旅程都必須具備：
1. 明確的角色、tenant、store scope 與邀請／接受 provenance。
2. API / Web release SHA、profile、manifest digest 一致。
3. 真正執行業務操作，而非只讀畫面或 route title。
4. POST 後取得實際業務 record ID。
5. 以相同 tenant／actor scope 進行 durable GET readback。
6. 對應 Audit event ID、actor、action、entity、reason、correlation ID。
7. 權限拒絕與跨 tenant isolation 的正反例。
8. 完整 sealed receipt、runner identity、exit code、exact SHA。
9. 具名獨立 reviewer；不得自我核准。
10. 明確標記 SIMULATED，不得冒充 live 或 production acceptance。

---

## 6. 外部資料採集與 EMGI

### 6.1 已有的程式能力

ODay Plus 的舊 external_data 模組可找到 provider、connector、scheduled fetch、snapshot 與 ingestion 等程式，但已被 whole-tree disposition 列為 frozen legacy producer，不應繼續擴充。

ODay Data Platform 的 `dev` 已有 Dagster、external source assets、provider policy、source contracts、raw acquisition 與資料平台部署基礎。其 repository README 描述 MongoDB → raw dlt → DuckDB / PostgreSQL 的開發與部署方式。

但本次讀到的 `oday-data-platform/dev` 最新 commit 為：

`815476b620f24efc8d01d75752e749deabd87407`（2026-10-21）

本次未找到 12/13 更新後的資料平台 dev commit 或新部署 receipt。這表示不能宣稱資料平台已跟上 ODay Plus 12 月的最新整合進度。

### 6.2 外部來源清單與逐來源條件

負責人於 2026-10-06 透過 Issue #1418 具名核准 16 個來源，決定為 `approved_with_conditions`，適用 dev 有界擷取與保存及 production 自動更新。

| Source | 核准範圍／主要義務 | 目前不得推定的事項 |
|---|---|---|
| CWA | OGDL-Taiwan-1.0、標示來源、API key、流量限制 | 不代表已部署有效憑證或排程 |
| TDX | OGDL-Taiwan-1.0、OAuth、會員條款及流量限制 | 不代表已完成全部 endpoint |
| MARKET_EVENTS | 僅公開公告來源 | 尚無 adapter，接線與審查前不得啟用 |
| MOF | 標示來源；自然人欄位 RESTRICTED | 不代表所有欄位遮蔽已完成 |
| OSM | ODbL、標示 © OpenStreetMap contributors、遵守 share-alike | 不代表全量圖資已發布 |
| MOI_RENTAL | 標示來源；門牌區段與備註 INTERNAL | 不代表正式下載與期別已接通 |
| RIS | 標示來源 | 不代表全國資料已完整正規化 |
| NLSC | 標示來源 | 不代表圖資 join 與版本已完成 |
| OVERTURE | CDLA-Permissive / ODbL 混合條款；限制個資欄位 | 不代表最新 release 已採集 |
| FOURSQUARE | 僅開放資料集；Apache-2.0；不含付費 Places API | 不得擴張成付費 API 抓取 |
| BRAND_STORE_LOCATOR | robots.txt、低頻每週；遵守各品牌網站條款 | 尚無 adapter，接線與審查前不得啟用 |
| TGOS | 新增／變更地址時按需查詢 | 不得固定輪詢 |
| GOOGLE_PLACES | 候選點逐筆驗證；不得全量／週期抓取；不得保存原始回應或快取；僅保存 place ID 與驗證結論；須預算上限 | 啟用前須先完成程式修改與審查 |
| LISTINGS | 核准者承擔無供應合約風險；商業與個資欄位分類 | 不代表任意網站均可爬取 |
| MOBILITY | 政府開放資料；若改接專有供應商須另核准 | 不代表已有真正的人流資料 feed |
| SURVEY | 第一方資料；調查員身分與自由文字 RESTRICTED | 不代表所有欄位遮蔽已實施 |

重要：來源核准不是無條件開啟。逐來源 adapter、資料分類、credential、terms、來源政策、egress lease、部署與 runtime proof 都必須完成。特別是 Issue #1418 已明確指出，部分來源尚無 adapter，部分來源啟用前必須修改程式。

證據：[HUMAN-OSS-LEGAL-APPROVAL-001 / Issue #1418](https://github.com/alfloop-dev/odayplus/issues/1418)

### 6.3 八域資料來源缺口

現有 `DOMAIN_GAP_ASSESSMENT.md` 將來源成熟度定義為：

`DISCOVERED → CONFIGURED → CONTRACT_TESTED → LIVE_CAPTURED → RAW_READBACK_VERIFIED → NORMALIZED_VERIFIED → RETAINED_IN_CLOUD → RELEASE_ELIGIBLE → ACTIVATED`

已知主要缺口：

- CWA：部署 API key 與官方端點連通性仍需查證。
- TDX / OSM：OAuth、配額、PBF parser、檔案大小與地理範圍需實測。
- POI：公開 release URL、版本、品牌資料真實性與授權限制需處理。
- MOF / MOI：MOF 既有 100 筆 probe 為歷史局部證據，主線 endpoint/parser 尚有缺口；MOI 期別與下載檔需驗證。
- RIS / NLSC：RIS 既有 31 筆 probe 為歷史局部證據，非全國資料；行政代碼與圖資版本 join 待驗。
- Listings：既有某些入口仍有示例 payload／example URL 的歷史缺口；新接線需沿核准來源及 intake 邊界。
- Mobility：不得用硬編碼流量值冒充 observed mobility。
- Site Context：必須消費真實上游 component manifests，不可只回 metadata 或 hash identifier。

證據：
- [Domain Gap Assessment](../architecture/external-source-ingestion/DOMAIN_GAP_ASSESSMENT.md)
- [Source Verification](../architecture/external-source-ingestion/SOURCE_VERIFICATION.md)
- [Task Dedup Report](../architecture/external-source-ingestion/TASK_DEDUP_REPORT.md)

### 6.4 獨立 Collector Host：現況與目標

**現況判斷：本次尚未找到 ODay 專屬獨立 Collector Host 已部署並完成 runtime acceptance 的證據。**

目前資料平台 GKE / Dagster daemon 與獨立採集主機不是同一個概念。既有 GKE deployment 不足以證明已實現第三地 browser/crawler host、Pull-only bundle delivery 與完整隔離。

目標責任：

- Collector 只執行 EMGI 核准的採集 job。
- EMGI 是來源授權、排程、provider selection 與 job policy 的權威控制面。
- Collector 不得建立第二套來源授權或獨立 cron。
- Collector 不持有 ODay Plus 業務資料庫憑證。
- Collector 不直接寫入產品業務資料庫。
- Raw bytes、snapshot、checksum、source identity、observed_at、fetched_at、job/correlation ID 必須可追溯。
- 交付採 HTTPS Pull-only bundle；EMGI 接收端負責驗證、落地、標準化與發布。
- Google Places 必須依核准條件不保存原始 response、不建立不允許的 cache。
- 來源未啟用、憑證無效、lease 過期、egress 未授權時 fail closed。

建議分層：

1. Collector Host：HTTP crawler、browser automation、source adapter、rate limit、retry、raw snapshot、manifest、bundle server。
2. EMGI Control Plane：source registry、approval receipt、schedule、job dispatch、lease、quarantine、retention。
3. EMGI Data Plane：bundle intake、raw/canonical、PostGIS/BigQuery、data quality、publisher。
4. ODay Plus Consumer：versioned client、read facade、資料新鮮度與 lineage 顯示。

這是下一階段設計與工程交付目標，不是既有功能完成聲明。

### 6.5 EMGI 發布鏈與既有 PR

外部資料任務去重報告已有以下依賴方向：

`PUBLIC SOURCE LIVE INGESTION REPAIR → Official / Transport-POI / Listing / Mobility / Acquisition-Retention → Site Context Real Components → Masked Release Snapshot → External Audit → Source Activation`

PR #63（`DPF-EMGI-MASKED-RELEASE-SNAPSHOT-001`）目前仍 open、未合併。不能把它寫成已完成的正式八域 masked release。

另外，sources-off release 的 default-deny 是正確安全姿態，不代表資料採集功能已完成。來源保持關閉時，產品可先部署與測試，但不能聲稱外部資料已被擷取。

參考：
- [PR #63](https://github.com/alfloop-dev/oday-data-platform/pull/63)
- [External Source Task Dedup](../architecture/external-source-ingestion/TASK_DEDUP_REPORT.md)
- [Sources-off Release Admission Remediation](runtime/ODP-SOURCES-OFF-RELEASE-ADMISSION-REMEDIATION-001/README.md)

---

## 7. AI / OR 模組實作盤點

以下是依目前程式路徑與可讀證據的工程判斷；「成熟度」不代表模型已達正式上線品質。

| 模組 | 已找到的實作能力 | 主要未完成驗證／缺口 |
|---|---|---|
| ForecastOps | Forecasting application、engine adapter、production runtime、worker、root-cause evidence、model-ready view | 24 週資料、模型訓練與品質、segment coverage、異常根因分類與回測 |
| HeatZone | scoring、composition、merge/split、absorption inputs/outcome、v3/shadow | 真實 POI / mobility / listing、point-in-time label authority、吸收結果、Merge/Split 全流程 |
| Listing Pipeline | Listing intake、identity、evidence、review、promotion、listing UI | 核准來源採集、真實房源 feed、retention、正式發布與資料品質 |
| SiteScore | candidate features、scoring、reporting、score execution、worker、v3 service | 360 店 Dev seed/readback、V3 產品接線、校準、真實外部特徵 |
| Site Economics | context inputs、format conversion、financial simulator、durable repository | 標準店成本與參數治理、完整案例、營運資料回歸 |
| AVM | valuation、production、calibration、outcome calibration、depreciation contract | 折舊契約、registry/promotion、校準與 rollback 讀回 |
| NetPlan | planning、production、solver worker、OR-Tools solver、lease constraints、approval/outcome | 跨期約束、資料來源、真實租約 feed（目前 lease pilot 為 SIMULATED）、六旅程實際驗收 |
| PriceOps | price planning、simulation、approval separation、execution lifecycle | 正式最佳化輸入、獨立核准、干預資料及效果驗證 |
| AdLift | campaign、job、report、ad lift workflow | report durable readback、真實執行資料、對照組及因果識別 |
| InterventionOps | intervention lifecycle、approval、effect/evaluation、evidence | 操作結果回填、效果成熟期、因果與營運閉環 |
| Learning Hub | model registry、release controller、model capabilities、model cards | 正式訓練、production model bindings、promotion/rollback 與品質驗收 |
| OpsBoard | operator console、workspaces、task center、notification、network、growth、governance UI | 角色化全流程、正式視覺驗收、六旅程持久化與 Audit readback |
| Governance / Audit | governance workspace、canonical evidence、monitoring、decision comments、audit | 每項業務寫入與 durable audit event 逐筆對應、授權匯出及真人 UAT |

### 7.1 ForecastOps 建議

不要先以「增加 LSTM」作為主要進度指標。優先完成：
- Baseline：StatsForecast / MLForecast 的可重跑基準。
- Enhance：特徵、分群、模型與校準增益。
- Forecast quality：MAE / WAPE / bias、prediction interval coverage、segment-level metrics。
- Root cause：異常原因分類、證據與人工確認。
- Comparable cohort：控制店型、店齡、區域與資料完整度，將促銷、施工、設備停機作為事件／混雜因子，而不是單純把店硬分群。
- Action outcome：保存調價、促銷、維修、遷點等 intervention 與 outcome，供後續因果／bandit 評估。

### 7.2 HeatZone / SiteScore 建議

資料來源要可落地，至少區分：
- 人口、戶數與住宅密度：政府開放資料。
- 道路與步行路網：OSM。
- 停車與大眾運輸：TDX。
- POI：Overture / 核准開放資料集。
- 競爭店：品牌門市 locator、人工核驗與合法來源。
- 房源與租金：核准 feed、人工 intake、政府租賃實價資料。
- Mobility：有合法 measure/unit/timegrain 的匿名聚合資料；不可用車站搭乘量冒充店門口人流。
- 現勘：標準化 survey 與照片／證據 metadata。

每個 feature 必須保留 source_id、snapshot_id、observed_at、effective_at、spatial resolution、quality/freshness、license/use flag。

### 7.3 Site Economics / AVM 建議

以標準店設備配置作為共同基準，並把下列參數版本化：
- 3 台 27KG、3 台 17KG。
- 設備投資、付款期、折舊年限、維護與汰換。
- 水、電、瓦斯、清潔劑及耗材。
- 租金、管理費、人力、清潔、保險。
- 每台設備迴轉數、利用率、價格帶與促銷。
- 新店暖機曲線與成熟期。
- 稅務、融資、資本成本、殘值及退出成本。

DCF、NPV、IRR、Payback、AVM valuation 必須使用同一套經核准的參數與期間語意；模型預測與財務假設應分開顯示。

### 7.4 NetPlan 建議

NetPlan 應保持 constraint optimization，不應退化成文字型 AI 建議：
- CP-SAT：留店／改善／遷點／退出、租約節點、資本預算、人力、裝機與搬遷產能、跨期決策。
- Routing/VRP：未來若將維修派工、巡店與搬遷路徑納入，再獨立評估。
- 每次 solve 保存 input snapshot、feature/model version、solver version、constraints、objective、infeasibility diagnostics、selected actions、approval 與 outcome。
- 未經核准的租約或來源資料只能標示 SIMULATED，不得混入正式決策。

---

## 8. OpsBoard、API、治理與工程基礎

### 8.1 已有基礎

目前 dev tree 可找到：
- Next.js / React Operator Console。
- Store Ops、Growth、Governance、Network / SiteScore、AVM Deal Room。
- Listing Intake 與 evidence review。
- API / BFF、operator session、role policy、tenant context。
- PostgreSQL persistence、durable job、worker。
- Canonical evidence、monitoring、audit、decision comments。
- Model release controller、feature flags。
- Release manifest、deployment workflow、Terraform 與 GCP runbook。

### 8.2 仍須完成的產品驗收

- 以非 platform-admin 角色完成真實 UI 操作。
- API 與 Web release SHA、profile、manifest digest 一致。
- 每個寫入動作都讀回 durable record。
- Audit event 能精確關聯 actor/action/entity/reason/correlation。
- 具體驗證跨 tenant、跨 store、不同 role 的拒絕行為。
- 390 / 1024 / 1440 寬度的完整必要路由視覺驗收。
- 正式營運角色簽核與獨立 reviewer。

Issue #1433 的遠端視覺驗收要求仍包括：含版型修正的部署、非平台管理員營運角色、21 個視覺截圖位置、7 routes × 3 widths、VDC-001～005、Web/API SHA 一致及 production fixture 0。既有 staging candidate 與部分 release evidence 不能替代這項 F11 驗收。

參考：[Issue #1433](https://github.com/alfloop-dev/odayplus/issues/1433)

---

## 9. Dev Release 與部署證據

### 9.1 12/13 Dev workflow

Workflow：
[Runtime Release #49118295068](https://github.com/alfloop-dev/odayplus/actions/runs/49118295068)

- Target SHA：`b196c992f88345a2f6a80217486d69b0be8dc7eb`
- Workflow：`Runtime Release dev auto`
- 最後讀取狀態：`completed / success`
- Build once / immutable artifact handoff：success
- Verify standing dev authority and exact built manifest：success
- Deploy admitted artifact by immutable digest：success
- Production watch / ephemeral staging cleanup：skipped

這證明指定 dev release workflow 成功完成。它不代表：
- `full` profile 的正式模型已就緒。
- 六組業務旅程通過。
- 外部來源已啟用。
- 正式 production GO。
- 完整產品 UAT 已完成。

### 9.2 Release profile 區分

目前文件已定義：
- `full`：模型就緒的完整產品 profile。
- `dev-admin`：Dev 管理與開發驗證 profile。
- `core-ops`：可先發布核心營運能力，但模型缺失必須如實拒絕。

Core-ops 的設計決策不代表 production GO，也不取代 Gate 3 Model and Solver Gate。缺模型時必須清楚顯示未就緒，不得用模擬模型或 surrogate marker 假裝正式模型已發布。

參考：[Core Ops Release Profile](../design/ODP_CORE_OPS_RELEASE_PROFILE.md)

---

## 10. 目前主要阻塞與風險

| ID | 問題 | 類型 | 影響 | 建議處理 |
|---|---|---|---|---|
| G-01 | ODay Data Platform dev 最新證據停在 10/21 | Repo / delivery | 無法證明 EMGI 最新設計與產品 dev 對齊 | 先同步盤點 data-platform branch、PR、CI 與 deployment |
| G-02 | 獨立 Collector Host 未有 ODay 部署證據 | Architecture / infra | 外部採集鏈缺一個獨立執行面 | 設計、部署與 Pull bundle E2E |
| G-03 | 八域資料來源成熟度不一致 | Data | SiteScore / HeatZone feature coverage 不足 | 逐來源完成 adapter、live capture、raw readback、normalization、retention |
| G-04 | Google Places 等來源有特殊授權限制 | Legal / data governance | 不當保存可能違反核准條件 | 按來源實作 retention / cache / response restrictions |
| G-05 | Forecast 24 週資料不足 | Simulation / ML | 24-week model path 無法驗證 | 擴充合理歷史或調整 horizon，不可硬造真實標記 |
| G-06 | SiteScore 360 店 Dev seed 尚未證明接回 | Data / ML | 模型與資料版本無法完整對齊 | PR #1900 dependency、billing、Dev backfill/readback |
| G-07 | 六組旅程歷史收據有失敗與缺件 | Product E2E | 不能宣稱業務流程完成 | 重新跑 SIMULATED 六旅程，補 durable readback / audit |
| G-08 | 部分模型尚未完成 registry promotion | ML governance | 模型不可宣稱正式可用 | training → validation → registry → promotion → rollback |
| G-09 | Package 10 remote visual acceptance 未完成 | UX / UAT | 營運角色的正式 UI 驗收不足 | 依 Issue #1433 完成 F11 |
| G-10 | 模組間資料語意與 feature lineage 尚需統一 | Data architecture | 模型輸入、財務與決策結果可能無法追溯 | 統一 snapshot、feature version、business time 與 lineage |
| G-11 | 外部來源啟用與排程不可分裂 | Governance | 重複抓取、超出授權或無法停用 | EMGI 保持唯一 control plane，Collector 只執行授權 job |
| G-12 | 模型 action-outcome log 尚未完整 | ML / causal | RL / bandit 缺少可靠干預資料 | 儲存 action、exposure、control、outcome 與 confounders |

---

## 11. 下一階段執行計畫

本計畫是建議的 task breakdown，**不是已經建立或派工的 GitHub issue**。建立任務前應先讀 canonical task registry、既有 PR、owned_paths、依賴與現有 task，避免重複派工。

### P0-A：統一 SIMULATED 資料閉環

交付：
1. 統一模擬資料 generator、seed、as-of、schema 與 version。
2. Forecast 24 週資料與 segment coverage。
3. SiteScore 360 店 seed 接回 Dev，讀回 opening authority 與 lineage。
4. 建立設備、停機、促銷、施工、競店、租約等事件情境。
5. 零營收、無觀測、缺資料、交易失敗等狀態分離。
6. Forecast / SiteScore / HeatZone / Site Economics / NetPlan 使用可追溯的共同資料版本。

驗收：
- 可 deterministic rerun。
- tenant/store/transaction identity 不重複。
- raw/canonical/lineage 數量一致。
- model-ready dataset 有資料品質與 point-in-time checks。
- 每個模型訓練結果綁定 dataset snapshot。
- 不宣稱模擬資料等於真實資料。

### P0-B：獨立 Collector Host

交付：
1. 決定主機與網路隔離設計。
2. Containerized HTTP / Browser worker。
3. EMGI policy-bound job dispatch。
4. source adapter、quota、rate limit、retry、circuit breaker。
5. raw bytes、snapshot、manifest、checksum、correlation ID。
6. HTTPS authenticated bundle delivery。
7. Secret isolation、credential rotation、audit。
8. 來源停止／撤銷／lease 過期時 fail closed。

驗收：
- 不持有產品資料庫憑證。
- 不可自行啟用未核准來源。
- 不可繞過 EMGI policy。
- 可重跑、可驗證、可去重。
- bundle bytes 與 manifest digest 一致。
- 來源停止後不再進行新的採集。

### P0-C：EMGI Intake 與 Data Product Publisher

交付：
1. Bundle intake API / worker。
2. source approval、lease、manifest 驗證。
3. Raw retention、Canonical normalization、quarantine。
4. PostGIS / BigQuery / object storage。
5. 資料品質、freshness、lineage、coverage。
6. versioned data product / consumer contract。
7. ODay Plus read facade / client integration。

驗收：
- 至少三類來源實際完成 capture → raw readback → normalization → retention → publication。
- Google Places 僅保存核准允許的資料。
- 每個資料產品可回溯來源、時間、版本及授權。
- consumer 不可直接呼叫 provider 或繞過 data platform。

### P0-D：六組 SIMULATED 業務 E2E

交付：
1. 七個非 platform-admin 模擬角色的正確 provenance。
2. 六條業務流程逐一重跑。
3. POST → durable GET → Audit event readback。
4. 跨 tenant / role isolation。
5. browser UI actions 與必要路由視覺證據。
6. sealed receipt 與獨立 reviewer。

驗收：
- 六旅程逐一有完整結果。
- 不得用原始歷史收據的樂觀 summary 取代逐項證據。
- 不得將 offline regression 當成 SIMULATED E2E。
- 不得將 SIMULATED E2E 當成 live / production acceptance。

### P1：AI / OR 品質提升

- Forecast baseline / enhance、cohort、root cause、prediction interval。
- HeatZone attractiveness 與 absorption。
- SiteScore 暖機期、店型與環境特徵校準。
- Site Economics 標準店 DCF。
- AVM depreciation / calibration / rollback。
- NetPlan multiperiod CP-SAT。
- PriceOps / AdLift 的 action-outcome 與 causal evaluation。
- InterventionOps 的效果成熟期與回填。

### P2：完整產品與正式環境驗收

- 正式來源啟用與 live capture。
- 完整模型 registry / production alias / lineage。
- 非平台管理員角色 UAT。
- Package 10 F11 remote visual acceptance。
- 六組正式業務驗收。
- Production admission、監控、備份、還原、rollback 與具名 GO。

---

## 12. 建議 Task Backlog（待 canonical registry 去重後建立）

**以下是 12/13 的歷史提案，不能再直接照表重開任務。** 目前已有任務／PR的接回、新增缺口及具體檔案、實作、依賴與驗收，以 [12/15 工作卡與去重表](ODAY_PLUS_EXECUTION_BACKLOG_2026-12-15/README.md) 為準；本文件不作第二套 dispatcher 或現役台帳。

| Proposed Task | Scope | Repo | Priority | Dependency |
|---|---|---|---|---|
| ODP-SIM-DATA-UNIFIED-001 | 統一模擬資料 generator 與 lineage | odayplus | P0 | 現有 seed / backfill |
| ODP-SIM-FORECAST-COMPLETE-001 | Forecast horizon、零營收日與 segment 補齊 | odayplus | P0 | SIM-DATA |
| ODP-SIM-SITESCORE-SEED-001 | 360 店 seed Dev backfill / registry readback | odayplus | P0 | PR #1900 / billing |
| ODP-COLLECTOR-HOST-001 | 獨立採集主機與隔離部署 | oday-data-platform | P0 | EMGI boundary |
| ODP-COLLECTOR-BUNDLE-001 | Pull-only bundle / manifest / integrity | oday-data-platform | P0 | COLLECTOR-HOST |
| ODP-EMGI-INTAKE-001 | Bundle intake / raw / canonical / quarantine | oday-data-platform | P0 | COLLECTOR-BUNDLE |
| ODP-EMGI-PUBLISH-001 | Data Product Publisher / consumer client | both | P0 | EMGI-INTAKE |
| ODP-BUSINESS-SIM-E2E-001 | 六組 SIMULATED 業務旅程重跑與驗收 | odayplus | P0 | #1922 / #1926 |
| ODP-AI-MODEL-VALIDATION-001 | 模型訓練、回測、校準與 registry evidence | odayplus | P1 | SIM-DATA |
| ODP-NETPLAN-MULTIPERIOD-001 | 跨期最佳化與約束驗收 | odayplus | P1 | NetPlan current contracts |

### 派工前必做

- 查 canonical `ai-status.json` / task registry。
- 查 open / merged PR，確認有無既有 task 覆蓋。
- 依 Repository 邊界分配 owner。
- 明確宣告 owned_paths，包含必要測試與 generated inventory。
- 建立 depends_on，避免共用檔案並行衝突。
- 不繞過 `task_finalize.sh`、task-review-gate、required CI 或獨立 reviewer。
- 不將本盤點文件的建議 task 名稱視為已建立的 canonical task。

---

## 13. 驗收總表

| 閉環 | 必要交付 | 最低驗收標準 | 目前判斷 |
|---|---|---|---|
| 模擬資料 | Generator、Raw/Canonical、Model-ready | deterministic、lineage、品質、point-in-time | 部分完成 |
| 模型 | Train、evaluate、registry、promotion | baseline comparison、segment metrics、calibration、rollback | 部分完成 |
| 外部採集 | Collector、source policy、bundle | 至少三類來源完成 live capture / checksum | 尚未證明 |
| EMGI | Intake、retention、normalization、publisher | raw readback、canonical、freshness、lineage | 部分完成 |
| 產品消費 | API/client、HeatZone/SiteScore/Listing | 使用正式 data product，不繞過 EMGI | 部分完成 |
| 業務流程 | 六組 SIMULATED E2E | 六旅程完整 durable readback / audit | 尚未完成 |
| UX / UAT | 角色化 UI、F11 | 具名營運角色、必要路由與視覺證據 | 尚未完成 |
| Release | immutable artifact、admission、rollback | 精確 SHA、環境與 profile 的完整 evidence | Dev workflow 已成功；完整產品驗收未完成 |

---

## 14. 明確不應做的事

1. 不要在 `odayplus` 舊 external_data frozen producer 路徑繼續擴充爬蟲。
2. 不要讓 Collector 與 EMGI 各自維護來源授權、排程或開關。
3. 不要把模擬資料、真實資料、公開來源資料及人工輸入資料混成無 provenance 的同一批資料。
4. 不要以資料筆數達標代替資料品質、時間完整性、point-in-time correctness。
5. 不要把離線測試、SIMULATED 測試、Dev 部署或歷史 probe 寫成 live / production 驗收。
6. 不要在缺少 action-outcome log、可信 simulator 與離線評估前，把 RL 當成近期主要交付。
7. 不要用 LLM 自行生成的敘述取代 CP-SAT 的約束、可行性與 objective evidence。
8. 不要用 dev-admin 帳號代替營運角色 UAT。
9. 不要為了通過 release gate 而填入 placeholder digest、假 snapshot 或偽造 audit event。
10. 不要在未經來源核准條件檢查前啟用 provider、保存原始資料或建立 cache。

---

## 15. 本次盤點引用的主要證據

### ODay Plus

- [Execution Baseline](../architecture/ODAY_PLUS_EXECUTION_BASELINE.md)
- [Legacy External Data Disposition](../design/emgi/v0.4.1/LEGACY_EXTERNAL_DATA_DISPOSITION.yaml)
- [Domain Gap Assessment](../architecture/external-source-ingestion/DOMAIN_GAP_ASSESSMENT.md)
- [External Source Traceability](../architecture/external-source-ingestion/TRACEABILITY.md)
- [External Source Task Dedup](../architecture/external-source-ingestion/TASK_DEDUP_REPORT.md)
- [Source Approval Issue #1418](https://github.com/alfloop-dev/odayplus/issues/1418)
- [SIMULATED Forecast Readback](runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/simulated_history_readback.json)
- [Business Journey PR #1891](https://github.com/alfloop-dev/odayplus/pull/1891)
- [Offline Journey Regression PR #1922](https://github.com/alfloop-dev/odayplus/pull/1922)
- [SIMULATED Assumptions PR #1926](https://github.com/alfloop-dev/odayplus/pull/1926)
- [SiteScore Seed PR #1899](https://github.com/alfloop-dev/odayplus/pull/1899)
- [Core Ops Release Profile](../design/ODP_CORE_OPS_RELEASE_PROFILE.md)
- [Remote Visual Acceptance Issue #1433](https://github.com/alfloop-dev/odayplus/issues/1433)
- [Dev Runtime Release #49118295068](https://github.com/alfloop-dev/odayplus/actions/runs/49118295068)

### ODay Data Platform

- [Repository](https://github.com/alfloop-dev/oday-data-platform)
- [EMGI masked release snapshot PR #63](https://github.com/alfloop-dev/oday-data-platform/pull/63)
- [External source update policy](https://github.com/alfloop-dev/oday-data-platform/blob/dev/docs/runbooks/external-source-update-policy.md)

---

## 16. 結論

ODay Plus 已經有相當完整的產品工程基礎，下一階段的重點應從「增加模組」轉為「補齊資料、模型與業務流程的端到端閉環」。

優先順序為：

1. 統一並補齊 SIMULATED 營業資料，讓模型可重跑、可比較、可回測。
2. 建立獨立 Collector Host，並讓 EMGI 保持唯一來源控制面。
3. 完成 Collector → EMGI → Data Product → ODay Plus 的真實資料交付鏈。
4. 重新執行六組 SIMULATED 業務旅程，補齊持久化與稽核證據。
5. 完成模型品質、NetPlan 多期約束及正式 UAT。

本文件作為 2026-12-13 的盤點基準。後續每次更新應保留前版基準 SHA、變更項目、證據連結與狀態差異，不得只改百分比或將缺少證據的項目改標為完成。
