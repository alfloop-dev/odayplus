# ODay Plus：未完成工作、單一入口與程式清理交付

更新：**2026-12-20（Asia/Taipei）**；原清理交付日 2026-12-15。本文件接續 [12/13 完整盤點](../ODAY_PLUS_COMPREHENSIVE_PROJECT_STATUS_AUDIT_2026-12-13.md)，把差距轉為開發單位可承接的工作卡，並保留 12/15 原候選的實際刪碼紀錄。

**既定目標：營業資料先用模擬資料；外部資料真實取得，由另一處的獨立 Collector 主機執行；產品沿同一資料平台契約消費。** 真實營業資料、真實租約與商用準確率校準屬 W26 後續工作，不能拿來卡住本階段工程。SIMULATED 描述資料來源，並不禁止用真正部署、資料庫、模型訓練與 API 來驗證流程。


> **12/20 交付更新：** 原報告、36卡與清理已隨 #1963 於12/17合併到dev。#1931多期NetPlan、#1982/#1985角色驗證及#1995 inventory已合併；360店開店資料有實際Dev讀回。六旅程完整驗收、三個模型成熟資料、外部Collector與正式發布仍待完成。最新交辦依據見 [progress-review-2026-12-20.md](progress-review-2026-12-20.md)。

**本次更新範圍：** W03、W14、W18、W20、W21、W22、W23、W25、W27、W29、W34、W35、W36。其他工作卡保留12/16查核日期，不冒稱本次重跑全專案；原16來源與5能力驗收保持。原驗收條件逐項保留，Tier 1／Tier 2適用邊界由12/20政策及原任務明標層級決定。


本輪將 W14 的成熟度/粒度工程修補與 W20 的品質/模型證據綁定列為 P0；真實暖機曲線與營運準確率仍是後續校準，不擋本階段模擬工程。優先級是交接建議，沒有改原生任務登記。

## 1. 閱讀與派工方式

- W01～W36 是本文件閱讀編號，**不是另一套任務系統，也未在本輪自動派工**。[work-items.json](work-items.json) 與本文件工作卡內容一致，供交接/轉入現有任務時使用。
- 有 canonical task ID 的工作接回原卡與原 PR；已合併部分只驗證/消費，不能重開同名實作。ID 未填的工作先與現行 supervisor 的真實 task registry、原 module owner 去重，再登記精確的剩餘切片。
- repo 根目錄 `ai-status.json` 仍為 project=pantheon、2026-08-04 的歷史副本；**不能拿它覆蓋現在 ODay 的任務狀態**。本輪任務存在/PR狀態依 GitHub 當次讀回，詳細狀態須再查現役 status root。
- 責任角色是工程分工，沒有替開發單位憑空指定某個人。`owned_paths` 是建議精確範圍；跨共享檔案由既有 owner 序列整合，不能依此擴權改其他卡的候選分支。
- 可以先開發/驗證不依賴遠端環境的部分；依賴決定整合與驗收順序，不能以等待外部主機為由停掉全部可做的本地工程。
- 完成定義分為：程式接線、相關回歸、實際資料/持久化讀回、指定環境驗收。每卡最後一項未完成就明列，不能以測試數、metadata或有檔案取代整合。

### 1.1 原始清理查核基準（保留歷史）

| Repository | 固定基準 | 本輪查核範圍 |
|---|---|---|
| ODay Plus | [`33a04ad810d3`](https://github.com/alfloop-dev/odayplus/tree/33a04ad810d378e46829439f298e2305e70a0de0) | 完整 5,743 tracked files；重點追 API/UI/worker/CLI/註冊/配置、相關測試及後續 PR |
| ODay Data Platform | [`e6a4c59ec83d`](https://github.com/alfloop-dev/oday-data-platform/tree/e6a4c59ec83d6bf840a4021768b8d27d29ae814d) | GitHub 全 tree 800 entries未截斷；source/kernel/product/policy/contracts/catalog 等相關檔案；未宣稱全檔執行 |
| 原盤點 | [#1927](https://github.com/alfloop-dev/odayplus/pull/1927) | 已於 12/14 00:19 台北合併；歷史12/13狀態保留，現在執行依本次更新 |

此基準後再合併的工作應先重查，不得拿這份快照否認後續進度。此次未操作正式資料、外部來源啟用、主機或部署。

12/16完整盤點基準保留為歷史；本次定向更新採dev@ee8c9d1bd7ce，DPF仍e6a4c59ec83d。每卡依自己的查核日期判讀；最新狀態與修正交辦見 [12/20報告](progress-review-2026-12-20.md)。後續合併／部署再按新SHA核對。

### 1.2 先修正舊報告容易誤導的地方

| 舊敘述/容易誤解處 | 這次確認後的執行依據 |
|---|---|
| 統一模擬資料尚無實作 | #1932/#1943 已合併；W01接現有 manifest，不能重造seed |
| #1900及12/11 billing仍擋SiteScore | #1900早已合併；billing為歷史記錄。本輪尚缺的是360店合格資料、真正訓練與指定環境讀回 |
| Data Platform停在10月/來源全是空殼 | #86在12/14合併了四張Collector任務。既有真取得/reader/OAuth仍有效；任務編目不等於主機已實作 |
| #1939後還需從零寫財務 | 已有財務基準修正；需產品整合與同版證據。AVM資產折舊與新店稅盾不同，不強共用計算器 |
| 四燈已有所以需求完整 | 目前四種嚴重度與畫面四槽，不等於四種業務維度；_LIGHT_SOURCES僅demand有producer，見W28 |
| FeatureFlags/Users/Release/附件/匯出都沒有 | 多項已有API與UI；未完的是具體內容、附件provider、正式接線與驗收，見W22/W29 |
| 看到兩個URL就刪一條 | list/detail、BFF/API、初評/重評與必要授權邊界不是同一份重複規則；逐條處置見§4 |
| 全六旅程BLOCKED代表這次真的跑過六條 | 舊缺件判斷與#1930缺manifest診斷不是實際業務重跑，見W21 |
| SIMULATED不能在live runtime執行 | 資料來源、執行環境、證據層級、驗收範圍四欄分開。外部缺件/未准入不改標模擬 |
| Collector不可自行cron只是建議 | 最新#86 manifest已明列EMGI唯一schedule/dispatch。Pantheon借鑑主機隔離及HTTPS pull，不再疊相同來源排程 |

## 2. 任務總表與交付順序

P0：目前工程閉環與入口缺口；P1：完整功能、品質與遷移收斂；P2：真實營運品質與正式商用驗收。優先級不會縮減最終範圍。

| 工作卡 | 優先級 | 內容 | 既有任務接回 |
|---|---|---|---|
| [W01](#w01) | P0 | 接回統一模擬資料版本，完成跨模組同批次對帳 | `ODP-SIM-DATA-UNIFIED-001` |
| [W02](#w02) | P0（已結案，餘一項待決定） | 四週期資料已交付；剩歷史中段訂單更正的處理方式待決定 | `ODP-SIM-FORECAST-COMPLETE-001` |
| [W03](#w03) | P0 | 完成 SiteScore 360 店資料回填、PIT 資格與 registry 讀回 | `ODP-PRODUCTION-MODEL-REGISTRY-001` |
| [W04](#w04) | P0 | 實作獨立 Collector 主機的單一 job 執行入口 | `DPF-COLLECTOR-RUNTIME-001` |
| [W05](#w05) | P0 | 提供有驗證與不可變內容的 HTTPS Pull bundle | `DPF-COLLECTOR-BUNDLE-001` |
| [W06](#w06) | P0 | 把 EMGI Pull bundle 接進既有 retention、normalizer 與隔離流程 | `DPF-COLLECTOR-INTAKE-001` |
| [W07](#w07) | P0 | 把五種 Data Product 從 metadata 變成可持久讀回的發布資料 | 原owner先去重；新切片未登記 |
| [W08](#w08) | P0 | 逐來源補齊真實採集、觀測範圍、更新與停止證據 | 原owner先去重；新切片未登記 |
| [W09](#w09) | P0 | 接通 ODay Plus 對已發布資料產品的實際 transport | 原owner先去重；新切片未登記 |
| [W10](#w10) | P0 | 收尾既有 EMGI consumer 驗證，讓上游缺件可診斷 | `ODP-EMGI-CONSUMER-READBACK-261213` |
| [W11](#w11) | P0 | 把地址搜尋與採用座標接回唯一找點流程 | 原owner先去重；新切片未登記 |
| [W12](#w12) | P1 | 讓 Listing Radar 顯示有來源的照片與物件更新歷程 | 原owner先去重；新切片未登記 |
| [W13](#w13) | P1 | 把 SiteScore v3、可行性與新店財務接回現有候選決策入口 | 原owner先去重；新切片未登記 |
| [W14](#w14) | P0 | 完成 SiteScore 暖機曲線及 HeatZone 吸收能力校準 | `ODP-SITE-HEAT-CALIBRATION-261213` |
| [W15](#w15) | P1 | 實作 Forecast 根因 Stage C 的可追溯證據，而非全部 unknown | 原owner先去重；新切片未登記 |
| [W16](#w16) | P1 | 讓相似店與對照店選擇納入事件及情境，避免只按營收配對 | 原owner先去重；新切片未登記 |
| [W17](#w17) | P0 | 完成財務假設到 Site Economics／AVM／NetPlan 的同版讀回 | `ODP-ECONOMICS-AVM-BASIS-261213` |
| [W18](#w18) | P0 | 完成 NetPlan 正式 CP-SAT 多期約束與決策讀回 | `ODP-NETPLAN-MULTIPERIOD-001` |
| [W19](#w19) | P0 | 接通調價／活動／干預到成熟效果與重試 | `ODP-ACTION-OUTCOME-261213` |
| [W20](#w20) | P0 | 完成真正模型訓練、回測、registry 與回滾的模擬資料閉環 | `ODP-AI-MODEL-VALIDATION-001` |
| [W21](#w21) | P0 | 真正跑通六組 SIMULATED 業務旅程並讀回每筆結果 | `ODP-BUSINESS-SIM-E2E-001` |
| [W22](#w22) | P1 | 驗收已存在的治理、通知、附件與正式視覺操作 | `ODP-P10-REMOTE-VISUAL-APPROVAL-001` |
| [W23](#w23) | P1 | 完成 Intake 遷移證據後退役被取代的 operator 寫入路徑 | 原owner先去重；新切片未登記 |
| [W24](#w24) | P1 | 退役 frozen external producer，保留必要舊 job 終態處理 | 原owner先去重；新切片未登記 |
| [W25](#w25) | P0 | 讓 SSR 與 BFF 共用同一服務身分規則 | 原owner先去重；新切片未登記 |
| [W26](#w26) | P2 | 後續接真實營運資料校準與正式 full 產品驗收 | 原owner先去重；新切片未登記 |
| [W27](#w27) | P0 | 移除無 caller 的舊元件、第二套前端狀態與廢 helper | 原owner先去重；新切片未登記 |
| [W28](#w28) | P0 | 補齊營收、費用單位量、客服主題、設備停機四個營運維度 | 原owner先去重；新切片未登記 |
| [W29](#w29) | P1 | 補齊可交付的預測、選址與估值報告及原始附件 | 原owner先去重；新切片未登記 |
| [W30](#w30) | P1 | 補齊 ServiceOps 來源事件與處置回填，釐清 AI 客服通路邊界 | 原owner先去重；新切片未登記 |
| [W31](#w31) | P1 | 校正 Forecast 轉折機率的語意與驗證方式 | 原owner先去重；新切片未登記 |
| [W32](#w32) | P0 | 完成 Collector→發布→ODay consumer 的跨主機端到端收據 | `DPF-COLLECTOR-PUBLISH-001` |
| [W33](#w33) | P1 | 將 Market Intelligence 併入同一展店工作區與上下文 | 原owner先去重；新切片未登記 |
| [W34](#w34) | P1 | 由 canonical 證據 owner 提供 Intake 新鮮度，UI 顯示同一判定 | 原owner先去重；新切片未登記 |
| [W35](#w35) | P1 | 以較新的 dev 候選完成 core-ops staging→production 收斂 | 與既有 staging/production admission 任務去重 |
| [W36](#w36) | P2 | 讓 main 僅跟隨已上線的 production SHA | 與既有 release/promote 任務去重 |

### 2.1 可以平行做與必須序列整合的工作

| 工作線 | 可先做 | 接線與驗收順序 |
|---|---|---|
| 模擬營業資料 | W01跨模組對帳；W02/#1960與W03/#1958已交付部分只驗證接回 | W28四維producer、W17財務、W19動作結果；再W13/W14/W20 |
| 外部資料 | W04/W05依序開發；W08各來源依原owner分工 | W06 intake、W07產品durable發布、W09實際transport，再W32整條讀回 |
| 消費端與畫面 | W10/#1929已合併驗證接回與W25身分整合；W34freshness規格 | W09須等W10同檔整合；W11採用座標、W12照片、W33統一展店工作區 |
| 決策與品質 | W17財務串接、W18已合併後的指定環境驗收；W19/#1959已合併，接API整合驗收 | W16必須接回W19再改同一incrementality；W31依W20同版資料 |
| 完整驗收 | W21沿既有runner準備角色與操作；W22現有功能逐項驗 | 功能逐項通過後接六旅程；W23/W24滿足切換證據才刪現用舊入口；W26最後 |
| 發布 | W35 可獨立進行候選確認與 core-ops release 準備；W36 可獨立修正既有 promotion 流程 | W36 首次 main 對齊使用現行 production SHA，不必等待 W35；但 fast-forward 前必須取得負責人明確同意 |

共享檔案重點：`data_platform_client.py/market_data_facade.py`（W09/W10）；`incrementality.py`（W16/W19）；`network_scoring.py`與score job owner（W13/W14）；`store_ops_materializer.py`與畫面（W28/W30）；runtime composition、schema/pin、publication writer各只由一位整合者負責。


發布工作線補充：W35 保留 candidate C／evidence dispatch E 的既有准入關係。W36 可先準備 workflow，但須確認預設分支實際載入才算啟用；祖先 rollback 不能同時滿足 SHA 相等與 fast-forward only，政策由原 owner 定案，未定案前不結案或自動 promotion。

## 3. 詳細工作卡（各卡標明最後查核日期）

<a id="w01"></a>

### W01｜接回統一模擬資料版本，完成跨模組同批次對帳

**優先級／責任：** P0／資料工程 / ML 整合。

**接回任務：** `ODP-SIM-DATA-UNIFIED-001`。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** 統一模擬資料契約已在 dev；#1960 補完相同來源/內容完整重投時保留觀測時鐘與 snapshot 冪等，#1958 補完 280→360 店 opening lineage。不可再列為沒有生成器或尚未有來源對帳。

**未完成內容與原因：** 尚未取得 Forecast、SiteScore/HeatZone、財務、決策共用同一批資料版本的完整產品讀回。10 店交易 cohort、360 店 opening-only cohort、每模型 3 列 registry 測試資料是三種不同分母；不能互相代替。

**證據層級：** 程式：已合併；隔離資料對帳有既有收據；執行環境：跨模組同批次正式環境讀回未證明；模型品質：未聲稱真實業績準確度；不是原生任務結案宣告。

**唯一入口與實作 owner：** simulated_history_readback.py 的既有生成/manifest 入口 → product_ops/data_platform/backfill.py → DataPlaneRunner → canonical/model-ready；不另建 seed service

**檔案範圍（含必要測試）：**

- [docs/evidence/runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/simulated_history_readback.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/docs/evidence/runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/simulated_history_readback.py)
- [product_ops/data_platform/backfill.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/product_ops/data_platform/backfill.py)
- [apps/data_platform](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/apps/data_platform)
- [models/model_ready/storage.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/models/model_ready/storage.py)
- [tests/integration/test_seed_snapshot_compatibility.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_seed_snapshot_compatibility.py)

**實作工作：**

1. 沿現有 sim-unified-v1/backfill 固定 seed、as_of、tenant/store/source、scenario event、dataset 版本及摘要。
2. 將同批營收、成本、停機、促銷/施工、租約資料送到各實際 caller，逐模組保存所讀 snapshot/model/assumption 版本與 entity 對照。
3. 以原批次重放，核對跨模組輸出可追到同一來源；只補缺失消費者與證據，不複製生成器。

**可驗收的完成條件：**

- 同 seed/version 重跑內容一致；每個實際模型/決策輸出可讀回其 dataset/assumption version。
- 10 店交易集、360 店 opening-only 集與合格模型列數分母分開報告，沒有把 360 店直接宣稱 360 個可訓練樣本。
- 錯租戶、未來事件、錯來源內容或版本不相容被現有 owner 拒絕；不把未知觀測補成零。
- 每個模型/決策輸出可追到同一批來源及正確 tenant/store。
- 未知觀測不補零；未來事件不被提前用於特徵。
- 三種資料集分母及排除原因分列。

**依賴：** 沿既有任務依賴與原 owner 接續。

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- uv run --frozen pytest -q tests/integration/test_seed_snapshot_compatibility.py tests/integration/test_store_opening_backfill.py

**收斂／刪除責任：** 保留原 seed/backfill 與統一 manifest；避免為 Forecast、SiteScore、財務各複製一個生成器。已合併內容只驗證，不能以本卡名義重寫。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/pull/1932)；[來源2](https://github.com/alfloop-dev/odayplus/pull/1943)；[來源3](https://github.com/alfloop-dev/odayplus/pull/1960#issuecomment-7722659611)；[來源4](https://github.com/alfloop-dev/odayplus/pull/1958#issuecomment-7735934902)；[來源5](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/docs/evidence/runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/simulated_history_readback.py)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w02"></a>

### W02｜完成 Forecast 4/8/12/24 週資料與零收入觀測語意

**優先級／責任：** P0／資料工程 / ForecastOps。

**接回任務：** `ODP-SIM-FORECAST-COMPLETE-001`。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** #1960 已合併；既有工作卡已記錄結案。53 項隔離 PostgreSQL 測試及兩組完整重投均有收據；3 店×240 日的 4/8/12/24 週列數為 493/409/325/73，冪等 18/18。

**未完成內容與原因：** 4/8/12/24 週與觀測語意交付不重開。另有已揭露的歷史中段訂單更正使整批 Forecast 載入被成熟度規則拒絕的處理範圍；最新 dev 沒看到此路徑的後續修改。這是更正策略/可用性缺口，不是 24 週資料又未完成。

**證據層級：** 程式：已合併且原卡工程範圍已結案；執行環境：隔離 PostgreSQL 已驗；此輪未重跑；模型品質：僅模擬資料工程證據；不是原生任務結案宣告。

**唯一入口與實作 owner：** DataPlaneRunner → ModelReadyViewInstaller → PostgresModelReadySource → expand_forecast_horizon_rows → 既有 Forecast 訓練入口

**檔案範圍（含必要測試）：**

- [product_ops/modeling/forecast_training.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/product_ops/modeling/forecast_training.py)
- [product_ops/modeling/sql/model_ready_views.sql](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/product_ops/modeling/sql/model_ready_views.sql)
- [models/model_ready/storage.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/models/model_ready/storage.py)
- [tests/integration/test_forecastops_train_runtime_contract.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_forecastops_train_runtime_contract.py)
- [tests/integration/test_model_ready_materialization.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_model_ready_materialization.py)
- [docs/evidence/runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/simulated_history_readback.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/docs/evidence/runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/simulated_history_readback.py)

**實作工作：**

1. 保留原結案與原始收據。
2. 由原 Forecast/data owner 決定更正時應排除受影響 origin、重算其 maturity，或明示整批拒絕；建立精確後續切片，沿 expand_forecast_horizon_rows 與既有來源時鐘規則修正。
3. 用相同內容重放、最新訂單更正、歷史中段更正比較影響範圍，保持 PIT 規則。

**可驗收的完成條件：**

- W21 能引用結案收據中的四週期合格列數與資料限制。
- 歷史中段訂單更正有明確決定；若修改程式，須有更正後仍能載入其餘合格資料的反例測試，且不放寬成熟度門檻。
- 同來源/內容完整重放仍冪等。
- 歷史更正的受影響樣本與排除理由可讀回，健康 origin 的處理符合已決定政策。
- 不以把所有 observation_time 推進或固定時鐘掩蓋更正問題。

**依賴：** W01

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- uv run --frozen pytest -q tests/integration/test_forecastops_train_runtime_contract.py tests/integration/test_model_ready_materialization.py

**收斂／刪除責任：** 沿用既有入口與共用規則；本卡完成時移除被取代的實作，保留必要的邊界檢查。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/pull/1960#issuecomment-7722659611)；[來源2](https://github.com/alfloop-dev/odayplus/pull/1941)；[來源3](https://github.com/alfloop-dev/odayplus/pull/1955)；[來源4](https://github.com/alfloop-dev/odayplus/pull/1960)；[來源5](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/product_ops/modeling/forecast_training.py)；[來源6](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/data_platform/store.py)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w03"></a>

### W03｜完成 SiteScore 360 店資料回填、PIT 資格與 registry 讀回

**優先級／責任：** P0／資料工程 / SiteScore。

**接回任務：** `ODP-PRODUCTION-MODEL-REGISTRY-001`。

**查核日期：** 2026-12-20（Asia/Taipei）；本卡限定更新，原條件與歷史保留。

**現況：** 開店日期與 lineage 已有新的指定 Dev 實際完成證據：12/20 opening run 50615566198 為 MODE=apply，processed=360、updated=360，360 店 opening dates/lineage 驗證通過。舊 PR #1899 已於 12/20 合併，但 target 是 seed-dev-data-backfill，不能當作進 dev；#1995 已合併到 dev，原 inventory 增加同 view_name/version 的總分母、FALSE/NULL 資格與缺標籤計數。

**未完成內容與原因：** 360 店開店權威資料完成不等於 360 店合格模型樣本。12/20 19:09 的遠端 state 查詢中 SiteScore/HeatZone/AVM aliases 均 None，health 回報三者 DATA_CONTRACT_NOT_MATURE；仍待用含 #1995 的指定產品版本重新讀 inventory，交代實際可訓練分母與排除原因，再按原母卡補訓練/artifact/registry/inference。這批 state 查詢使用 product 1e1a353a，不是目前 ee8c9d1。 政策第5層宣稱 shadow 可用 automated-validation-gate，實際 contracts.py:513–516 仍只允許 model-review-board/model-risk-owner，再於518–522驗release_type含shadow。#2001未修改此檔。

**證據層級：** SOURCE_AND_MERGE_METADATA_PLUS_EXISTING_REMOTE_APPLY_AND_READBACK_LOGS；不是原生任務結案或發布核准。

**唯一入口與實作 owner：** StoreOpeningBackfillEngine → model-ready geo SQL → register_dataset_snapshot → build_dataset_snapshot/validate_point_in_time → prepare/train → 原 MLflow/product registry

**檔案範圍（含必要測試）：**

- [product_ops/modeling/store_opening_backfill.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/product_ops/modeling/store_opening_backfill.py)
- [product_ops/modeling/sql/model_ready_views.sql](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/product_ops/modeling/sql/model_ready_views.sql)
- [models/model_ready/storage.py](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/models/model_ready/storage.py#L240-L302)
- [models/shared_ml](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/models/shared_ml)
- [tests/integration/test_store_opening_backfill.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_store_opening_backfill.py)
- [tests/integration/test_seed_snapshot_compatibility.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_seed_snapshot_compatibility.py)
- [tests/integration/test_model_ready_geo_views.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_model_ready_geo_views.py)
- [tests/integration/test_model_registry_artifacts.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_model_registry_artifacts.py)

**實作工作：**

1. 沿原 ODP-PRODUCTION-MODEL-REGISTRY-001 接回 360 店 apply/readback 收據，移除『Dev 開店資料尚未執行』的舊阻塞；不重新製作 seed 或重複寫入。
2. 沿 #1995 已合併的 inventory 入口，對指定資料版本讀回 total、eligible、ineligible FALSE、unknown NULL、eligible-unlabeled 及 train/validation/test 分母，核對加總與排除來源。
3. 只針對仍未成熟/不足的原 canonical/model-ready 資料補足既定模擬情境，之後接原訓練/registry 流程；保持 opening-only 與合格訓練列的不同分母。
4. 核對已採用分級政策與目前共用approval owner，沿該入口補適用Tier1 shadow行為或更正政策宣稱；不得旁建validator。
5. 必須保留model/version/requested_by/time等既有綁定；CANARY/FULL保留獨立批准與rollback，不用文件標示繞過實際拒絕。

**驗收適用邊界：** 依12/20已合併分級政策：資料來源SIMULATED/LIVE與驗收Tier分開。未明標層級的舊任務仍預設Tier 2；原owner依既有流程標記Tier 1並交verify_automated收據後，可採AI多角色、API/DB及瀏覽器技術驗收，無須Human/Ops逐項簽核。本文件不更改任務Tier、來源批准或正式環境授權。Tier 2 Production cutover／GO、CANARY/FULL與憑證等仍依具名批准。

**可驗收的完成條件：**

- 360 開店對帳、訓練合格樣本與真正訓練結果各有獨立分母與收據。
- 錯租戶、錯版、同數量錯店、future leakage、artifact tamper 都不能被當成功；原型 registry 測試不冒稱品質。
- 模型與 UI 所用 snapshot 能對回同一來源及版本；若缺環境寫出實際缺項而非引用舊 billing。
- 360 店 opening-only、合格模型列數和真正 training run 分列。
- dataset/model/artifact hashes、來源查詢、模型版本及實際 inference 一致。
- 既有回填、PIT 與來源拒絕邊界保留。
- 360 店開店日期與 lineage 引用實際 run 50615566198，不能把此收據替代全模型訓練。
- inventory 以同一 view_name/version 回傳分母及排除原因；產品 SHA、seed workflow SHA、實際遠端讀回時間分列。
- SiteScore/HeatZone/AVM 的可用模型、artifact、alias、inference 另有實際收據，不以 ACTION=state 的 success 當成 train 完成。
- 分級政策與既有 model-ready require_approval_document / 原模型發布owner行為一致，適用及拒絕情境可驗；未完成實作不因政策文件宣稱而認列已交付。

**依賴：** W01

**驗證入口（交辦要求，本輪沒有執行產品測試）：**

- uv run --frozen pytest -q tests/integration/test_seed_snapshot_compatibility.py tests/integration/test_store_opening_backfill.py tests/integration/test_model_registry_artifacts.py
- uv run --frozen pytest -q tests/data/test_pit_snapshot.py tests/integration/test_model_ready_geo_views.py

**收斂／刪除責任：** 沿用既有入口與共用規則；本卡完成時移除被取代的實作，保留必要的邊界檢查。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/pull/1958)；[來源2](https://github.com/alfloop-dev/odayplus/pull/1899)；[來源3](https://github.com/alfloop-dev/odayplus/pull/1900)；[來源4](https://github.com/alfloop-dev/odayplus/pull/1958#issuecomment-7735934902)；[來源5](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_model_registry_artifacts.py)；[來源6](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/product_ops/modeling/store_opening_backfill.py)；[來源7](https://github.com/alfloop-dev/odayplus/pull/1995)；[來源8](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/models/model_ready/storage.py#L240-L302)；[來源9](https://github.com/alfloop-dev/odayplus/actions/runs/50615566198/job/156181455238)；[來源10](https://github.com/alfloop-dev/odayplus/actions/runs/50617166281/job/156186450172)；[來源11](https://github.com/alfloop-dev/odayplus/actions/runs/50617170261/job/156186460519)；[來源12](https://github.com/alfloop-dev/odayplus/actions/runs/50617172978/job/156186469136)；[來源13](https://github.com/alfloop-dev/odayplus/actions/runs/50617366007/job/156187076919)；[來源14](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/docs/evidence/runtime/ODP-CORE-OPS-PROD-READINESS-PACK-001/tiered-acceptance-policy.md)；[來源15](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/models/model_ready/contracts.py#L469-L530)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態


**12/20 政策落地切片：**

- W20-TIER1-SHADOW-CONTRACT：政策第5層宣稱 shadow 可用 automated-validation-gate，實際 contracts.py:513–516 仍只允許 model-review-board/model-risk-owner，再於518–522驗release_type含shadow。#2001未修改此檔。 原owner：既有 model-ready require_approval_document / 原模型發布owner。

<a id="w04"></a>

### W04｜實作獨立 Collector 主機的單一 job 執行入口

**優先級／責任：** P0／Data Platform / Collector runtime。

**接回任務：** `DPF-COLLECTOR-RUNTIME-001`。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** DPF dev 未前進；完整 800 項 tree 沒有 external/collector/runtime、deploy/collector、相關 schema/test。#86 仍只編目；獨立主機 runtime 與部署證據未交付。

**未完成內容與原因：** GKE Dagster daemon 不是另一處的轉接主機；BrowserEvidencePlugin 只接收 rendered capture，並不啟動瀏覽器。#86 僅建立四卡，沒有 runtime。

**證據層級：** CATALOG_ONLY_NO_IMPLEMENTATION_IN_COMPLETE_TREE；不是原生任務結案宣告。

**唯一入口與實作 owner：** EMGI 原 registry/policy/source_schedules → 授權 job → Collector runner；重用 LiveAcquisitionKernel 與原 source parser

**檔案範圍（含必要測試）：**

- `oday-data-platform:src/oday_data_platform/external/collector/runtime/`（待交付範圍；依原卡定義，不代表檔案已存在）。
- `oday-data-platform:deploy/collector/`（待交付範圍；依原卡定義，不代表檔案已存在）。
- `oday-data-platform:contracts/emgi/collector-policy-job.schema.json`（待交付範圍；依原卡定義，不代表檔案已存在）。
- `oday-data-platform:tests/collector/test_runtime.py`（待交付範圍；依原卡定義，不代表檔案已存在）。
- `oday-data-platform:docs/runbooks/emgi-collector-runtime.md`（待交付範圍；依原卡定義，不代表檔案已存在）。

**唯讀重用入口（不擴張本卡寫入範圍）：**

- `src/oday_data_platform/external/acquisition/kernel.py` → LiveAcquisitionKernel.fetch_live_evidence。
- `scripts/capture_public_source_evidence.py` → SOURCE_LANES。

**實作工作：**

1. 沿原 manifest 的 job 契約綁 source/dataset/policy/scope/image/expiry/job/correlation/lease、額度與停止狀態，不另造來源 registry。
2. 建立一個容器執行器，由已授權 channel 使用 HTTP 或 browser；限定請求量、時間、輸出大小、重試與中止。
3. 既有 EMGI schedule/dispatch 是唯一決策來源；Collector 不另外啟動相同來源的 cron 或來源開關。
4. 提供可審查部署設定、健康檢查、憑證範圍與輪替/復原步驟，落在與主系統分離的主機；產品資料庫憑證不下放。
5. 普通來源重用現有 acquisition；Google Places 用已核准的 no-raw 單筆驗證路徑，TGOS 僅地址新增/異動觸發。

**可驗收的完成條件：**

- 同 job 重送不重抓；合法 HTTP/browser 工作能產出來源/時間/hash；停用、過期、撤銷及重試均不發新來源請求。
- 實際主機/映像/程式版本與工作收據可讀，和本機模擬測試分開；部署前置的缺項逐項指出。
- 主機只執行 job，不持產品 DB/retention writer 權限、不直接回寫產品。

**依賴：** 沿既有任務依賴與原 owner 接續。

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- 在 data-platform：uv run pytest tests/collector/test_runtime.py tests/external/test_live_acquisition_kernel.py -q（前者為原卡待新增測試）

**收斂／刪除責任：** 原依賴 DPF-PLATFORM-FOUNDATION-001、DPF-KRN-DATASET/SCOPE/OBS/MANIFEST-001 先讀回結案。只新建執行邊界，不複製 parser、排程、policy 或產品保存流程。 Collector 可寫範圍以 DPF 原卡 owned_paths 為準；既有 acquisition、retention、source、product entrypoints 是唯讀重用，修改須回原 owner，不能把引用路徑當作本卡寫入權限。

**已讀依據：** [來源1](https://github.com/alfloop-dev/oday-data-platform/pull/86)；[來源2](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/docs/design/emgi/v0.4.1/tasks/manifest.json)；[來源3](https://api.github.com/repos/alfloop-dev/oday-data-platform/git/trees/e6a4c59ec83d6bf840a4021768b8d27d29ae814d?recursive=1)；[來源4](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/docs/design/emgi/v0.4.1/tasks/definitions/platform-integration.json)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w05"></a>

### W05｜提供有驗證與不可變內容的 HTTPS Pull bundle

**優先級／責任：** P0／Data Platform / Collector bundle。

**接回任務：** `DPF-COLLECTOR-BUNDLE-001`。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** 完整 tree 無 collector/bundle、pull-bundle schema/test；既有 CaptureReceipt/seal 可沿用，跨主機 authenticated HTTPS pull 未實作。

**未完成內容與原因：** 已有 retained import/hash 契約可重用，仍缺跨主機交付。不能把檔案 hash 當成讀取身分驗證，也不能先寫第二個 manifest 格式。

**證據層級：** CATALOG_ONLY_NO_IMPLEMENTATION_IN_COMPLETE_TREE；不是原生任務結案宣告。

**唯一入口與實作 owner：** Collector capture → 原 CaptureReceipt/compute_bundle_seal → 唯讀 HTTPS bundle；EMGI 主動讀取

**檔案範圍（含必要測試）：**

- `oday-data-platform:src/oday_data_platform/external/collector/bundle/`（待交付範圍；依原卡定義，不代表檔案已存在）。
- `oday-data-platform:contracts/emgi/collector-pull-bundle.schema.json`（待交付範圍；依原卡定義，不代表檔案已存在）。
- `oday-data-platform:tests/collector/test_bundle.py`（待交付範圍；依原卡定義，不代表檔案已存在）。

**唯讀重用入口（不擴張本卡寫入範圍）：**

- `src/oday_data_platform/external/acquisition/retained_import.py` → CaptureReceipt。
- `src/oday_data_platform/external/acquisition/retained_import.py` → compute_bundle_seal。

**實作工作：**

1. 封裝來源允許保存的 bytes 與 manifest，綁原 job、source/dataset/policy、snapshot、parser/schema、observed/fetched time、大小/hash 及保存分類。
2. 實作只讀 HTTPS 與實際 consumer 身分驗證；主系統主動 pull，沒有 Collector → 產品資料庫 callback。
3. 同 identity 重讀保持同內容，續取仍檢查有效期/撤銷；同 id 不同 hash 要失敗。
4. 限制包大小/檔案路徑/有效期；Google 原始回應、secret、禁止保存欄位不能進 bundle、log 或 cache。

**可驗收的完成條件：**

- 已授權讀取 exact bytes 與 digest 一致；未授權、過期、撤銷、錯 job 或變動內容均拒絕。
- 重啟、重讀與中斷續取的 immutable identity 不變；具體主機 HTTPS 收據和離線測試分開。

**依賴：** W04

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- 在 data-platform：uv run pytest tests/collector/test_bundle.py -q（待新增）

**收斂／刪除責任：** 沿用既有入口與共用規則；本卡完成時移除被取代的實作，保留必要的邊界檢查。 Collector 可寫範圍以 DPF 原卡 owned_paths 為準；既有 acquisition、retention、source、product entrypoints 是唯讀重用，修改須回原 owner，不能把引用路徑當作本卡寫入權限。

**已讀依據：** [來源1](https://github.com/alfloop-dev/oday-data-platform/pull/86)；[來源2](https://api.github.com/repos/alfloop-dev/oday-data-platform/git/trees/e6a4c59ec83d6bf840a4021768b8d27d29ae814d?recursive=1)；[來源3](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/docs/design/emgi/v0.4.1/tasks/definitions/platform-integration.json)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w06"></a>

### W06｜把 EMGI Pull bundle 接進既有 retention、normalizer 與隔離流程

**優先級／責任：** P0／Data Platform / Intake。

**接回任務：** `DPF-COLLECTOR-INTAKE-001`。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** 完整 tree 無 collector/intake、validated-intake schema/test；尚缺 pull/origin驗證/隔離/durable去重收據接回原 retention owner。

**未完成內容與原因：** 現有 CLI 可接 sealed retained import；新缺口是安全拉取、授權與包一致性核對、durable 去重收據，不是重建 raw store/parser。

**證據層級：** CATALOG_ONLY_NO_IMPLEMENTATION_IN_COMPLETE_TREE；不是原生任務結案宣告。

**唯一入口與實作 owner：** Collector pull adapter → load_retained_import_bundle_with_seal/compose_full_retained_import → capture_and_retain_emgi_raw / 原 normalizer與retention

**檔案範圍（含必要測試）：**

- `oday-data-platform:src/oday_data_platform/external/collector/intake/`（待交付範圍；依原卡定義，不代表檔案已存在）。
- `oday-data-platform:contracts/emgi/collector-validated-intake.schema.json`（待交付範圍；依原卡定義，不代表檔案已存在）。
- `oday-data-platform:tests/collector/test_intake.py`（待交付範圍；依原卡定義，不代表檔案已存在）。

**唯讀重用入口（不擴張本卡寫入範圍）：**

- `src/oday_data_platform/external/acquisition/retained_import.py` → load_retained_import_bundle_with_seal。
- `src/oday_data_platform/external/acquisition/retained_import.py` → compose_full_retained_import。
- `scripts/capture_and_retain_emgi_raw.py` → --bundle-path。
- `scripts/retain_emgi_raw_snapshots.py` → governed retention entrypoint。

**實作工作：**

1. 拉取後由原 policy 核對來源身分、scope/lease、bytes/length/hash、schema/time/classification 與目前使用權。
2. 僅合法包送現有 normalizer/retention；normalizer 缺口交原 DPF-SRC owner，intake 不重新抓 provider。
3. 保存 durable replay receipt 綁 job/source/snapshot/hash；程序中斷、部分成功或重試不能提前 publication。
4. 隔離只保留來源允許證據，禁止 raw 不能因 quarantine 名義落地；讀回 raw URI/version、canonical counts/hash 及原始失敗原因。

**可驗收的完成條件：**

- 另一個 process 在重啟後讀到同一 retained result；相同 replay 不重抓、不重建 canonical。
- 缺頁、壞包、過期、授權撤銷等無法進已發布產品；intake 本身零 provider 請求。
- source → raw → canonical → retention 全部數量、hash、scope、時間可追溯。

**依賴：** W05

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- 在 data-platform：uv run pytest tests/collector/test_intake.py tests/external/test_acquisition_retained_import.py tests/deploy/test_capture_retention_runner.py tests/deploy/test_raw_classification_enforcement.py -q（collector 測試待新增）

**收斂／刪除責任：** 沿原 DPF-KRN-SCHEMA-001、DPF-MIGRATION-ASSEMBLY-001 的組裝/retention。不要另建第二個 parser 或資料庫 writer。 Collector 可寫範圍以 DPF 原卡 owned_paths 為準；既有 acquisition、retention、source、product entrypoints 是唯讀重用，修改須回原 owner，不能把引用路徑當作本卡寫入權限。

**已讀依據：** [來源1](https://github.com/alfloop-dev/oday-data-platform/pull/86)；[來源2](https://api.github.com/repos/alfloop-dev/oday-data-platform/git/trees/e6a4c59ec83d6bf840a4021768b8d27d29ae814d?recursive=1)；[來源3](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/docs/design/emgi/v0.4.1/tasks/definitions/platform-integration.json)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w07"></a>

### W07｜把五種 Data Product 從 metadata 變成可持久讀回的發布資料

**優先級／責任：** P0／Data Platform / 五個原 Data Product owners。

**接回任務：** `DPF-DP-COVERAGE-001`、`DPF-DP-MARKET-CELL-001`、`DPF-DP-CATCHMENT-001`、`DPF-DP-SITE-CONTEXT-001`、`DPF-DP-ACQUISITION-001`。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** 四個 coverage/market_cells/catchments/acquisition published assets 仍只返回 metadata；SiteContext 有實際組裝與 backing-hash 校驗，但固定信義區/2026-08且函式最終只返回 metadata。未證明跨process durable document readback；#63仍open舊候選0484f7b。

**未完成內容與原因：** Coverage/MarketCell/Catchment/Acquisition 目前只返回 MaterializeResult metadata；SiteContext 雖已有真 component 組裝/驗 hash，仍固定信義區/2026-08，且沒有另一個 process 可查的 durable document。

**證據層級：** STATIC_CODE_AND_REPO_TREE_NO_NEW_RUNTIME；不是原生任務結案宣告。

**唯一入口與實作 owner：** 原 defs/products/* 與各 domain builder → 單一原 publication/persistence owner → pinned XR contract → consumer

**檔案範圍（含必要測試）：**

- [oday-data-platform:src/oday_data_platform/defs/products/coverage.py](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/src/oday_data_platform/defs/products/coverage.py)
- [oday-data-platform:src/oday_data_platform/defs/products/market_cells.py](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/src/oday_data_platform/defs/products/market_cells.py)
- [oday-data-platform:src/oday_data_platform/defs/products/catchments.py](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/src/oday_data_platform/defs/products/catchments.py)
- [oday-data-platform:src/oday_data_platform/defs/products/site_context.py](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/src/oday_data_platform/defs/products/site_context.py)
- [oday-data-platform:src/oday_data_platform/defs/products/acquisition.py](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/src/oday_data_platform/defs/products/acquisition.py)
- [oday-data-platform:tests/products/](https://github.com/alfloop-dev/oday-data-platform/tree/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/tests/products)

**實作工作：**

1. Coverage owner：把 completeness/freshness/scope/time 實際資料變成 CoverageSurface/DataGap，區分 partial/missing/empty/stale。
2. Market Cell owner：輸入 H3 resolution/period 與 backing records，發布各區域各期 immutable profile，缺來源不自動補零。
3. Catchment owner：以既有 routing geometry/graph version/交通模式聚合，明確與行政里/H3 分開。
4. Site Context owner：把固定地點/期間改為受控輸入，重用 SiteMarketContextService 和 lineage verifier，保存 doc bytes/version。
5. Acquisition owner：從真 coverage gaps 及敏感度/成本/時效產生補資料建議，接既有 scheduler，不能再造一個排程器。
6. 五個 owner 使用同一已定義的 durable publisher；依賴和檔案分離，shared publication contract 由一人序列整合；#63 的 snapshot materializer 只接回，不複製。

**可驗收的完成條件：**

- 至少兩地兩期的資料可由另一 process 經原契約查到，重啟仍存在；不是 Dagster metadata 或 InMemory。
- 同 snapshot 冪等、換 snapshot 新版本、舊版可追溯；缺/舊/不完整資料狀態不被洗成 ready。
- component hash 可用實際 backing bytes 重算；跨產品共用 lineage/period/scope。

**依賴：** W06

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- 在 data-platform：依實改 asset 執行 tests/products/test_coverage_products.py、test_market_cells.py、test_catchments.py、test_site_context.py、test_site_context_real_components.py、test_acquisition.py；另附 process restart 的 durable readback

**收斂／刪除責任：** 使用原五張任務的責任邊界，shared publisher 僅一個 writer。Collector-PUBLISH 不持有這五種產品的計算器。

**已讀依據：** [來源1](https://github.com/alfloop-dev/oday-data-platform/pull/63)；[來源2](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/src/oday_data_platform/defs/products/site_context.py)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w08"></a>

### W08｜逐來源補齊真實採集、觀測範圍、更新與停止證據

**優先級／責任：** P0／各 DPF-SRC 原 owner；來源政策/排程 owner 整合。

**接回任務：** 沿原 owner 與現役 task registry 去重後接回；本文件未新增派工。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** 16來源核准與原adapter仍存在，DPF基準完全未變。直接再讀確認 MARKET_EVENTS placeholder、brand default S3 URI、Survey產生 sub.survey.001 / surveyor.alice / reviewer.bob / APPROVED、Listings default FNP而591只research。現有API/readers/retention不可誤判全未做；仍無獨立host的16source更新/停止完整驗收。

**未完成內容與原因：** MOI 5,744 列、NLSC 22 縣市、TDX OAuth、OSM/Overture readers 是已存在成果，不能全列空殼；但品牌預設入口失效、MARKET_EVENTS placeholder、591 尚不是啟用channel、Survey 有硬編示範 APPROVED。

**證據層級：** STATIC_CODE_AND_REPO_TREE_NO_NEW_RUNTIME；不是原生任務結案宣告。

**唯一入口與實作 owner：** 原 source_schedules/policy → W04 job → 原 source adapter/normalizer → W06 retained input；TGOS/Places 依事件逐筆觸發

**檔案範圍（含必要測試）：**

- [oday-data-platform:src/oday_data_platform/external/sources/](https://github.com/alfloop-dev/oday-data-platform/tree/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/src/oday_data_platform/external/sources)
- [oday-data-platform:src/oday_data_platform/defs/external/](https://github.com/alfloop-dev/oday-data-platform/tree/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/src/oday_data_platform/defs/external)
- [oday-data-platform:src/oday_data_platform/external/policy/](https://github.com/alfloop-dev/oday-data-platform/tree/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/src/oday_data_platform/external/policy)
- [oday-data-platform:tests/sources/](https://github.com/alfloop-dev/oday-data-platform/tree/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/tests/sources)

**實作工作：**

1. 依來源子卡表逐一接回原 canonical task，記 exact endpoint/dataset/release、預期範圍與實收/隔離/缺頁分母。
2. 只由原排程/事件 owner 建 job/lease、交 scoped credential；結束/失敗回收，停止後不得重試擷取。
3. 保留來源觀測/有效時間、空間粒度、attribution/classification、允許保存及完整性；單一來源失敗不造成功也不阻塞其他已就緒來源。
4. 優先完成具名政府 API、開放資料集、核准 HTTP/browser 三種來源類型；其餘仍逐項列為完整範圍，不以先做三種取消其他來源。
5. Survey 示範記錄移入 test fixture，正式 asset 改讀既有真提交與獨立 review 的 durable 記錄；不自製 Alice/Bob 簽核。

**可驗收的完成條件：**

- 16 個來源各有明確已完成/剩餘項與證據，而非一個總 enabled=true；各表與原 task IDs 一致。
- 來源停用/撤銷/超額/缺頁可讀回，沒有把未知改零或估計改觀測。
- 外部資料真實取得；未取得/未准入不改標 SIMULATED。既有 #1418 核准不重問，實際主機、憑證、預算/retention 條件須具體落實。

**依賴：** W04、W06

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- 在 data-platform：依來源子卡表跑原 tests/sources/test_*.py；共同 policy 修改才跑 tests/external/test_source_update_policy.py、tests/deploy/test_external_egress_off.py

**收斂／刪除責任：** 本項是原來源卡的分工索引，不能整包交給一個新 owner、另開第十七套來源 registry 或在產品 frozen providers 補爬蟲。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/issues/1418)；[來源2](https://github.com/alfloop-dev/oday-data-platform/pull/86)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w09"></a>

### W09｜接通 ODay Plus 對已發布資料產品的實際 transport

**優先級／責任：** P0／產品後端 / 資料平台介面。

**接回任務：** 沿原 owner 與現役 task registry 去重後接回；本文件未新增派工。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** 主幹 DataPlatformTransport 仍只有 protocol與InMemory實作；create_app明確要求注入，live缺件回 MARKET_INTELLIGENCE_PRODUCTION_BINDING_REQUIRED。#1929合併不包含真正跨repo transport。

**未完成內容與原因：** 主幹只有 DataPlatformTransport protocol 與 InMemoryDataPlatformTransport；live 未注入時明確回 MARKET_INTELLIGENCE_PRODUCTION_BINDING_REQUIRED。這與 #1929/#1947 的解碼、版本驗證是不同缺口。

**證據層級：** STATIC_CODE_AND_REPO_TREE_NO_NEW_RUNTIME；不是原生任務結案宣告。

**唯一入口與實作 owner：** apps/api/oday_api/main.py create_app 注入 → DataPlatformClient → MarketDataFacade → SiteMarketContext/Listing/Coverage 既有 API

**檔案範圍（含必要測試）：**

- [apps/api/oday_api/main.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/api/oday_api/main.py)
- [modules/external_data/infrastructure/data_platform_client.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/external_data/infrastructure/data_platform_client.py)
- [modules/external_data/application/market_data_facade.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/external_data/application/market_data_facade.py)
- [infra](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/infra)
- [tests/contract/test_market_intelligence_api.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/contract/test_market_intelligence_api.py)
- [tests/integration/test_market_data_facade.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_market_data_facade.py)
- [tests/integration/test_listing_platform_observations.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_listing_platform_observations.py)

**實作工作：**

1. 先與 DPF publisher 確認既有發布介面、驗證方式、scope、索引與 envelope；選一個實際 transport 實作接現有 protocol，不擴出第二套 facade/registry。
2. 在現有 create_app/runtime settings 注入同一 client；HTTP/物件儲存等實際選型由已發布契約決定，配置 reference 不含 secret 值。
3. 原先 document 優先與 records-only 契約、tenant/版本/hash/freshness/授權檢查都由現有 client/facade 保持；傳輸層只負責讀取及有界錯誤。
4. 用同一發布 batch 在 API、UI 與可重啟的後端讀回，核對 lineage；上游不可用時回明確 unavailable/stale，不切到 InMemory 成功假資料。

**可驗收的完成條件：**

- 一筆真實外部來源可經 Collector → DPF → 已發布產品 → ODay API → UI 追溯同一 release/snapshot/hash。
- 程序重啟後資料仍由發布端取得；錯租戶、錯版本、來源撤銷、過期資料、傳輸失敗有明確且一致結果。
- 產品 app 不直接呼叫 provider 或 crawler；同一資料沒有兩個生產 facade。

**依賴：** W07、W10

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- uv run --frozen pytest -q tests/contract/test_market_intelligence_api.py tests/integration/test_market_data_facade.py tests/integration/test_listing_platform_observations.py

**收斂／刪除責任：** InMemory transport 保留給明示的測試/模擬環境；正式 composition 僅使用實際 transport，禁止靜默 fallback。完成後再進 W24 做 legacy retirement。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/pull/1929)；[來源2](https://github.com/alfloop-dev/odayplus/pull/1947)；[來源3](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/external_data/infrastructure/data_platform_client.py)；[來源4](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/api/oday_api/main.py)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w10"></a>

### W10｜收尾既有 EMGI consumer 驗證，讓上游缺件可診斷

**優先級／責任：** P0／產品後端 / EMGI consumer。

**接回任務：** `ODP-EMGI-CONSUMER-READBACK-261213`。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** #1929 已於 2026-12-16 15:24:15 Asia/Taipei 合併；現在應列既有消費端驗證工程已合併。實際 shared client resolver/freshness/evidence校驗在dev，已移除部分 facade/bridge重複。只有隔離合成published-document證據，不能當成 W09、W32或真外部來源LIVE完成。canonical母卡結案狀態未從本次可讀資料取得。

**未完成內容與原因：** 既有consumer工程已合併，本卡不再列未實作或待合併。真正transport/producer持久發布/跨主機驗收仍由W09/W07/W32負責；本次沒有母卡結案紀錄。

**證據層級：** MERGED_CODE_WITH_SYNTHETIC_CONTRACT_EVIDENCE_NO_LIVE；不是原生任務結案宣告。

**唯一入口與實作 owner：** DataPlatformClient.validate_product_version_envelope → MarketDataFacade → 現有 Listing bridge 與 Market Intelligence API

**檔案範圍（含必要測試）：**

- [modules/external_data/application/market_data_facade.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/external_data/application/market_data_facade.py)
- [modules/external_data/infrastructure/data_platform_client.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/external_data/infrastructure/data_platform_client.py)
- [tests/integration/test_market_data_facade.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_market_data_facade.py)
- [tests/contract/test_market_intelligence_api.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/contract/test_market_intelligence_api.py)
- [tests/integration/test_listing_platform_observations.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_listing_platform_observations.py)

**實作工作：**

1. 保留已合併#1929/#1947共同驗證owner與回歸，不重做另一個validator。
2. 上游開始實際發布後，由W09/W32在既有client/facade/API補上真實持久讀回收據。

**可驗收的完成條件：**

- 原 PR 剩餘審查點關閉且必要 CI 通過；每個修正有合法控制與對應失敗例。
- 每項證據明確標註 OFFLINE/整合/已部署，沒有把 consumer 驗證等同 W09 transport。
- 保留已合併產品契約回歸與原owner；真實transport、外部資料與跨主機持久讀回由W09/W32補齊，不重開相同驗證工程。
- 資料平台更動published契約時必須保持目前版本/租戶/時間/來源/coverage拒絕規則。

**依賴：** 沿既有任務依賴與原 owner 接續。

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- uv run --frozen pytest -q tests/integration/test_market_data_facade.py tests/integration/test_listing_platform_observations.py tests/contract/test_market_intelligence_api.py

**收斂／刪除責任：** 沿用既有入口與共用規則；本卡完成時移除被取代的實作，保留必要的邊界檢查。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/pull/1929)；[來源2](https://github.com/alfloop-dev/odayplus/pull/1947)；[來源3](https://github.com/alfloop-dev/odayplus/commit/507dafff4d236d21a0c661694f11fd93bef85c48)；[來源4](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/external_data/infrastructure/data_platform_client.py)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w11"></a>

### W11｜把地址搜尋與採用座標接回唯一找點流程

**優先級／責任：** P0／展店前端 / 產品後端 / EMGI。

**接回任務：** 沿原 owner 與現役 task registry 去重後接回；本文件未新增派工。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** FindAreasPanel仍 onAudit=setGeocodeReceipt、onSelect=()=>undefined；geocoderClient註解明示production endpoint not yet wired、使用 NEXT_PUBLIC_ODP_GEOCODER_URL。採用地址沒有接回canonical候選保存。

**未完成內容與原因：** FindAreasPanel 的 onAudit 只寫 React state、onSelect 為 no-op；geocoderClient 仍依 NEXT_PUBLIC_ODP_GEOCODER_URL，註解指 frozen provider-gateway。選到地址並不等於保存候選點。

**證據層級：** STATIC_CODE_AND_REPO_TREE_NO_NEW_RUNTIME；不是原生任務結案宣告。

**唯一入口與實作 owner：** NetworkFindAreasWorkspace → FindAreasPanel → 現有 geocoderClient；採用結果應接同一 area/candidate draft command owner

**檔案範圍（含必要測試）：**

- [apps/web/features/operator/network/FindAreasPanel.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/FindAreasPanel.tsx)
- [apps/web/features/operator/NetworkFindAreasWorkspace.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/NetworkFindAreasWorkspace.tsx)
- [apps/web/features/operator/network/networkFindAreasLoader.ts](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/networkFindAreasLoader.ts)
- [apps/web/src/lib/api/client.ts](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/src/lib/api/client.ts)
- [apps/api/oday_api/main.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/api/oday_api/main.py)
- [modules/opsboard/application/network_listings.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/opsboard/application/network_listings.py)
- [apps/web/features/operator/network/__tests__/NetworkFindAreasGeocoder.test.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/__tests__/NetworkFindAreasGeocoder.test.tsx)
- [apps/web/features/operator/network/geocoder/geocoderClient.ts](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/geocoder/geocoderClient.ts)
- [apps/web/features/operator/network/HeatZoneMap.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/HeatZoneMap.tsx)
- [apps/web/features/operator/network/geocoder/__tests__/geocoderClient.test.ts](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/geocoder/__tests__/geocoderClient.test.ts)

**實作工作：**

1. 盤清目前地圖 provider 與 DPF 核准 geocoding 能力，接現有 BFF/client 與來源用量紀錄；不要從瀏覽器直持供應商密鑰或另建 geocoder gateway。
2. 將搜尋結果的 place/source reference、座標精度、時間及採用者送入現有 area/candidate draft command；同一 idempotency key 寫回原 repository。
3. 重新載入與換帳號後只讀回當前租戶已保存的點；取消、重試、超額/無結果要有清楚狀態。
4. 接上地圖標記、熱區/列表/候選抽屜的同一選取狀態，解除僅本地 onSelect/no-op。

**可驗收的完成條件：**

- 搜尋地址→採用→保存→刷新→重新登入可讀回同一座標與來源；不只顯示成功 toast。
- 相同操作重試不重建候選；無權/來源不可用不保存不明來源座標。
- 地址新增/修改才呼叫需計費的來源，遵守 #1418 已核准條件。

**依賴：** W09

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- npm run typecheck --workspace=@oday-plus/web
- npm run test --workspace=@oday-plus/web -- features/operator/network/__tests__/NetworkFindAreasGeocoder.test.tsx features/operator/network/__tests__/NetworkFindAreasPackage10.test.tsx features/operator/network/geocoder/__tests__/geocoderClient.test.ts

**收斂／刪除責任：** 沿用既有入口與共用規則；本卡完成時移除被取代的實作，保留必要的邊界檢查。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/issues/1418)；[來源2](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/FindAreasPanel.tsx)；[來源3](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/geocoder/geocoderClient.ts)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w12"></a>

### W12｜讓 Listing Radar 顯示有來源的照片與物件更新歷程

**優先級／責任：** P1／Listing 產品 / 前端 / EMGI。

**接回任務：** 沿原 owner 與現役 task registry 去重後接回；本文件未新增派工。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** ListingRadarPanel仍顯示「物件照片 placeholder」，candidateDesignControls也明示照片附件尚未接通。物件/附件owner已存在；需對接有來源照片及history，不重建附件流程。

**未完成內容與原因：** 不能把 placeholder 圖片當成已取得的外部物件照片，也不能因已有人工上傳就宣稱自動 listing 採集已完成。

**證據層級：** STATIC_CODE_AND_REPO_TREE_NO_NEW_RUNTIME；不是原生任務結案宣告。

**唯一入口與實作 owner：** ListingRadarPanel → 既有 Listing/observation API 與附件 owner；外部 observation 由 DPF publish，人工補件走原 Intake

**檔案範圍（含必要測試）：**

- [apps/web/features/operator/network/ListingRadarPanel.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/ListingRadarPanel.tsx)
- [modules/opsboard/application/network_listings.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/opsboard/application/network_listings.py)
- [modules/listing](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/modules/listing)
- [modules/external_data/infrastructure/data_platform_client.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/external_data/infrastructure/data_platform_client.py)
- [tests/integration/test_listing_platform_observations.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_listing_platform_observations.py)

**實作工作：**

1. 沿既有 Listing DTO/附件或來源引用欄位顯示允許使用的照片、出處與觀測時間；缺權利/缺資料使用清楚空狀態。
2. 接 listing revision/status history、租金、面積、上架/下架及來源版本；更新相同物件使用原 identity/revision owner。
3. 讓業務從同一物件進入現勘/補件，不另做一份私有 listing repository 或旁路上傳。
4. 串接圖像載入失敗、來源撤銷、刷新與權限變動後的 UI 行為。

**可驗收的完成條件：**

- 有圖、無圖、拒用、失效四種狀態可見；照片/欄位可回溯已發布或人工補件版本。
- 來源更新保留歷史，同一物件不重複建案；跨租戶附件不可讀。

**依賴：** W09

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- npm run typecheck --workspace=@oday-plus/web
- uv run --frozen pytest -q tests/integration/test_listing_platform_observations.py

**收斂／刪除責任：** 沿用既有入口與共用規則；本卡完成時移除被取代的實作，保留必要的邊界檢查。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/ListingRadarPanel.tsx)；[來源2](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/opsboard/application/network_listings.py)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w13"></a>

### W13｜把 SiteScore v3、可行性與新店財務接回現有候選決策入口

**優先級／責任：** P1／展店後端 / SiteScore / 財務模型。

**接回任務：** 沿原 owner 與現役 task registry 去重後接回；本文件未新增派工。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** SiteScoreV3Service、SiteFeasibilityService、SiteEconomicsService 的實作/契約仍在。固定 dev 全域搜尋 apps/modules/shared/product_ops 只找到定義及 package re-exports，沒有這三個 Service 的產品 caller。

**未完成內容與原因：** 選址 v3、可行性、新店財務三者仍未接到現有 scoring job/decision 入口；class 存在與測試通過不能當接線完成。這些是既定產品能力，不能因未接線直接刪掉。

**證據層級：** 程式：模組已實作；產品接線未找到；執行環境：無正式 caller/業務驗收證據；模型品質：不由 class/tests 推定；不是原生任務結案宣告。

**唯一入口與實作 owner：** 原 UI/API → 首評 IntakeScoreJobRepository/intake_score_delivery.py 或重評 ScoreExecutionJobRepository/score_delivery.py → 既有 oday_worker handlers → 原 report/decision；在這兩個必要生命週期內共用 v3/feasibility/economics 組裝，不在 NetworkScoringService 另開寫入

**檔案範圍（含必要測試）：**

- [modules/opsboard/application/network_scoring.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/opsboard/application/network_scoring.py)
- [modules/sitescore/v3/application/service.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/sitescore/v3/application/service.py)
- [modules/site_feasibility/application/service.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/site_feasibility/application/service.py)
- [modules/site_economics/application/service.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/site_economics/application/service.py)
- [shared/infrastructure/persistence/factory.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/shared/infrastructure/persistence/factory.py)
- [tests/integration/test_sitescore_execution_api_composition.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_sitescore_execution_api_composition.py)
- [tests/integration/test_sitescore_execution_postgresql.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_sitescore_execution_postgresql.py)
- [tests/models/test_sitescore_v3_contract.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/models/test_sitescore_v3_contract.py)
- [modules/listing/application/intake_score_delivery.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/listing/application/intake_score_delivery.py)
- [modules/sitescore/application/score_delivery.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/sitescore/application/score_delivery.py)
- [modules/sitescore/application/intake_score_worker.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/sitescore/application/intake_score_worker.py)
- [modules/sitescore/application/score_execution.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/sitescore/application/score_execution.py)
- [apps/worker/oday_worker/handlers.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/worker/oday_worker/handlers.py)

**實作工作：**

1. 沿現有 SiteScore score_execution/intake_score_worker、listing score delivery 與 OpsBoard network_scoring 接入。
2. 使用同一 candidate、format、external snapshot、feasibility evidence、assumption version 保存單一 decision 結果。
3. API、worker、UI 讀同一結果；若取代舊計算，在同一切換交付移除被取代分支。

**可驗收的完成條件：**

- HTTP/既有 job → 實際計算 → PostgreSQL 結果 → GET/UI/audit 一條鏈可重啟讀回，非直接 new Service 的單元證據。
- 租戶、參數版、來源內容、未知數值、重試及舊 decision 相容性完整；新舊入口不各自保存決策。
- 刪除清單與保留相容責任明列，沒有留下兩套生產分數定義。
- 保留初評/重評各自生命週期；原job重試不重複保存，stale fence拒絕，重評不重新開啟原promotion/initial job。
- 從現有產品入口可觸發三服務，能 GET 讀回分數/區間、適配性、現金流、風險、來源與版本。
- 缺資料有逐欄原因，不用新 /v3 私有流程或第二個 candidate repository。

**依賴：** W03、W09、W17

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- uv run --frozen pytest -q tests/integration/test_sitescore_execution_api_composition.py tests/integration/test_sitescore_execution_postgresql.py tests/models/test_sitescore_v3_contract.py

**收斂／刪除責任：** 沿用既有入口與共用規則；本卡完成時移除被取代的實作，保留必要的邊界檢查。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/sitescore/v3/application/service.py)；[來源2](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/site_feasibility/application/service.py)；[來源3](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/site_economics/application/service.py)；[來源4](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/sitescore/application/score_execution.py)；[來源5](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/opsboard/application/network_scoring.py)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w14"></a>

### W14｜完成 SiteScore 暖機曲線及 HeatZone 吸收能力校準

**優先級／責任：** P0／SiteScore / HeatZone ML。

**接回任務：** `ODP-SITE-HEAT-CALIBRATION-261213`。

**查核日期：** 2026-12-20（Asia/Taipei）；本卡限定更新，原條件與歷史保留。

**現況：** 12/20 固定 dev 再讀 models/sitescore/opening_outcome.py：M6/M12 仍有 get_days_elapsed 限制；90d mature_records 仍只檢 eligible 與 realized_90d_net_revenue，尚未核對 90 天店齡/完整觀測窗。

**未完成內容與原因：** W14 的 90d 成熟規則工程缺口仍存在。此次未執行新反例或重新校準曲線；#1995 inventory 統計修正不會替代此成熟規則。固定暖機、H3 粒度等原卡剩餘要求未由本次定向讀取認列完成。

**證據層級：** STATIC_SOURCE_RECHECK_NO_NEW_PRODUCT_EXECUTION；不是原生任務結案或發布核准。

**唯一入口與實作 owner：** run_benchmark_from_inventory → evaluate_sitescore_opening_outcome_benchmark；現有 SiteScore scoring / HeatZone absorption owner

**檔案範圍（含必要測試）：**

- [models/sitescore/opening_outcome.py](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/models/sitescore/opening_outcome.py#L1184-L1245)
- [product_ops/modeling/sitescore_outcome_benchmark.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/product_ops/modeling/sitescore_outcome_benchmark.py)
- [product_ops/modeling/heatzone_benchmark.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/product_ops/modeling/heatzone_benchmark.py)
- [modules/sitescore/domain/scoring.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/sitescore/domain/scoring.py#L37)
- [modules/heatzone/application/absorption_inputs.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/heatzone/application/absorption_inputs.py#L417-L426)
- [modules/heatzone/v3/absorption.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/heatzone/v3/absorption.py)
- [tests/models/test_sitescore_opening_outcome.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/models/test_sitescore_opening_outcome.py)
- [tests/models/test_heatzone_benchmark.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/models/test_heatzone_benchmark.py)
- [docs/evidence/models/sitescore_gate2_receipt.json](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/docs/evidence/models/sitescore_gate2_receipt.json)
- [docs/evidence/models/sitescore/human-data-gate/DATA_HANDBACK.json](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/docs/evidence/models/sitescore/human-data-gate/DATA_HANDBACK.json)

**實作工作：**

1. 在既有 maturity owner 補 90d 完整觀測窗與店齡一致性，沿原 verifier/receipt 更新同版驗收；保留有效零營收。
2. 保留同一 cohort、3 大 27kg＋3 中 17kg 的模擬比較要求；不把真實營運曲線校準移成本階段新前置。
3. 在外部資料契約原 owner 補空間粒度/時間欄位傳遞與拒絕不相容情況，接回既有 absorption。

**可驗收的完成條件：**

- m1/m3/m6/m12 每一輸出列都附來源、成熟樣本分母、baseline/enhance 版本與區間；不足只回 unknown/限制。
- 同一候選點的區位與租金改變可追到受影響特徵；不把行政區或捷運站 OD 當成街道經過人流。
- API/worker採用的曲線只有一個版本 owner，固定 ramp 被取代時同步移除生產重算路徑。
- 不足 90 天、有矛盾開店日期或觀測窗的列不能當 90d mature；合法零營收仍有效。
- M6/M12 已修規則、完整窗、as_of 拒絕回歸通過。
- 同版 receipt 可重算驗證且明列 baseline/校準版本與粒度。
- 模擬工程保留標準設備假設 3 大 27kg＋3 中 17kg 及其版本；baseline/enhance 在同一 cohort 比較，附不確定區間。真實暖機成效校準仍屬 W26。
- 不足 90 天或日期/觀測窗矛盾不得列成熟樣本；M6/M12 既有修正保持；相同資料可重算同版收據。

**依賴：** W03、W08

**驗證入口（交辦要求，本輪沒有執行產品測試）：**

- uv run --frozen pytest -q tests/models/test_heatzone_benchmark.py tests/models/test_sitescore_opening_outcome.py modules/heatzone/tests/test_absorption_inputs.py modules/heatzone/tests/test_absorption.py

**收斂／刪除責任：** 沿用既有入口與共用規則；本卡完成時移除被取代的實作，保留必要的邊界檢查。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/pull/1937)；[來源2](https://github.com/alfloop-dev/odayplus/pull/1981)；[來源3](https://github.com/alfloop-dev/odayplus/pull/1981#issuecomment-7763115867)；[來源4](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/models/sitescore/opening_outcome.py#L1184-L1240)；[來源5](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/sitescore/domain/scoring.py#L37)；[來源6](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/heatzone/application/absorption_inputs.py#L417-L426)；[來源7](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/models/sitescore/opening_outcome.py#L1184-L1245)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態


**原精確修補切片：**

- W14-90D-MATURITY：90日成熟標籤須核對店齡及觀測窗。此輪未執行反例；有原PR的先前重現敘述及當前source確認。需原owner/規格一併處理，不自行更改正式收據。

<a id="w15"></a>

### W15｜實作 Forecast 根因 Stage C 的可追溯證據，而非全部 unknown

**優先級／責任：** P1／ForecastOps / 營運分析。

**接回任務：** 沿原 owner 與現役 task registry 去重後接回；本文件未新增派工。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** 現行 ScopedDiagnosticEvidenceReader 能讀取既有 Forecast facts、版本與來源；模組首段仍明文十一個 cause families 在 Stage C 前全部 unknown。

**未完成內容與原因：** 十一類根因的實際證據產生/判定尚未接上；目前是診斷證據框架與 recorded facts，不是自動找出原因。

**證據層級：** 程式：框架已實作；Stage C 因子 producer/判定缺失；執行環境：未有完整根因業務驗收；模型品質：不可宣稱根因準確率；不是原生任務結案宣告。

**唯一入口與實作 owner：** ForecastOps 既有 diagnostic/evidence service → root_cause_evidence.py → root_cause domain contract → 原診斷保存/API

**檔案範圍（含必要測試）：**

- [modules/forecastops/application/root_cause_evidence.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/forecastops/application/root_cause_evidence.py)
- [modules/forecastops/domain/root_cause.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/forecastops/domain/root_cause.py)
- [tests/integration/test_forecastops_root_cause_evidence.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_forecastops_root_cause_evidence.py)
- [tests/integration/test_forecastops_diagnostic_evidence_postgresql.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_forecastops_diagnostic_evidence_postgresql.py)
- [tests/contract/test_root_cause_contract_disposition.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/contract/test_root_cause_contract_disposition.py)

**實作工作：**

1. 沿現有 root_cause_evidence/domain 規則逐類指定來源、觀測窗、coverage、衝突處理與輸出理由。
2. 以模擬營業/客服/設備/成本事件及外部已准入事件提供同時點證據。
3. supported/contradicted/unknown 分開，接回同一 issue→InterventionWorkflow。

**可驗收的完成條件：**

- 每種因子至少有支持、反例、缺資料情境；模擬施工/停機/促銷可追到具體事件與時間。
- 無資料維持 unknown，重跑同版本可重現；過期/未來/外租戶訊號不成為根因證據。
- UI 顯示依據與限制，沒有額外根因 repository 或獨立影子評估器。
- 每個非 unknown 判定可讀回原始 source id/version/time、計算與理由。
- 缺資料維持 unknown，不把相似趨勢或相關性冒稱因果。

**依賴：** W01、W08

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- uv run --frozen pytest -q tests/integration/test_forecastops_root_cause_evidence.py tests/integration/test_forecastops_diagnostic_evidence_postgresql.py tests/contract/test_root_cause_contract_disposition.py

**收斂／刪除責任：** 沿用既有入口與共用規則；本卡完成時移除被取代的實作，保留必要的邊界檢查。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/forecastops/application/root_cause_evidence.py)；[來源2](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/forecastops/domain/root_cause.py)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w16"></a>

### W16｜讓相似店與對照店選擇納入事件及情境，避免只按營收配對

**優先級／責任：** P1／ML / AdLift / 相似店檢索。

**接回任務：** 沿原 owner 與現役 task registry 去重後接回；本文件未新增派工。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** #1959 補強了干預/action/outcome 與來源身份的整合，但現有 match_controls 仍是 greedy 1:1 以處置前平均營收差距配對。

**未完成內容與原因：** 對照選擇尚未依店型、年齡、價格、促銷/施工/停機等情境選取；有 confounder/outcome 記錄不等於 selector 已用於配對。

**證據層級：** 程式：結果鏈整合已合併；情境 matcher 仍未實作；執行環境：隔離案例存在；完整產品場景待驗；模型品質：配對與效果成熟不等於因果有效；不是原生任務結案宣告。

**唯一入口與實作 owner：** AdLift 既有 incrementality application → domain/incrementality.py 的 control selection；相似店檢索沿 SiteScore 原特徵 owner

**檔案範圍（含必要測試）：**

- [modules/adlift/domain/incrementality.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/adlift/domain/incrementality.py)
- [modules/adlift/application/incrementality.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/adlift/application/incrementality.py)
- [modules/sitescore/domain/scoring.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/sitescore/domain/scoring.py)
- [tests/integration/test_adlift_incrementality.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_adlift_incrementality.py)

**實作工作：**

1. 沿原 match_controls 加入同時點特徵資格、排除理由及來源可信度；保留簡單配對作明示 baseline。
2. 由既有事件/資料 pipeline 自動取得情境，不建立另套 cohort registry 或要求逐店人工標註。
3. 保存 control ids、選入/排除理由、平衡/干預前趨勢與 matching window，接原成熟度流程。
4. 沿既有 matcher 驗證配對前後平衡、有效對照數、干預前趨勢與 placebo；不得用未來 outcome 反選控制店。

**可驗收的完成條件：**

- 有促銷/施工/停機的模擬控制店不會被當乾淨對照；未知事件反映不確定性。
- 配對理由及對照數能讀回，缺對照不得顯示有效因果效果。
- 計算只使用處置前可知資訊；不是使用未來 outcome 反選對照。
- 混雜事件影響的控制店有明確排除/降級，未知事件不當不存在。
- 相同輸入可重現控制集；有效對照數與效果分母一致。
- 沿既有 matcher 驗證配對前後平衡、有效對照數、干預前趨勢與 placebo；不得用未來 outcome 反選控制店。

**依賴：** W01、W08、W19

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- uv run --frozen pytest -q tests/integration/test_adlift_incrementality.py

**收斂／刪除責任：** 不得與 #1959 同時改 incrementality.py；先接回其 action/outcome 版本，再修改原 selector，刪被替代的重複篩選分支。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/pull/1959)；[來源2](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/adlift/domain/incrementality.py#L490-L534)；[來源3](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/adlift/application/incrementality.py)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w17"></a>

### W17｜完成財務假設到 Site Economics／AVM／NetPlan 的同版讀回

**優先級／責任：** P0／財務模型 / 決策整合。

**接回任務：** `ODP-ECONOMICS-AVM-BASIS-261213`。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** #1939 的財務基準修正已在既有基線；NetPlanEmgiIntegrationService 仍是 economics 內容/版本接回 owner。此輪新增合併沒有改動這些財務主程式。

**未完成內容與原因：** 仍需完整同版模擬案例證明 Economics/AVM/NetPlan 使用同一參數、單位、期間、內容 hash。新店稅盾折舊與既有資產價值折舊的語意本來不同，不能強行共用一套 simulator。

**證據層級：** 程式：既有財務修正已合併；此輪未見新改動；執行環境：端到端同版產品情境讀回未證明；模型品質：財務算式/假設與實際投資效度分開；不是原生任務結案宣告。

**唯一入口與實作 owner：** SiteEconomicsService/Simulator 與原持久化repository；AVMService/AVMProductionExecutor 的自有valuation；NetPlanEmgiIntegrationService 負責 economics→solver content/hash admission與映射

**檔案範圍（含必要測試）：**

- [modules/site_economics/domain/models.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/site_economics/domain/models.py)
- [modules/site_economics/domain/simulator.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/site_economics/domain/simulator.py)
- [modules/site_economics/application/service.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/site_economics/application/service.py)
- [modules/avm/domain/valuation.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/avm/domain/valuation.py)
- [modules/avm/application/valuation.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/avm/application/valuation.py)
- [modules/netplan/integrations/emgi.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/netplan/integrations/emgi.py)
- [tests/integration/test_netplan_economics_content_binding.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_netplan_economics_content_binding.py)
- [modules/avm/tests/test_avm_depreciation_contract.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/avm/tests/test_avm_depreciation_contract.py)

**實作工作：**

1. 固定標準店的租金、設備/支付設備壽命、殘值、稅、營業期、資本/融資及退出假設版本。
2. 沿現有 Economics service/repository、AVM 估值入口及 NetPlanEmgiIntegrationService 逐項讀回。
3. 補收入下降、成本上升、租約到期、提前退出、負現金流/無IRR案例；UI/job接線留W13，完整報告留W29。

**可驗收的完成條件：**

- 財務服務/repository與NetPlan現有adapter有同版as_of、貨幣/期間、assumption及來源版本的讀回；本卡交出可供W13組裝的財務文件。UI/export一致性由W13/W29接續，不形成互等。
- AVM 不 import SiteEconomics 代算資產折舊；原契約測試維持。
- NetPlan 不用另一套手算財務數字，錯版/內容改動無法沿用舊核准。
- NetPlan adapter不重算SiteEconomics，solver只消費adapter已核對的版本化財務輸入；OpsBoard核准evidence沿原integrations/emgi.py查核，不新建approval store。
- 相同案例的參數/期間/hash一致，差異可由各估值視角的正式定義解釋。
- 未知成本不補零；缺假設顯示原因。

**依賴：** W01

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- uv run --frozen pytest -q tests/domain/test_site_economics.py modules/avm/tests/test_avm_depreciation_contract.py tests/integration/test_netplan_economics_content_binding.py

**收斂／刪除責任：** 保留不同財務責任及時鐘；只移除真正重複的參數轉換/未使用 wrapper，不能強行抽出一個跨域折舊計算器。 production.py屬#1931/W18求解器責任，本財務卡不並行修改該檔。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/pull/1939)；[來源2](../../design/ODP_AVM_DEPRECIATION_CONTRACT_2026-09-03.md)；[來源3](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/netplan/integrations/emgi.py)；[來源4](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/site_economics/domain/simulator.py)；[來源5](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/avm/domain/valuation.py)；[來源6](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_netplan_economics_content_binding.py)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w18"></a>

### W18｜完成 NetPlan 正式 CP-SAT 多期約束與決策讀回

**優先級／責任：** P0／最佳化 / NetPlan。

**接回任務：** `ODP-NETPLAN-MULTIPERIOD-001`。

**查核日期：** 2026-12-20（Asia/Taipei）；本卡限定更新，原條件與歷史保留。

**現況：** PR #1931 已於 12/20 10:32（台北）合併到 dev，merge f9c898e851eabd2b359b4085c2990f7ad6a9dccc。#1993 亦已合併；現用 production.py 包含多期 CP-SAT 路徑，network_rebalance.py 已使用共用 _action_signature_for_actions。12/16 queue failure 應保留為歷史，不再列目前尚未進 dev 的阻塞。

**未完成內容與原因：** 多期工程已進 dev，仍應由原母卡接回指定環境的正式 API/worker、同筆決策/核准/UI 版本與六旅程收據。此次僅讀合併狀態與實作入口，未執行求解或遠端業務驗收，未認列整體旅程通過。

**證據層級：** MERGED_IMPLEMENTATION_RECHECK_NO_NEW_RUNTIME_ACCEPTANCE；不是原生任務結案或發布核准。

**唯一入口與實作 owner：** NetPlanProductionExecutor.execute → _solve_ortools_cp_sat → 原 result/decision repository → OpsBoard；optimizer.py 仍為參考路徑

**檔案範圍（含必要測試）：**

- [modules/netplan/application/production.py](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/modules/netplan/application/production.py#L501-L616)
- [modules/netplan/application/planning.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/netplan/application/planning.py)
- [solver/netplan/model.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/solver/netplan/model.py)
- [solver/netplan/lease.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/solver/netplan/lease.py)
- [solver/netplan/optimizer.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/solver/netplan/optimizer.py)
- [tests/integration/test_netplan_production_constraints.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_netplan_production_constraints.py)
- [tests/integration/test_netplan_hard_constraints.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_netplan_hard_constraints.py)
- [tests/solver/test_lease_admissibility.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/solver/test_lease_admissibility.py)

**實作工作：**

1. 保留 #1931 已合併多期 solver 與 #1993 共用揭露簽章成果；不再重開舊 queue 首錯或建立第二 solver。
2. 由原母卡在指定版本按既有約束、可行/不可行/timeout、備選方案與核准讀回要求驗收，與 W21 同版收據接回。

**可驗收的完成條件：**

- 由正式 API/worker 觸發真正 CP-SAT；每一硬約束都有可行與違反例。
- 單期契約保持，跨期不超資本/人力/產能、不越租約，不雙算收益或同時遷移與留守。
- 求解結果、infeasibility、核准與後續執行狀態持久化可讀，未把 local reference test 當正式 CP-SAT 證據。
- 同候選必要 CI 與獨審通過且合併。
- 跨期不重算收益、不超額、不雙重占點；不可行與 timeout 如實回報。
- 已保存結果、核准與 UI 選定方案綁同一版本。
- 已合併證據與指定環境驗收分列；求解結果、備選方案、核准及 UI 對上同一版本與期間，正常拒絕/timeout 如實呈現。

**依賴：** W17

**驗證入口（交辦要求，本輪沒有執行產品測試）：**

- uv run --frozen pytest -q modules/netplan/tests/test_netplan_production_execution.py tests/integration/test_netplan_hard_constraints.py tests/integration/test_netplan_production_constraints.py tests/solver/test_lease_admissibility.py

**收斂／刪除責任：** 保留必要參考模型與正式 solver 區分；業務 constraint/validator 共用。不得新增第二個 production solver 或把參考路徑改稱正式證據。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/pull/1931)；[來源2](https://github.com/alfloop-dev/odayplus/issues/1952)；[來源3](https://github.com/alfloop-dev/odayplus/pull/1931#issuecomment-7766481270)；[來源4](https://github.com/alfloop-dev/odayplus/actions/runs/49788208224)；[來源5](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/netplan/application/production.py)；[來源6](https://github.com/alfloop-dev/odayplus/actions/runs/49788208224/job/153388946495)；[來源7](https://github.com/alfloop-dev/odayplus/pull/1993)；[來源8](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/modules/netplan/application/production.py#L501-L616)；[來源9](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/modules/opsboard/application/network_rebalance.py#L49)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w19"></a>

### W19｜接通調價／活動／干預到成熟效果與重試

**優先級／責任：** P0／PriceOps / AdLift / InterventionOps。

**接回任務：** `ODP-ACTION-OUTCOME-261213`。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** #1959 已合併至 dev，action→PriceOps/AdLift→native intervention→observation/evaluation 的來源/版本、鎖、回滾與持久化整合已交付；原「PR 尚開啟」描述過期。

**未完成內容與原因：** 仍未取得指定部署上真實 UI/API 發起、逐筆 id/GET/audit、成熟結果的完整 SIMULATED 業務回放；這部分接 W21。W16 情境配對與 PriceOps API reason 缺口需分清，不能把兩者包裝成 #1959 尚未做任何整合。 接線矩陣另確認 AdLift reports/incrementality jobs API 已有，但未追到現用 Growth workspace 直接讀取該報表的明確 mapping；須補 campaign/report 到 Growth action 的同筆關聯。

**證據層級：** 程式：已合併實際整合；執行環境：既有隔離 PostgreSQL/SQLite 與來源鎖回歸有收據；部署旅程待驗；模型品質：不聲稱因果效果/正式投放驗收；不是原生任務結案宣告。

**唯一入口與實作 owner：** InterventionWorkflow → run_observation_sweep → 既有 AdLift incrementality 與 lifecycle repository

**檔案範圍（含必要測試）：**

- [modules/intervention/domain/lifecycle.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/intervention/domain/lifecycle.py)
- [modules/intervention/application/workflow.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/intervention/application/workflow.py)
- [modules/intervention/workers/observation_worker.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/intervention/workers/observation_worker.py)
- [modules/adlift/application/incrementality.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/adlift/application/incrementality.py)
- [tests/integration/test_intervention_workflow.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_intervention_workflow.py)
- [tests/integration/test_adlift_incrementality.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_adlift_incrementality.py)
- [tests/contract/test_intervention_lifecycle_audit_readback.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/contract/test_intervention_lifecycle_audit_readback.py)
- [apps/web/features/operator/growthViewModel.ts](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/growthViewModel.ts)
- [apps/api/app/routes/operator_modules/growth.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/api/app/routes/operator_modules/growth.py)
- [apps/api/app/routes/adlift.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/api/app/routes/adlift.py)

**實作工作：**

1. 原來源交易/鎖與 outcome/retry 實作只驗回歸，避免再建 action log 或另一條 lifecycle。
2. 在W21 Growth旅程沿核准→執行→觀測→成熟讀回同一action/campaign/plan/evaluation/audit。
3. 保留未成熟、資料不足、撤銷、重送及中斷重試狀態。
4. 沿現有 Growth loader/projection 與 AdLift 報表 owner，確認或補齊 campaign/report/job 到同一行動的映射，刷新後讀回相同結果；不重建報表API。

**可驗收的完成條件：**

- 一個模擬調價/活動能從建議走到結果讀回，同一 action 不重複執行。
- 對照不足/混雜嚴重不能標有效；未成熟案件在後續 sweep 被再次處理。
- 只完成 action-outcome 基礎，不以此啟動 bandit/RL 或宣稱真實收益提升。
- 同版來源身份、結果與稽核可讀回；重試不重建業務動作。
- 成熟度與因果可信度分別揭露；未啟用自動bandit作完成條件。
- 現用Growth畫面能由同一action/campaign追到已保存AdLift report/job，而非僅顯示demo效果欄。

**依賴：** W01

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- uv run --frozen pytest -q tests/integration/test_intervention_workflow.py tests/integration/test_adlift_incrementality.py tests/contract/test_intervention_lifecycle_audit_readback.py

**收斂／刪除責任：** 沿用既有入口與共用規則；本卡完成時移除被取代的實作，保留必要的邊界檢查。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/pull/1959)；[來源2](https://github.com/alfloop-dev/odayplus/pull/1938)；[來源3](https://github.com/alfloop-dev/odayplus/pull/1954)；[來源4](https://github.com/alfloop-dev/odayplus/pull/1959#issuecomment-7727625776)；[來源5](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/intervention/application/workflow.py)；[來源6](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/intervention/workers/observation_worker.py)；[來源7](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/adlift/application/incrementality.py)；[來源8](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/growthViewModel.ts)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w20"></a>

### W20｜完成真正模型訓練、回測、registry 與回滾的模擬資料閉環

**優先級／責任：** P0／ML / LearningHub。

**接回任務：** `ODP-AI-MODEL-VALIDATION-001`。

**查核日期：** 2026-12-20（Asia/Taipei）；本卡限定更新，原條件與歷史保留。

**現況：** 12/20 有新的遠端 registry/state 與 /health 證據，但四個 seed-dev-forecast-train 命名的 run 實際 ACTION=state，沒有在這批 run 訓練模型。Forecast 的 durable/remote champion 與 production 同為 dev-forecast-20261115-2，shadow 同為 dev-forecast-20261115-1。SiteScore/HeatZone/AVM 所有查詢 aliases 均 None；health 中 Forecast available=True，其餘三者 DATA_CONTRACT_NOT_MATURE。#1995 inventory 分母已合併。

**未完成內容與原因：** 全模型訓練/artifact/registry/inference 仍未完成；已有 Forecast 狀態讀回，不能再說完全沒有遠端模型證據。固定 dev 的 ModelSpec.required_columns 尚未選 data_quality_score/confidence，而 release mapping 仍預設 1.0。LearningHub register_model_version 與 _assert_release_gate 仍沒有完整一致核對 ValidationRun 的模型名/版本。Forecast state log 也讀到一筆歷史 COMPENSATION_FAILED saga，與目前 aliases 對齊並列，須原 owner 對帳，不能僅因整個 state job success 就認為沒有殘留問題。 政策第5層宣稱 shadow 可用 automated-validation-gate，實際 contracts.py:513–516 仍只允許 model-review-board/model-risk-owner，再於518–522驗release_type含shadow。#2001未修改此檔。

**證據層級：** STATIC_SOURCE_AND_EXISTING_REMOTE_STATE_LOGS_NO_NEW_TRAINING_EXECUTION；不是原生任務結案或發布核准。

**唯一入口與實作 owner：** 既有 training/prepare_candidate → shared_ml backtest → LearningHub register_backtest_receipt / request_release / rollback

**檔案範圍（含必要測試）：**

- [models/shared_ml/backtest.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/models/shared_ml/backtest.py)
- [models/shared_ml/registry.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/models/shared_ml/registry.py)
- [modules/learninghub/application/release.py](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/modules/learninghub/application/release.py#L2306-L2350)
- [modules/learninghub/tests/test_backtest_release_gate.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/learninghub/tests/test_backtest_release_gate.py)
- [product_ops/modeling](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/product_ops/modeling)
- [tests/integration/test_model_registry_artifacts.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_model_registry_artifacts.py#L1156)
- [models/model_ready/contracts.py](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/models/model_ready/contracts.py#L469-L530)
- [models/model_ready/storage.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/models/model_ready/storage.py)
- [product_ops/modeling/release.py](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/product_ops/modeling/release.py#L1247-L1255)
- [tests/integration/test_model_training_release.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_model_training_release.py#L4554)
- [tests/integration/test_learninghub_release.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_learninghub_release.py)

**實作工作：**

1. 沿既有 model-ready → release snapshot 修正品質欄位傳遞，缺測保持 unknown，不能預設為已量測的 1.0。
2. 在既有 register/release 共用 owner 一致核對 ModelVersion、ModelCard、ValidationRun 的模型名、版本與 snapshot，保留正常 POST 與 GET/runtime 現有檢查。
3. 以含 #1995 的同一指定版本讀 inventory，補足三個 DATA_CONTRACT_NOT_MATURE 的實際分母/排除原因，接原模型訓練與 artifact/registry/inference 流程。
4. 原 registry/release owner 對帳 Forecast 歷史 COMPENSATION_FAILED 與目前有效 aliases，保存處理理由及狀態；不為清理報告直接改 alias 或刪收據。
5. 對分群語意、horizon minimum/quality policy、rolling第h步單點與h週平均目標做明確契約後，沿原訓練器接回；不新增另一個回測系統。
6. 以同版模擬資料在指定環境跑真正訓練/推論/registry重啟/回滾，分開記載工程驗證與日後真實準確度校準。
7. 核對已採用分級政策與目前共用approval owner，沿該入口補適用Tier1 shadow行為或更正政策宣稱；不得旁建validator。
8. 必須保留model/version/requested_by/time等既有綁定；CANARY/FULL保留獨立批准與rollback，不用文件標示繞過實際拒絕。

**驗收適用邊界：** 依12/20已合併分級政策：資料來源SIMULATED/LIVE與驗收Tier分開。未明標層級的舊任務仍預設Tier 2；原owner依既有流程標記Tier 1並交verify_automated收據後，可採AI多角色、API/DB及瀏覽器技術驗收，無須Human/Ops逐項簽核。本文件不更改任務Tier、來源批准或正式環境授權。Tier 2 Production cutover／GO、CANARY/FULL與憑證等仍依具名批准。

**可驗收的完成條件：**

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
- 分級政策與既有 model-ready require_approval_document / 原模型發布owner行為一致，適用及拒絕情境可驗；未完成實作不因政策文件宣稱而認列已交付。

**依賴：** W02、W03、W14

**驗證入口（交辦要求，本輪沒有執行產品測試）：**

- uv run --frozen pytest -q modules/learninghub/tests/test_backtest_release_gate.py tests/integration/test_model_registry_artifacts.py

**收斂／刪除責任：** 沿用既有入口與共用規則；本卡完成時移除被取代的實作，保留必要的邊界檢查。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/pull/1956)；[來源2](https://github.com/alfloop-dev/odayplus/pull/1940)；[來源3](https://github.com/alfloop-dev/odayplus/pull/1935)；[來源4](https://github.com/alfloop-dev/odayplus/pull/1970)；[來源5](https://github.com/alfloop-dev/odayplus/pull/1970#issuecomment-7724741878)；[來源6](https://github.com/alfloop-dev/odayplus/pull/1958#issuecomment-7735934902)；[來源7](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_model_training_release.py#L3406)；[來源8](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_model_training_release.py#L4554)；[來源9](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/models/model_ready/contracts.py#L117)；[來源10](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/product_ops/modeling/release.py#L1247)；[來源11](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/learninghub/application/release.py#L419)；[來源12](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/learninghub/application/release.py#L2306)；[來源13](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/api/app/routes/learninghub.py#L675)；[來源14](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_model_registry_artifacts.py#L1156)；[來源15](https://github.com/alfloop-dev/odayplus/pull/1995)；[來源16](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/models/model_ready/contracts.py#L117-L150)；[來源17](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/product_ops/modeling/release.py#L1247-L1255)；[來源18](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/modules/learninghub/application/release.py#L419-L465)；[來源19](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/modules/learninghub/application/release.py#L2306-L2350)；[來源20](https://github.com/alfloop-dev/odayplus/actions/runs/50617162498/job/156186445525)；[來源21](https://github.com/alfloop-dev/odayplus/actions/runs/50617366007/job/156187076919)；[來源22](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/docs/evidence/runtime/ODP-CORE-OPS-PROD-READINESS-PACK-001/tiered-acceptance-policy.md)；[來源23](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/models/model_ready/contracts.py#L469-L530)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態


**原精確修補切片：**

- W20-SOURCE-QUALITY：將資料品質欄位由正式loader送進snapshot與admission。此輪僅讀既有測試與source；沒有重跑或新增測試。
- W20-VALIDATION-IDENTITY：發布/註冊共用owner補齊ValidationRun模型與版本綁定。正常POST會自行建立匹配的validation；此處為service/持久化邊界一致性不足，不宣稱可由任意外部請求利用。現有測試驗存後讀回，未見同snapshot跨version在register/release前拒絕覆蓋。本輪沒有執行漏洞再現或正式環境操作。

**12/20 政策落地切片：**

- W20-TIER1-SHADOW-CONTRACT：政策第5層宣稱 shadow 可用 automated-validation-gate，實際 contracts.py:513–516 仍只允許 model-review-board/model-risk-owner，再於518–522驗release_type含shadow。#2001未修改此檔。 原owner：既有 model-ready require_approval_document / 原模型發布owner。

<a id="w21"></a>

### W21｜真正跑通六組 SIMULATED 業務旅程並讀回每筆結果

**優先級／責任：** P0／QA / 產品整合 / 各流程 owner。

**接回任務：** `ODP-BUSINESS-SIM-E2E-001`。

**查核日期：** 2026-12-20（Asia/Taipei）；本卡限定更新，原條件與歷史保留。

**現況：** 七角色來源驗證 #1982 已於 12/17 02:01（台北）合併；後續 #1985 已於 12/17 11:49 合併，改由 caller 明示 expected_roles/expected_scope，現用共用驗證已不再只接受寫死的 platform_admin。這是驗證器與 caller 工程交付，不代表六旅程已實跑通過。 #1996 已有獨立 exporter 角色、canonical audit export、持久讀回與拒絕驗證的 runner 候選，仍 open 未合併。#1998 PR 報告已在 Dev 1e1a353a 的 VM Chromium 重現 Growth/PriceOps 角色 header 錯配，並有 activeRoleId 全鏈傳遞修正，仍 open 未合併。本次未讀到同版六旅程全部通過收據，不能沿用『完全未做過任何遠端實跑』的舊說法，也不能把這些修正算六旅程完成。

**未完成內容與原因：** 12/20 固定 dev 仍見 PriceOps _transition_plan 只在 submitted 取 status_history.reason，PricingPlan.to_dict 沒有頂層 reason；simulate/optimize/activate/approve 的同筆 audit reason 缺口仍需原 owner 處理。完整六旅程是否通過須依同版實際收據；本次定向讀取未取得可認列全六條通過的新證據，不能以 #1982/#1985 或 NetPlan 合併替代。 治理旅程須具獨立 exporter 與已完成 SiteScore decision 的來源、版本及跨租戶控制對象；#1996 的 SIMULATED_BUSINESS_ROLES 尚未擴張 exporter，仍按原 provenance fail closed，原 owner 須明列適用驗收模式與合法准入。Growth 與 PriceOps 的 activeRoleId 修正待原 #1998 合併和同版瀏覽器複驗；仍缺每旅程逐寫／GET／audit／worker終態與完整通過證據。

**證據層級：** MERGED_IDENTITY_HELPER_AND_STATIC_AUDIT_RECHECK_NO_NEW_JOURNEY_RUN PR_CANDIDATE_PATCH_READ; ORIGINAL_PR_REPORTS_PARTIAL_LIVE_REPRODUCTION; NO_NEW_REMOTE_RUN_OR_FULL_JOURNEY_ACCEPTANCE；不是原生任務結案或發布核准。

**唯一入口與實作 owner：** 原 run_journeys/JourneyRunner → 既有 UI/API/job → repository/audit → verify_receipt；保留 full 與 dev-admin 原判定

**檔案範圍（含必要測試）：**

- [delivery_toolchain/e2e/live_business_journeys.py](https://github.com/alfloop-dev/odayplus/blob/74e714383a2f8cede75c030bd84f307c09a551fb/delivery_toolchain/e2e/live_business_journeys.py)
- [delivery_toolchain/e2e/check_live_e2e_gate.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/delivery_toolchain/e2e/check_live_e2e_gate.py)
- [tests/e2e/test_live_business_journeys.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/e2e/test_live_business_journeys.py)
- [tests/e2e/test_live_e2e_gate.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/e2e/test_live_e2e_gate.py)
- [tests/e2e/test_live_e2e_gate_dev_admin.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/e2e/test_live_e2e_gate_dev_admin.py)
- [tests/e2e/test_live_journey_evidence_coverage.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/e2e/test_live_journey_evidence_coverage.py)
- [apps/api/app/routes/priceops.py](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/apps/api/app/routes/priceops.py#L1691-L1717)
- [modules/priceops/domain/pricing.py](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/modules/priceops/domain/pricing.py#L351-L362)
- [shared/identity/invitation_provenance.py](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/shared/identity/invitation_provenance.py#L130-L165)
- [modules/priceops/application/pricing.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/priceops/application/pricing.py)
- [apps/web/features/operator/OperatorConsole.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/OperatorConsole.tsx)
- `apps/web/features/operator/GrowthWorkspace.tsx`（沿原 owner 與候選範圍；不代表已部署）。
- [apps/web/features/operator/growthViewModel.ts](https://github.com/alfloop-dev/odayplus/blob/1e178ad8d36c83d65088a9a884a9b2ce0745f02a/apps/web/features/operator/growthViewModel.ts)
- `apps/web/features/operator/PriceOpsWorkbench.tsx`（沿原 owner 與候選範圍；不代表已部署）。
- `apps/web/features/operator/priceOpsApi.ts`（沿原 owner 與候選範圍；不代表已部署）。

**實作工作：**

1. 由原六旅程母卡直接使用已合併 invitation_provenance/expected role-scope 呼叫方式，不重寫另一個身分驗證器。
2. 沿現有 PriceOps transition/audit owner 將真正狀態轉移理由寫到同一事件，與 plan history、action、correlation、idempotency 對帳。
3. 待相關現役候選整合後，以同版 API/Web、模擬租戶與正確角色跑六條旅程，保留逐筆寫入、GET、audit、worker終態與拒絕案例，按當前 Tier 政策標明環境與證據層級。
4. 接回原 #1996／ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001-DEV-4，完成同版獨審與必要 CI；保留獨立 exporter、具名決策批准與原邀請／租戶驗證。
5. 原母卡準備同租戶已完成 SiteScore decision、版本及具合法來源證據的獨立 auditor/compliance_officer，並準備已存在的異租戶控制 decision；缺前置則明示 blocked，不透過放寬 provenance 或角色完成。
6. 接原 #1998 將 activeRoleId 從 OperatorConsole 傳至 Growth／PriceOps 所有讀寫；合併後以既有七角色／合法scope重新跑 Growth 實際畫面與持久讀回。
7. #1996 使用 /audit/evidence/export；#1999 將 /operator/governance/evidence-package 委派同一 GeneralSiteScoreExportFactory。兩條有效入口的 export ID、來源版本、audit、history 與留存狀態須對帳，不能互相代替產品接線或再建立保存流程。
8. 依原 JourneyRunner 保存同版 request/record/export/audit/job 識別碼、runner hash、receipt seal、原命令與退出結果；對治理未匯出或僅舊歷史資料不得計為完成。
9. Intake可用已准入listing或授權manual assisted路徑；跨主機Collector不是SIMULATED六旅程前置。
10. 由正確角色執行匯出／核准，不放寬角色或自我核准；逐次收據保存 runner hash、receipt seal、環境 SHA、原始命令及結果。

**驗收適用邊界：** 依12/20已合併分級政策：資料來源SIMULATED/LIVE與驗收Tier分開。未明標層級的舊任務仍預設Tier 2；原owner依既有流程標記Tier 1並交verify_automated收據後，可採AI多角色、API/DB及瀏覽器技術驗收，無須Human/Ops逐項簽核。本文件不更改任務Tier、來源批准或正式環境授權。Tier 2 Production cutover／GO、CANARY/FULL與憑證等仍依具名批准。

**可驗收的完成條件：**

- 六組逐一有操作、持久化讀回、audit、worker 終態與重試/重啟證據；缺任一步即未完成。
- 403/404 必須能證明對應權限或存在性控制，不能單憑404就當跨租戶隔離成功。
- 報告分別標示資料來源=SIMULATED、執行環境、執行方式與驗收範圍，不冒稱真實營運準確率或 production GO。
- 6條實際HTTP/UI流程各有寫入ID、同範圍GET與audit讀回，且無跨租戶/店污染。
- 角色驗證、PriceOps action reason與模型/來源版本可逐筆追溯。
- SIMULATED工程驗收與LIVE/UAT/GO分開，不能用dev-admin部署綠燈替代。
- 由正確角色執行匯出／核准，不放寬角色或自我核准；逐次收據保存 runner hash、receipt seal、環境 SHA、原始命令及結果。
- 七角色邀請/接受及 scope 檢查沿已合併共用規則；實際收據的身份與操作角色一致。
- 每條業務流程均有同筆持久化與 audit 讀回；完整旅程通過須有實跑收據，不能把程式合併當驗收。
- 模擬資料工程、Tier1 staging 自動多角色驗收、Tier2 production 人工核准依當前政策分列；原角色與正式核准信任邊界保持。
- 治理完成須同時有本次決策及本次 canonical evidence export；獨立匯出角色與批准角色依原規則分工。
- Growth／PriceOps 讀寫 header 與已驗證 activeRoleId 一致，適用使用者可操作、無權角色仍拒絕。
- 正式母卡的同版全六旅程收據通過後才結案；本地 runner 測試、PR body 的局部瀏覽器實測不代替全流程收據。
- SIMULATED 與 LIVE 的 exporter 准入前提須明示；不能修改來源標籤或放寬角色以取得通過。

**依賴：** W02、W03、W18、W19、W28

**驗證入口（交辦要求，本輪沒有執行產品測試）：**

- uv run --frozen pytest -q tests/e2e/test_live_business_journeys.py tests/e2e/test_live_e2e_gate.py tests/e2e/test_live_e2e_gate_dev_admin.py tests/e2e/test_live_journey_evidence_coverage.py
- 另用 delivery_toolchain/e2e/live_business_journeys.py CLI 對實際指定開發環境執行，保存原argv/exit/receipt；本行不是已執行收據

**收斂／刪除責任：** 沿用既有入口與共用規則；本卡完成時移除被取代的實作，保留必要的邊界檢查。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/pull/1930)；[來源2](https://github.com/alfloop-dev/odayplus/pull/1926)；[來源3](https://github.com/alfloop-dev/odayplus/pull/1960#issuecomment-7722659611)；[來源4](https://github.com/alfloop-dev/odayplus/pull/1982)；[來源5](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/shared/identity/invitation_provenance.py#L64)；[來源6](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/api/app/routes/priceops.py#L1691-L1714)；[來源7](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/priceops/domain/pricing.py#L351-L361)；[來源8](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/delivery_toolchain/e2e/live_business_journeys.py)；[來源9](https://github.com/alfloop-dev/odayplus/pull/1985)；[來源10](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/shared/identity/invitation_provenance.py#L130-L165)；[來源11](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/apps/api/app/routes/priceops.py#L1691-L1717)；[來源12](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/modules/priceops/domain/pricing.py#L351-L362)；[來源13](https://github.com/alfloop-dev/odayplus/pull/2001)；[來源14](https://github.com/alfloop-dev/odayplus/pull/1996)；[來源15](https://github.com/alfloop-dev/odayplus/pull/1998)；[來源16](https://github.com/alfloop-dev/odayplus/pull/1999)；[來源17](https://github.com/alfloop-dev/odayplus/blob/74e714383a2f8cede75c030bd84f307c09a551fb/delivery_toolchain/e2e/live_business_journeys.py)；[來源18](https://github.com/alfloop-dev/odayplus/blob/1e178ad8d36c83d65088a9a884a9b2ce0745f02a/apps/web/features/operator/growthViewModel.ts)；[來源19](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/docs/evidence/runtime/ODP-CORE-OPS-PROD-READINESS-PACK-001/tiered-acceptance-policy.md)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態


**原精確修補切片：**

- W21-PRICEOPS-AUDIT-REASON：PriceOps四個動作的audit保留真正理由。模擬六旅程的現用 API 阻塞。owned_paths 是建議切片，不是已登記任務；沿既有 PriceOps API/contract 測試補覆蓋，避免先杜撰不存在的測試路徑。

<a id="w22"></a>

### W22｜驗收已存在的治理、通知、附件與正式視覺操作

**優先級／責任：** P1／Web QA / 治理產品 / 維運。

**接回任務：** `ODP-P10-REMOTE-VISUAL-APPROVAL-001`。

**查核日期：** 2026-12-20（Asia/Taipei）；本卡限定更新，原條件與歷史保留。

**現況：** F11 #1433 在 12/20 更新了非平台管理員 Staging 實際瀏覽器驗收：已完成邀請／接受、首次登入改密碼、bootstrap來源與零fixture核對，擷取18/21張（6條路由×390/1024/1440）。Issue仍blocked，尚無獨立正式核准。#1997 有窄版導覽／搜尋焦點的原產品修正與本機瀏覽器回歸候選，仍open未合併。

**未完成內容與原因：** F11 尚缺可讀 /intake/<id> 造成的3張畫面、radar/listings同像素的頁籤內容對照、release-identity冷啟動504後同版身份讀回，以及作者之外 reviewer 正式結論。#1997 本機合成瀏覽器測試不取代遠端 F11；五類治理／通知／附件能力的其餘原驗收要求保留。 依原任務Tier政策，未明標任務仍為Tier 2；如原owner明標Tier 1，才按既有規則使用AI收據。本次文件不改Tier，18/21紀錄不等於任一Tier已通過。 政策第7層宣稱runtime_env分級與tier1_non_production稽核；實際feature_flags.py沒有兩者，enable assisted_intake_v1_read仍無條件呼叫require_intake_flag_activation():189。#2001未修改此檔。

**證據層級：** REMOTE_VISUAL_PROGRESS_REPORTED_IN_ISSUE_1433; PR_CANDIDATE_PATCH_READ; NO_NEW_BROWSER_OPERATION；不是原生任務結案或發布核准。

**唯一入口與實作 owner：** UserRoleManagementController / FeatureFlagsAdminWorkspace / ModelReleaseController / ShellNotificationCenter / 原附件 API → 各既有 owner

**檔案範圍（含必要測試）：**

- [apps/web/features/operator](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator)
- [apps/web/features/shell](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/shell)
- [modules/notifications](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/modules/notifications)
- `docs/evidence/operator_console_r7_remote_visual_approval.json (原任務待產生收據)`（沿原 owner 與候選範圍；不代表已部署）。
- [tests/visual](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/tests/visual)
- [apps/web/src/app/operator/operator-layout.css](https://github.com/alfloop-dev/odayplus/blob/724b932684ab6ef6881b7c7af08cc2d31859377c/apps/web/src/app/operator/operator-layout.css)
- [tests/e2e/operator-shell-layout.spec.ts](https://github.com/alfloop-dev/odayplus/blob/724b932684ab6ef6881b7c7af08cc2d31859377c/tests/e2e/operator-shell-layout.spec.ts)

**實作工作：**

1. 沿原 Network 路由/頁籤 owner 確認 ?tab=radar 與 ?tab=listings 是否應呈現不同內容；保存URL、實際頁籤與畫面對照，依實際缺陷修原入口。
2. 先按原owner已明列的Tier完成F11：Tier 2補可讀Intake及21/21；Tier 1若缺Intake資料可按政策附reason列na_routes，但核心18槽、同版身份與自動驗證收據仍必須完整。
3. 讀回 Web/API release identity，釐清記錄的 cold-start504；同版證據齊備後才提交正式 F11 結論。
4. 原 #1997／ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-2 完成獨審及必要 CI 後，沿原七路由與三寬度遠端複驗；焦點可達性與頁面滾動保持使用現有導覽。
5. 原owner先確認並明列本卡適用Tier：未明標仍按Tier 2；只有原owner按既有流程明標Tier 1時才採相應AI收據，文件不得自行降級或代簽。
6. 五類既有治理／通知／附件驗收仍按原owner逐項完成，通知delivery與附件原始binary/hash/權限/大小/到期拒絕不由截圖替代。
7. 沿既有flag/approval/configuration_version/tenant scope與Intake owner核對落地，分清已定政策與尚未實作。
8. 保留雙管理員核准、同版scope及稽核；Production仍驗require_intake_flag_activation；未接線flag所有環境仍拒絕。

**驗收適用邊界：** 依12/20已合併分級政策：資料來源SIMULATED/LIVE與驗收Tier分開。未明標層級的舊任務仍預設Tier 2；原owner依既有流程標記Tier 1並交verify_automated收據後，可採AI多角色、API/DB及瀏覽器技術驗收，無須Human/Ops逐項簽核。本文件不更改任務Tier、來源批准或正式環境授權。Tier 2 Production cutover／GO、CANARY/FULL與憑證等仍依具名批准。 原卡21/21、正式approved與人工結論適用Tier 2；Tier 1須automated_approved、真實非platform_admin業務帳號、Web/API/expected同40碼SHA、零fixture/console errors/overflow、有效截圖hash及像素。僅無資料的/intake/:intakeId可附reason列na_routes，核心18槽不能省略。18/21既有紀錄本身不等於任一Tier已通過。

**可驗收的完成條件：**

- 現有功能每項有真 API/持久化/audit 與失敗重試證據，不重建第二套管理台。
- 通知 inbox 成功和 Email/Webhook 等實際投遞各自有收據，未投遞不標已送達。
- F11 21 個截圖位置和當版資料一致；工程測試不代替具名正式視覺結論。
- 7 routes×3 widths、VDC-001~005、同session與同部署SHA證據完整。
- 5類既有能力有完整實際操作、持久化與拒絕案例；原檔非只有名稱。
- F11 七條路由分別在 390／1024／1440 viewport 操作並保存 21 張同版畫面；附件沿原 API 驗原始 binary、下載 hash、權限、大小限制及到期拒絕。
- 21/21張畫面與七條REQUIRED_VISUAL_ROUTES完整，Intake detail有可讀的同範圍實體。
- radar/listings路由、頁籤與內容有明確對照；同版release identity成功讀回，失敗紀錄不得刪除假裝未發生。
- 窄版鍵盤Tab/Shift+Tab能到達所有合法導覽，焦點完整可見且可命中；不因移動頁首焦點而改變整頁滾動位置。
- 原獨立reviewer給出正式視覺結論；本機合成測試或自述JSON不作正式核准。
- 任務Tier、允許的驗收證據種類與正式收據一致；18/21局部紀錄、本機回歸與新文件均不直接算Tier通過。
- 分級政策與既有 DurableFeatureFlagRegistry / Intake release governance owner行為一致，適用及拒絕情境可驗；未完成實作不因政策文件宣稱而認列已交付。

**依賴：** W25

**驗證入口（交辦要求，本輪沒有執行產品測試）：**

- npm run typecheck --workspace=@oday-plus/web
- 依原 #1433 strict visual receipt checker 與實際 REQUIRED_VISUAL_ROUTES 執行；不得自造核准 JSON

**收斂／刪除責任：** 已實作的五項 MUST 管理/通知/附件能力先驗收，失敗才修原 owner；FeatureFlagGuard 孤立檔已隨 W27／PR #1963 於12/17合併刪除；全 UI 是否依旗標守門仍須逐項驗收。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/issues/1433)；[來源2](https://github.com/alfloop-dev/odayplus/pull/1953)；[來源3](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/StoreOpsWorkflowDialogs.tsx)；[來源4](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/governance/CanonicalEvidencePanel.tsx)；[來源5](https://github.com/alfloop-dev/odayplus/pull/1997)；[來源6](https://github.com/alfloop-dev/odayplus/blob/724b932684ab6ef6881b7c7af08cc2d31859377c/apps/web/features/operator/OperatorConsole.tsx)；[來源7](https://github.com/alfloop-dev/odayplus/blob/724b932684ab6ef6881b7c7af08cc2d31859377c/apps/web/src/app/operator/operator-layout.css)；[來源8](https://github.com/alfloop-dev/odayplus/blob/724b932684ab6ef6881b7c7af08cc2d31859377c/tests/e2e/operator-shell-layout.spec.ts)；[來源9](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/docs/evidence/runtime/ODP-CORE-OPS-PROD-READINESS-PACK-001/tiered-acceptance-policy.md)；[來源10](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/shared/infrastructure/persistence/feature_flags.py#L173-L193)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

**五項既有能力：**

| 原任務 | 既有 owner | 剩餘驗收 |
|---|---|---|
| ODP-CAP-USER-ROLE-UI-001 | UserRoleManagementController | 既有users/roles/invite/status/audit API的部署版角色scope/停用驗收；不新增帳號CRUD |
| ODP-CAP-FEATURE-FLAG-UI-001 | FeatureFlagsAdminWorkspace/featureFlagsAdapter與後端FeatureFlag registry | 管理已實作；驗UI/API/job對同一config版本停用一致，不新增UI私有規則 |
| ODP-CAP-MODEL-RELEASE-UI-001 | ModelReleaseController/LearningHubService | 用實際model/dataset/alias讀回驗release/monitor/rollback；與W20共用同一原owner |
| ODP-CAP-NOTIFICATION-DELIVERY-001 | ShellNotificationCenter/NotificationService | inbox/ack/preferences與實際delivery receipt分別驗收，失敗重試與收件scope明確 |
| ODP-CAP-TASK-ATTACHMENTS-001 | SurveyEvidenceWork/FranchiseeActions與原attachment API | 原始binary保存/下載/hash/權限讀回，既有功能不重新開發；大小限制與到期拒絕均有正反例 |

**12/20 政策落地切片：**

- W22-TIER1-INTAKE-FLAG：政策第7層宣稱runtime_env分級與tier1_non_production稽核；實際feature_flags.py沒有兩者，enable assisted_intake_v1_read仍無條件呼叫require_intake_flag_activation():189。#2001未修改此檔。 原owner：既有 DurableFeatureFlagRegistry / Intake release governance owner。

<a id="w23"></a>

### W23｜完成 Intake 遷移證據後退役被取代的 operator 寫入路徑

**優先級／責任：** P1／Intake / Listing / 身分與資料遷移。

**接回任務：** 沿原 owner 與現役任務去重接回；本文件未新增派工。

**查核日期：** 2026-12-20（Asia/Taipei）；本卡限定更新，原條件與歷史保留。

**現況：** #1968 已於 2026-12-16 06:29:15 Asia/Taipei 合併，無網址人工進件沿原表單與同案補錄/回執恢復。仍不能以此當作 backfill/reconciliation/shadow/canary/rollback核准全部通過，native/operator皆有caller。原runbook明列若干browser/真人/rollout仍待驗；禁止直接整包刪legacy。 12/20另定向核對分級政策與現用flag owner；本次未重跑遷移或正式切換。

**未完成內容與原因：** #1968已接通無網址人工進件與同案補錄；剩餘是既有runbook的backfill/reconciliation/shadow/canary/rollback與真人驗收，不是再寫一套表單。整批來源PG驗證保留1件政策時限逾時（單獨原時限重跑通過）。 政策第7層宣稱runtime_env分級與tier1_non_production稽核；實際feature_flags.py沒有兩者，enable assisted_intake_v1_read仍無條件呼叫require_intake_flag_activation():189。#2001未修改此檔。

**證據層級：** PRIOR_AUDIT_PLUS_TARGETED_TIER_POLICY_SOURCE_RECHECK；不是原生任務結案或發布核准。

**唯一入口與實作 owner：** NetworkListingService + assisted_intake.py；canonical Intake → case/decision → IdentityExecutionService → 同一 canonical repository/job/audit

**檔案範圍（含必要測試）：**

- [docs/operations/ODAY_PLUS_ASSISTED_LISTING_INTAKE_MIGRATION_ROLLOUT_RUNBOOK.md](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/docs/operations/ODAY_PLUS_ASSISTED_LISTING_INTAKE_MIGRATION_ROLLOUT_RUNBOOK.md)
- [modules/opsboard/application/network_listings.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/opsboard/application/network_listings.py)
- [modules/external_data/application/assisted_intake.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/external_data/application/assisted_intake.py)
- [apps/api/app/routes/canonical_intakes.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/api/app/routes/canonical_intakes.py)
- [shared/infrastructure/persistence/factory.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/shared/infrastructure/persistence/factory.py)
- [apps/worker/oday_worker/handlers.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/worker/oday_worker/handlers.py)
- [apps/web/features/operator/network/intake](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/intake)

**實作工作：**

1. 以 runbook current implementation ownership 作唯一責任表，列每個現用 API/UI/worker、資料表、flag、來源/人工作業入口。
2. 沿原 migration 做 backfill/reconciliation/shadow/canary，核對案件、Listing/Property/Candidate/revision、人工提議、audit與job一致。
3. 相同 intake 重送、來源變更、版本競爭、未知回應與重啟沿原 idempotency/CAS/transaction處理；不要新增 matcher 或雙寫旁路。
4. 有原核准切換與回滾證據後，在同 PR 移除被取代 caller、route/flag/config、舊保存 adapter與對應過時測試，保留歷史證據。
5. 沿既有flag/approval/configuration_version/tenant scope與Intake owner核對落地，分清已定政策與尚未實作。
6. 保留雙管理員核准、同版scope及稽核；Production仍驗require_intake_flag_activation；未接線flag所有環境仍拒絕。

**可驗收的完成條件：**

- 每種 URL/人工/no-URL/source intake 都能回到同一案件與身份 owner，沒有同案兩個 writer。
- 舊寫入完全無現用 caller/待處理job，backfill與核對分母完整後才刪；回滾窗口需求明列。
- 新的 HTTP/UI/worker 流程皆讀回相同終態與audit，必要授權/來源/版本檢查未因去重被刪。
- 分級政策與既有 DurableFeatureFlagRegistry / Intake release governance owner行為一致，適用及拒絕情境可驗；未完成實作不因政策文件宣稱而認列已交付。

**依賴：** W21

**驗證入口（交辦要求，本輪沒有執行產品測試）：**

- 沿 runbook 對應既有 canonical intake / identity SQL / worker / UI suites 選受影響測試；交 migration count/hash、shadow 差異、canary及rollback收據

**收斂／刪除責任：** 退役要刪實際不用的舊程式與註冊，不留永遠雙寫或靜默 fallback；未達切換條件仍保留有 caller 的路徑。

**已讀依據：** [來源1](../../operations/ODAY_PLUS_ASSISTED_LISTING_INTAKE_MIGRATION_ROLLOUT_RUNBOOK.md)；[來源2](https://github.com/alfloop-dev/odayplus/pull/1968)；[來源3](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/docs/evidence/runtime/ODP-CORE-OPS-PROD-READINESS-PACK-001/tiered-acceptance-policy.md)；[來源4](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/shared/infrastructure/persistence/feature_flags.py#L173-L193)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態


**12/20 政策落地切片：**

- W22-TIER1-INTAKE-FLAG：政策第7層宣稱runtime_env分級與tier1_non_production稽核；實際feature_flags.py沒有兩者，enable assisted_intake_v1_read仍無條件呼叫require_intake_flag_activation():189。#2001未修改此檔。 原owner：既有 DurableFeatureFlagRegistry / Intake release governance owner。

<a id="w24"></a>

### W24｜退役 frozen external producer，保留必要舊 job 終態處理

**優先級／責任：** P1／產品整合 / EMGI cutover。

**接回任務：** 沿原 owner 與現役 task registry 去重後接回；本文件未新增派工。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** ExternalIngestionService仍在create_app組裝，external-fetch handler刻意保留給舊job終態拒絕；共用cutover mode尚須實際切換/queue drain/rollback證據。frozen不是無caller，不能直接刪。

**未完成內容與原因：** frozen 不是 zero caller。main仍組 ExternalIngestionService，三個入口共用 cutover；external-fetch 註冊是讓舊 job 一次明確拒絕，防止 unknown-job 不斷重試。

**證據層級：** STATIC_CODE_AND_REPO_TREE_NO_NEW_RUNTIME；不是原生任務結案宣告。

**唯一入口與實作 owner：** resolve_cutover_mode/legacy_external_fetch_enabled 是 API、scheduler、worker 的共用開關；新讀取沿 DataPlatformClient/MarketDataFacade

**檔案範圍（含必要測試）：**

- [modules/external_data/application/market_data_facade.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/external_data/application/market_data_facade.py)
- [modules/external_data/providers](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/modules/external_data/providers)
- [modules/external_data/connectors](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/modules/external_data/connectors)
- [modules/external_data/workers](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/modules/external_data/workers)
- [services/provider-gateway](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/services/provider-gateway)
- [apps/api/oday_api/main.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/api/oday_api/main.py)
- [apps/worker/oday_worker/handlers.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/worker/oday_worker/handlers.py)
- [docs/design/emgi/v0.4.1/LEGACY_EXTERNAL_DATA_DISPOSITION.yaml](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/docs/design/emgi/v0.4.1/LEGACY_EXTERNAL_DATA_DISPOSITION.yaml)

**實作工作：**

1. 先完成 W09/W32 真 published data 替代，對照每項 legacy能力、資料範圍、geocoder 與 rollback用途。
2. 讀 queue 與部署版本，處理舊 external-fetch 未完成工作；必要時保留明確終止的 tombstone，而不是無限制重試。
3. 按照既有 cutover 完成新舊讀回/範圍/新鮮度/拒絕比較，再移除失去 caller 的 producer及credential/config/deploy引用。
4. 同步更新 LEGACY_EXTERNAL_DATA_DISPOSITION、code boundary inventory與受影響測試，不放寬整體 gate，也不修改舊證據快照。

**可驗收的完成條件：**

- 新的 source job 只在 DPF/Collector 執行，產品 API/worker/scheduler 不再具有第二套抓取。
- 舊 queue 仍有明確終態，沒有刪 handler 後形成重試風暴；rollback責任已完成或有明確保留期限。
- 文件列出實刪檔、刪前caller、替代入口、配置/註冊清理及回歸，不能只在 README 標 deprecated。

**依賴：** W11、W32

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- python3 delivery_toolchain/governance/check_code_boundaries.py
- 依現有 cutover/worker/scheduler/provider disposition 套件驗證替代路徑與舊job終態

**收斂／刪除責任：** 本卡才負責安全移除仍在使用的 legacy；本次死碼清理沒有擅自關閉 cutover 或刪授權閘門。

**已讀依據：** [來源1](../../design/emgi/v0.4.1/LEGACY_EXTERNAL_DATA_DISPOSITION.yaml)；[來源2](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/api/oday_api/main.py)；[來源3](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/worker/oday_worker/handlers.py)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w25"></a>

### W25｜讓 SSR 與 BFF 共用同一服務身分規則

**優先級／責任：** P0／Web/BFF / API 平台。

**接回任務：** 沿原 owner 與現役任務去重接回；本文件未新增派工。

**查核日期：** 2026-12-20（Asia/Taipei）；本卡限定更新，原條件與歷史保留。

**現況：** #1998 PR 報告在 Dev 1e1a353a 的 VM Chromium 已重現 /franchisee SSR403、同使用者BFF200，根因為SSR缺Cloud Run服務身分。候選沿既有 resolveGoogleMetadataIdentityToken 加入服務token及fail-closed處理，尚未合併。PR記錄typecheck及5組228個測試通過；當前head CI仍在執行。

**未完成內容與原因：** 修正尚未進dev；原 W25 franchisee與MarketIntelligence兩個SSR呼叫端、BFF既有行為、身份取得失敗與跨session隔離，仍要在同一候選／部署版驗證。PR中的局部live重現不能當修正後遠端驗收。

**證據層級：** PR_REPORTS_LIVE_REPRODUCTION; PATCH_CONFIRMS_EXISTING_RESOLVER_REUSE; CANDIDATE_NOT_MERGED; NEW_HEAD_CI_RUNNING；不是原生任務結案或發布核准。

**唯一入口與實作 owner：** getServerApiClient 保留 server component API；服務身分由既有 cloudRunIdentity resolver 與 proxy header rules 提供；proxyApiRequest 保留 HTTP/cookie責任

**檔案範圍（含必要測試）：**

- [apps/web/src/lib/api/client.ts](https://github.com/alfloop-dev/odayplus/blob/1e178ad8d36c83d65088a9a884a9b2ce0745f02a/apps/web/src/lib/api/client.ts)
- [apps/web/src/lib/auth/proxy.ts](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/src/lib/auth/proxy.ts)
- [apps/web/src/lib/auth/cloudRunIdentity.ts](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/src/lib/auth/cloudRunIdentity.ts)
- [apps/web/src/lib/auth/__tests__/proxy.test.ts](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/src/lib/auth/__tests__/proxy.test.ts)
- [apps/web/src/app/franchisee/page.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/src/app/franchisee/page.tsx)
- [apps/web/src/features/market-intelligence/MarketIntelligencePanel.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/src/features/market-intelligence/MarketIntelligencePanel.tsx)
- [apps/web/src/lib/api/__tests__/client.test.ts](https://github.com/alfloop-dev/odayplus/blob/1e178ad8d36c83d65088a9a884a9b2ce0745f02a/apps/web/src/lib/api/__tests__/client.test.ts)

**實作工作：**

1. 沿原 #1998／ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001 候選完成審查與必要CI，不再新建身份client。
2. 在同一候選上覆蓋 franchisee 與 MarketIntelligence 兩個實際SSR caller，並核對既有BFF session/cookie行為。
3. 正式private API環境對同一使用者比較SSR與BFF；保存同版SHA、範圍及回應結果。
4. 缺audience或服務身分取得失敗保持unavailable，服務token留在伺服器端；登出換帳與並行request隔離按原驗收保留。

**可驗收的完成條件：**

- 同一使用者SSR與BFF讀同範圍資料，原API仍執行user/tenant/action授權。
- 缺服務設定/身分拒絕在既有邊界可診斷，secret未流向前端。
- 至少 franchisee與MarketIntelligence實際SSR流程有回歸，既有BFFsession行為保持。
- 同一使用者在private API的SSR/BFF讀取結果與授權範圍一致，兩個SSR caller均有證據。
- 修正後指定部署的驗收收據與PR測試收據分別記載；後端權限、租戶驗證及feature flag不因修復而放寬。

**依賴：** 沿原任務與owner接續。

**驗證入口（交辦要求，本輪沒有執行產品測試）：**

- npm run typecheck --workspace=@oday-plus/web
- npm run test --workspace=@oday-plus/web -- src/lib/auth/__tests__/proxy.test.ts

**收斂／刪除責任：** 收斂共有身份規則，不合併不同 HTTP 職責。新增共享 helper 只有在兩個真實 caller 同次接入並刪除重複規則時才成立。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/src/lib/api/client.ts)；[來源2](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/src/lib/auth/proxy.ts)；[來源3](https://github.com/alfloop-dev/odayplus/pull/1998)；[來源4](https://github.com/alfloop-dev/odayplus/blob/1e178ad8d36c83d65088a9a884a9b2ce0745f02a/apps/web/src/lib/api/client.ts)；[來源5](https://github.com/alfloop-dev/odayplus/blob/1e178ad8d36c83d65088a9a884a9b2ce0745f02a/apps/web/src/lib/api/__tests__/client.test.ts)；[來源6](https://github.com/alfloop-dev/odayplus/actions/runs/50642048048)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w26"></a>

### W26｜後續接真實營運資料校準與正式 full 產品驗收

**優先級／責任：** P2／產品 / ML / SRE / 業務驗收。

**接回任務：** 沿原 owner 與現役 task registry 去重後接回；本文件未新增派工。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** 真實營業資料、真實店型成效與商用準確率校準仍屬後續階段；本輪維持 SIMULATED 營業資料的既定工程目標，不以未接真實 POS 判未完成。

**未完成內容與原因：** 目前仍缺本階段 W21 的實際六旅程與 W32 的真外部資料鏈證據；真實營運模型校準須於後續資料接入階段另驗。不得把本階段工程成果宣稱商用準確率或 full production 驗收。

**證據層級：** FUTURE_REAL_BUSINESS_CALIBRATION_SEPARATE_FROM_SIMULATED_ENGINEERING；不是原生任務結案宣告。

**唯一入口與實作 owner：** 現有 Integration/backfill → 同一 model-ready/training/registry → 原 release/admission/UAT/監控/rollback

**檔案範圍（含必要測試）：**

- [product_ops/data_platform](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/product_ops/data_platform)
- [product_ops/modeling](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/product_ops/modeling)
- [modules/learninghub](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/modules/learninghub)
- [delivery_toolchain/e2e](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/delivery_toolchain/e2e)
- [docs/release/RELEASE_GATE_CHECKLIST.md](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/docs/release/RELEASE_GATE_CHECKLIST.md)
- [docs/design/ODP_CORE_OPS_RELEASE_PROFILE.md](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/docs/design/ODP_CORE_OPS_RELEASE_PROFILE.md)

**實作工作：**

1. 在本階段完成後，沿既有資料契約接實際營運資料，建立完整性/隱私/時間/來源與量測對帳；不重建另一套生產模型pipeline。
2. 用真實留出期間/商圈做基線比較、校準、漂移、區間覆蓋、實際干預效果與估值回歸。
3. 對 exact artifact/SHA/環境/profile 執行原release與角色UAT，檢查通知/模型/來源 freshness、備份還原及rollback。
4. 明列核心營運、開發模擬、完整產品三種驗收結論；需要具名接受的結果由真正owner記錄。

**可驗收的完成條件：**

- 真實資料回歸與品質結論有獨立時間切分/分母/證據；不把SIMULATED結果改標真實。
- full profile各gate有同版依據，來源、模型與業務role UAT均可追溯。
- 故障/回滾/還原在指定環境實作驗證，既有core-ops範圍清楚保留。

**依賴：** W20、W21、W22、W29、W32

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- 依 docs/release/RELEASE_GATE_CHECKLIST.md 的當版profile執行，不重用另一SHA或profile的收據

**收斂／刪除責任：** 本項為未來驗收邊界，不能回頭要求本階段先取得真實營業資料才做功能，也不建立新的准入流程。

**已讀依據：** [來源1](../../design/ODP_CORE_OPS_RELEASE_PROFILE.md)；[來源2](https://github.com/alfloop-dev/odayplus/pull/1930)；[來源3](https://github.com/alfloop-dev/oday-data-platform/pull/86)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w27"></a>

### W27｜移除無 caller 的舊元件、第二套前端狀態與廢 helper

**優先級／責任：** P0／本次交付：Web / 後端整合。

**接回任務：** 沿原 owner 與現役任務去重接回；本文件未新增派工。

**查核日期：** 2026-12-20（Asia/Taipei）；本卡限定更新，原條件與歷史保留。

**現況：** PR #1963 已於 12/17 20:06 台北合併至 dev，merge 87d08723c1e4；原廢碼清理與36卡／12/16報告已進版本控制主開發分支。舊『Draft未合併／待送審』屬12/16歷史狀態。

**未完成內容與原因：** 清理的合併階段已完成；本輪未逐檔重新執行產品或現場驗收。仍有caller的Intake／frozen producer遷移與退役繼續歸W23／W24，不把合併清理擴成全部入口收斂已完成。

**證據層級：** MERGED_TO_DEV; NO_NEW_CODE_TEST_OR_RUNTIME_PROBE；不是原生任務結案或發布核准。

**唯一入口與實作 owner：** 保留現行 OperatorConsole、AVMDealRoomWorkspace、canonical candidate_features、assemble_zone_absorption、format_conversion _optional_money

**檔案範圍（含必要測試）：**

- `apps/web/features/operator/adapters.ts (刪除)`（沿原 owner 與候選範圍；不代表已部署）。
- `apps/web/features/operator/state.ts (刪除)`（沿原 owner 與候選範圍；不代表已部署）。
- `apps/web/features/operator/policy.ts (刪除)`（沿原 owner 與候選範圍；不代表已部署）。
- [apps/web/features/operator/index.ts](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/index.ts)
- `apps/web/src/components/ClientApprovalForm.tsx (刪除)`（沿原 owner 與候選範圍；不代表已部署）。
- `apps/web/src/components/ClientCreateCaseButton.tsx (刪除)`（沿原 owner 與候選範圍；不代表已部署）。
- `apps/web/src/components/ClientRetryButton.tsx (刪除)`（沿原 owner 與候選範圍；不代表已部署）。
- `apps/web/src/components/OfflineIndicator.tsx (刪除)`（沿原 owner 與候選範圍；不代表已部署）。
- [modules/heatzone/application/absorption_inputs.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/heatzone/application/absorption_inputs.py)
- [modules/opsboard/application/network_scoring.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/opsboard/application/network_scoring.py)
- [modules/site_economics/domain/format_conversion.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/site_economics/domain/format_conversion.py)
- [tests/domain/test_canonical_measurement_nullable.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/domain/test_canonical_measurement_nullable.py)
- `apps/web/src/lib/feature-flags/FeatureFlagGuard.tsx (刪除)`（沿原 owner 與候選範圍；不代表已部署）。
- `apps/web/src/components/DataSourceBadge.tsx (刪除)`（沿原 owner 與候選範圍；不代表已部署）。
- `apps/web/src/components/__tests__/DataSourceBadge.test.tsx (刪除)`（沿原 owner 與候選範圍；不代表已部署）。
- `apps/web/features/operator/network/intake/intakeFreshness.ts (刪除)`（沿原 owner 與候選範圍；不代表已部署）。
- [apps/web/features/operator/network/intake/index.ts](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/intake/index.ts)
- [apps/web/features/operator/network/intake/__tests__/IntakeProcessingDetail.test.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/intake/__tests__/IntakeProcessingDetail.test.tsx)

**實作工作：**

1. 引用#1963合併SHA與原驗收證據，將清理的開發合併階段標為已交付；不重刪同一批程式。
2. W23/W24/W33/W34保留現用caller與切換驗收，必要退役依原owner完成。

**驗收適用邊界：** 原清理PR已合併，以下原驗收保留為歷史與回歸依據；本次續篇只更新文件。是否另有新候選需審查依現行Tier0/高風險範圍及repo必要CI判定，不重開已合併清理任務。

**可驗收的完成條件：**

- 本PR有實際刪碼差異，沒有新增替代框架或改動有效角色/租戶/來源驗證。
- 刪後不存在指向已刪程式的active import/註冊；舊證據文件可保留歷史引用。
- 相關測試與靜態審查結果、排除範圍明列於清理收據，不自稱全repo已無任何死碼。
- 正式 task-review-gate、必要 CI 與合併 SHA 可追溯；不以本次文件交叉複查代簽 canonical review。
- 無新 caller 被刪；原本必要的租戶、來源、服務身分與資料語意檢查保留。
- 清理合併SHA與原PR可追溯；歷史『尚未合併』只保留為當時快照。
- 有現用caller的入口依遷移/切換證據退役，不因清理已merged直接刪除。

**依賴：** 沿原任務與owner接續。

**驗證入口（交辦要求，本輪沒有執行產品測試）：**

- npm run typecheck --workspace=@oday-plus/web
- python3 delivery_toolchain/governance/check_code_boundaries.py
- git diff --check

**收斂／刪除責任：** 不把必要權限檢查視為重複；不把需要接線的功能視為已廢棄；也不因需求仍存在就保留已被取代且沒有caller的另一套實作。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/pull/1963)；[來源2](https://github.com/alfloop-dev/odayplus/actions/runs/49696297133)；[來源3](https://github.com/alfloop-dev/odayplus/actions/runs/49696296872)；[來源4](https://github.com/alfloop-dev/odayplus/actions/runs/49696296865)；[來源5](https://github.com/alfloop-dev/odayplus/commit/87d08723c1e425d41695e71c08032598628f5185)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w28"></a>

### W28｜補齊營收、費用單位量、客服主題、設備停機四個營運維度

**優先級／責任：** P0／ForecastOps / StoreOps / 前端 / 資料工程。

**接回任務：** 沿原 owner 與現役 task registry 去重後接回；本文件未新增派工。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** 固定dev _LIGHT_SOURCES只有demand=forecastops.alerts；operations/staffing/margin均None。Forecast預設policy仍只宣告sitescore_gap_ratio。程式明確區分4種alert severity與StoreOps燈號。

**未完成內容與原因：** 使用者要的營收、費用單位量、客服主題、設備停機四個營運維度尚未全部有producer與一致UI定義；四個顏色不等於四個指標。

**證據層級：** 程式：1個producer存在，另外3個明確缺失；執行環境：完整四維情境未驗；模型品質：不可把四種嚴重度說成四燈業務已完成；不是原生任務結案宣告。

**唯一入口與實作 owner：** 原 source events → ForecastOps/指標producer → 既有 policy registry → project_store_ops_state → DurableStoreOpsRepository → 原issues/tasks/四燈UI

**檔案範圍（含必要測試）：**

- [modules/forecastops/domain/forecasting.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/forecastops/domain/forecasting.py)
- [modules/opsboard/application/store_ops_materializer.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/opsboard/application/store_ops_materializer.py)
- [modules/opsboard/application/store_ops_forecast.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/opsboard/application/store_ops_forecast.py)
- [apps/web/features/operator/DesignAlignedWorkspaces.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/DesignAlignedWorkspaces.tsx)
- [apps/web/features/operator/StoreOpsForecastSection.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/StoreOpsForecastSection.tsx)
- [modules/intervention/application/workflow.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/intervention/application/workflow.py)
- [tests/integration/test_store_ops_current_forecast.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_store_ops_current_forecast.py)

**實作工作：**

1. 在現有contract/policy固定四維、單位、分母、觀測窗、門檻、unknown與來源mapping。
2. 營收沿現有forecast；成本/服務量、客服事件、設備起迄先用同批模擬資料供給三個缺producer。
3. 同一materializer→issue→intervention→報表讀回來源/版本/coverage；重放不重建task。

**可驗收的完成條件：**

- 每維都有正常、異常、缺資料、分母零/缺訊、遲到與恢復的模擬案例，四維可獨立觸發且互不冒充。
- 事件→policy→燈號/issue→任務→回填可追溯；關閉issue不被下次materialize覆寫。
- 不等待真POS/客服資料即可做工程驗收；也不把seed裡CS Intent 91%文案當已訓練證據。
- 四維都有可查計算與原始事件；沒資料顯unknown不可顯綠。
- 畫面、明細、告警與匯出共用同一定義，單一處置owner。

**依賴：** W01

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- uv run --frozen pytest -q tests/integration/test_store_ops_current_forecast.py tests/integration/test_forecastops_alerts.py
- npm run test --workspace=@oday-plus/web -- features/operator/__tests__/StoreOpsForecastSection.test.tsx

**收斂／刪除責任：** 沿原policy及issue owner補producer，UI不另外計算另一套燈號，禁止建立第二個告警系統。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/opsboard/application/store_ops_materializer.py#L56-L67)；[來源2](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/forecastops/domain/forecasting.py#L140-L168)；[來源3](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/StoreOpsForecastSection.tsx)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w29"></a>

### W29｜補齊可交付的預測、選址與估值報告及原始附件

**優先級／責任：** P1／產品報告 / AVM / 治理匯出 / Web。

**接回任務：** 沿原 owner 與現役任務去重接回；本文件未新增派工。

**查核日期：** 2026-12-20（Asia/Taipei）；本卡限定更新，原條件與歷史保留。

**現況：** #1999 有治理正式證據匯出接回既有 GeneralSiteScoreExportFactory／受治理留存服務的候選；其scope為有完整來源可證明的SiteScore決策JSON（decision_log/audit）。已加入隔離SQLite正式API重啟讀回／冪等／audit與留存測試，但PR仍open，head3e5aade的CI product總gate失敗。

**未完成內容與原因：** #1999 的product-lint-unit(0)/(1)及product-api-contract失敗待原owner修復；尚未合併與母卡遠端複驗。該候選明確不支援PDF/CSV、非SiteScore模組及其他未映射內容，不能視為完整預測／估值／原始附件報告已交付。W29原AVM附件provider與完整報告內容缺口保留。

**證據層級：** PR_CANDIDATE_PATCH_AND_CI_READ; ISOLATED_TEST_CODE_EXISTS; NO_NEW_RUNTIME_RUN; CI_FAILED；不是原生任務結案或發布核准。

**唯一入口與實作 owner：** 原 CanonicalEvidencePanel/export owner + AVM retained export + 原附件owner；各workspace只選報表內容與版本

**檔案範圍（含必要測試）：**

- [apps/web/features/operator/StoreOpsForecastSection.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/StoreOpsForecastSection.tsx)
- [apps/web/features/operator/governance/CanonicalEvidencePanel.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/governance/CanonicalEvidencePanel.tsx#L251)
- [apps/web/features/operator/avm/AVMDealRoomWorkspace.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/avm/AVMDealRoomWorkspace.tsx#L139)
- [apps/web/features/operator/avm/avmDealRoomClient.ts](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/avm/avmDealRoomClient.ts)
- [modules/avm](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/modules/avm)
- [modules/opsboard/application/governance.py](https://github.com/alfloop-dev/odayplus/blob/3e5aade9fe5c0f09a6003a0abc109113f4cf7d55/modules/opsboard/application/governance.py)
- [apps/api/oday_api/main.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/api/oday_api/main.py)
- `apps/api/app/routes/operator.py`（沿原 owner 與候選範圍；不代表已部署）。
- `apps/api/app/routes/operator_modules/governance.py`（沿原 owner 與候選範圍；不代表已部署）。
- [tests/integration/test_operator_live_domain_modules.py](https://github.com/alfloop-dev/odayplus/blob/3e5aade9fe5c0f09a6003a0abc109113f4cf7d55/tests/integration/test_operator_live_domain_modules.py)

**實作工作：**

1. 沿原 #1999／DEV-FIX-3C0803795101B6E8 先處理目前CI首錯，以實際新SHA重新跑必要測試與獨立審查；本輪沒有判定失敗根因。
2. 按實際支援範圍把治理匯出委派既有GeneralSiteScoreExportFactory，沿同一retained export、audit及delivery狀態讀回；不要另建治理保存queue或metadata成功捷徑。
3. 接回 #1996 的獨立exporter與canonical runner契約，明列兩個入口的用途與同一export/decision/version/audit/delivery關聯。
4. 來源不明、非SiteScore、PDF/CSV或不支援章節維持明確拒絕；完整預測／選址／估值報告與AVM原始附件仍按W29原owner補內容及實際檔案。
5. 合併後在母卡指定環境驗證本次匯出、重啟、history/snapshot/audit、重送冪等、權限及未送達狀態；未送達不能標成可下載或已收件。

**可驗收的完成條件：**

- 同版UI/API/PDF/CSV/JSON對應數字一致，報告能辨SIMULATED與external observed資料。
- 原始附件能下載並核對hash；缺provider時維持unavailable而非空檔。
- 不另建第二個export queue、audit registry或PDF計算器；只擴原支援格式與內容。
- 下載的報告與畫面同版；缺資料標明，不產生假完整包。
- 原始附件實際可下載並核對hash；跨租戶、撤銷/過期依原policy拒絕。
- SiteScore JSON匯出可定位同一decision/version與本次export，重啟後history/snapshot/audit一致；不是只有metadata。
- 治理介面與canonical audit入口共用同一保存流程，不重複寫operator_domain_state的evidencePackages。
- 缺支援的格式/模組/來源維持unavailable，待支援內容逐一列入原W29；完整報告及原始附件仍需各自驗收。
- 必要CI、指定reviewer與同版遠端讀回完成後才認列該切片；不直接將W29整卡結案。

**依賴：** W13、W17、W28

**驗證入口（交辦要求，本輪沒有執行產品測試）：**

- npm run typecheck --workspace=@oday-plus/web
- 沿既有evidence export、AVM retained export與附件權限測試增加報告內容/版本對帳與實際檔案讀回

**收斂／刪除責任：** 沿用既有入口與共用規則；本卡完成時移除被取代的實作，保留必要的邊界檢查。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/governance/CanonicalEvidencePanel.tsx#L251)；[來源2](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/avm/AVMDealRoomWorkspace.tsx#L139)；[來源3](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/StoreOpsForecastSection.tsx)；[來源4](https://github.com/alfloop-dev/odayplus/pull/1999)；[來源5](https://github.com/alfloop-dev/odayplus/pull/1996)；[來源6](https://github.com/alfloop-dev/odayplus/blob/3e5aade9fe5c0f09a6003a0abc109113f4cf7d55/modules/opsboard/application/governance.py)；[來源7](https://github.com/alfloop-dev/odayplus/blob/3e5aade9fe5c0f09a6003a0abc109113f4cf7d55/tests/integration/test_operator_live_domain_modules.py)；[來源8](https://github.com/alfloop-dev/odayplus/actions/runs/50634331022)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w30"></a>

### W30｜補齊 ServiceOps 來源事件與處置回填，釐清 AI 客服通路邊界

**優先級／責任：** P1／營運產品 / Integration / 上游客服與IoT服務。

**接回任務：** 沿原 owner 與現役 task registry 去重後接回；本文件未新增派工。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** StoreOps issue/處置與客服/IoT evidence UI存在；fixturePresentation分支與來源未提供文案存在。governance seed仍有CS Intent上線/91%等固定示例，但這不能證明真實客服或IoT通路能力。

**未完成內容與原因：** 來源事件接收、上游設備/退款命令的真正執行結果、超時/不明結果與二進位回報附件未取得完整產品驗收。不能把UI選項或seed文案當外部客服/設備實際接通。

**證據層級：** 程式：處置UI與來源契約存在；未查到完整外部能力驗收；執行環境：此輪無上游設備/退款/客服系統操作；模型品質：固定seed準確率不是測量結果；不是原生任務結案宣告。

**唯一入口與實作 owner：** 既有 customer_service_case_event/machine_status_event → Integration → StoreOps issue → 原 Intervention/處置回報 → 上游結果讀回

**檔案範圍（含必要測試）：**

- [modules/integration](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/modules/integration)
- [modules/opsboard/application/store_ops.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/opsboard/application/store_ops.py)
- [modules/opsboard/application/store_ops_materializer.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/opsboard/application/store_ops_materializer.py)
- [apps/web/features/operator/StoreOpsWorkflowDialogs.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/StoreOpsWorkflowDialogs.tsx)
- [apps/web/features/operator/DesignAlignedWorkspaces.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/DesignAlignedWorkspaces.tsx)
- [modules/intervention](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/modules/intervention)

**實作工作：**

1. 由現有integration owner列清event ID、tenant/store/device/case、時間/重送契約，先以W01模擬事件跑通原接收路徑。
2. 命令申請/核准與上游回覆分開保存，超時或無回覆不顯示已完成。
3. 附件沿既有attachment owner接收內容，issue/command/result/audit可互查；能力狀態讀真實runtime可用性。
4. 若上游提供AI客服，明確交付介面及其驗收責任，不在ODay再造另一個LLM對話引擎。

**可驗收的完成條件：**

- 模擬事件建立對應營運案件、處置後結果可回填；重送不重複執行，跨店scope正確。
- 已發命令、已執行成功與結果未知在UI與audit可區分；不以fixture accuracy宣稱已訓練。
- 外部客服/IoT實際串接是否完成有獨立證據，沒有混進本輪模擬工程完成度。
- 模擬事件→既有issue→命令→回覆→audit完整可重放。
- timeout/unknown/reject不誤報成功；附件hash與內容可讀回。

**依賴：** W01、W28

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- 沿既有Integration event、StoreOps issue/triage/處置、Intervention及附件API測試，補一條事件到處置結果的持久化整合

**收斂／刪除責任：** 沿用既有入口與共用規則；本卡完成時移除被取代的實作，保留必要的邊界檢查。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/DesignAlignedWorkspaces.tsx#L1524-L1533)；[來源2](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/opsboard/application/governance.py#L1248)；[來源3](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/StoreOpsWorkflowDialogs.tsx)；[來源4](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/opsboard/application/store_ops_materializer.py)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w31"></a>

### W31｜校正 Forecast 轉折機率的語意與驗證方式

**優先級／責任：** P1／ForecastOps ML / 產品。

**接回任務：** 沿原 owner 與現役 task registry 去重後接回；本文件未新增派工。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** Forecast _forecast_one 仍在engine結果之前用 bounded(abs(delta_ratio)*0.8)產生turning_point_probability；更換forecast engine不會改此值。

**未完成內容與原因：** 目前是首尾收入差的啟發式指標，名稱有被理解為經校準機率的風險；缺明確轉折事件、標籤成熟窗、校準與可靠度證據。

**證據層級：** 程式：啟發式baseline存在，校準缺失；執行環境：engine與轉折指標尚無同版校準驗收；模型品質：不能當統計機率；不是原生任務結案宣告。

**唯一入口與實作 owner：** forecast_stores → _forecast_one → ForecastOutput.turning_point_probability → 原 evidence/UI；正式模型接 RegisteredEstimatorForecastEngine/現有forecast_engines，訓練由W20原owner承接，不在models/forecastops空目錄再造pipeline。

**檔案範圍（含必要測試）：**

- [modules/forecastops/domain/forecasting.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/forecastops/domain/forecasting.py)
- [apps/web/features/operator/storeOpsForecastClient.ts](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/storeOpsForecastClient.ts)
- [tests/integration/test_forecastops_feedback.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_forecastops_feedback.py)
- [tests/integration/test_forecastops_alert_precision.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_forecastops_alert_precision.py)
- [modules/forecastops/application/production_model.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/forecastops/application/production_model.py)
- [modules/forecastops/infrastructure/forecast_engines.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/forecastops/infrastructure/forecast_engines.py)
- [product_ops/modeling/forecast_training.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/product_ops/modeling/forecast_training.py)

**實作工作：**

1. 在既有ForecastOutput定義事件/方向/預測窗/最小變動；將現有值明列baseline/index及版本。
2. 若保留概率語意，沿同一預測/訓練adapter加入同資料來源校準與分群分母，避免另一個端點或模型。
3. 用模擬上升/下降/平穩/缺測/尖峰驗工程行為；真實機率效度留W26。

**可驗收的完成條件：**

- 消費端知道輸出是啟發式index還是經校準概率，不再不加區分地用同一名稱。
- 同版模型輸出有事件定義、資料分母、校準限制與時間來源；零值/未觀測不混淆。
- 輸出與UI明示已校準或未校準；不能只用名稱當機率證據。
- 機率/區間/engine/model/dataset來源綁同一輸出版本。

**依賴：** W02、W20

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- uv run --frozen pytest -q tests/integration/test_forecastops_feedback.py tests/integration/test_forecastops_alert_precision.py

**收斂／刪除責任：** 沿用既有入口與共用規則；本卡完成時移除被取代的實作，保留必要的邊界檢查。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/forecastops/domain/forecasting.py#L972-L1009)；[來源2](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/forecastops/application/production_model.py)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w32"></a>

### W32｜完成 Collector→發布→ODay consumer 的跨主機端到端收據

**優先級／責任：** P0／Data Platform / Collector publication 整合。

**接回任務：** `DPF-COLLECTOR-PUBLISH-001`。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** 完整tree無collector/publication、publication-readback schema/test/runbook；跨主機 capture→pull→retention→versioned publication→authorized durable consumer readback沒有交付。

**未完成內容與原因：** 本卡只負責intake到既有publisher的協調與跨repo讀回，不能為了做E2E在Collector中複製五個Data Product或 #63 snapshot materializer。

**證據層級：** CATALOG_ONLY_NO_IMPLEMENTATION_IN_COMPLETE_TREE；不是原生任務結案宣告。

**唯一入口與實作 owner：** W06 durable intake → 原 PublicationPolicy/產品builder → W07 publication → W09 transport/MarketDataFacade

**檔案範圍（含必要測試）：**

- `oday-data-platform:src/oday_data_platform/external/collector/publication/`（待交付範圍；依原卡定義，不代表檔案已存在）。
- `oday-data-platform:contracts/emgi/collector-publication-readback.schema.json`（待交付範圍；依原卡定義，不代表檔案已存在）。
- `oday-data-platform:tests/collector/test_publication.py`（待交付範圍；依原卡定義，不代表檔案已存在）。
- `oday-data-platform:docs/runbooks/emgi-collector-handoff.md`（待交付範圍；依原卡定義，不代表檔案已存在）。

**唯讀重用入口（不擴張本卡寫入範圍）：**

- `src/oday_data_platform/external/policy/publication.py` → PublicationPolicy.assert_publishable / PublicationPolicy.assert_accessible。
- `src/oday_data_platform/defs/products/site_context.py` → ODAY_SITE_CONTEXT_RETAINED_IMPORT_BUNDLE / published_site_market_contexts。
- `src/oday_data_platform/products/site_context/builder.py` → verify_component_manifest_lineage。
- `modules/external_data/application/market_data_facade.py` → ODP-LEGACY-FACADE-001。

**實作工作：**

1. 只接W06驗證完成的durable receipt，由原assert_publishable/assert_accessible與產品組裝器產生發布內容。
2. 保存不可變publication receipt，綁source/job/lease、raw/canonical/retention、component manifests、time/scope/freshness、使用條件及XR lock。
3. 由ODay既有授權API讀回相同publication/version並保留audit；源端與consumer重啟後仍可讀。
4. 至少政府API、開放資料集、核准HTTP/browser三類各跑具體實際來源；來源停用、撤銷、缺頁、過期或隔離沿原policy反映不可用。

**可驗收的完成條件：**

- 產品畫面/讀回可反查exact source/job/bytes/retention/publication，真外部資料證據完整。
- 未達前置的來源逐項列缺件；本機fixture、歷史probe或GKEdaemon不能替代獨立主機驗收。
- 沒有第二個publisher、registry或Collector回寫產品DB；必要跨repocompatibility檢查通過。

**依賴：** W06、W07、W08、W09

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- 在data-platform：uv run pytest tests/collector/test_publication.py -q（待新增）；沿既有跨repocompatibility/read-facade suites驗證，再交實際主機到consumer收據

**收斂／刪除責任：** 沿用既有入口與共用規則；本卡完成時移除被取代的實作，保留必要的邊界檢查。 Collector 可寫範圍以 DPF 原卡 owned_paths 為準；既有 acquisition、retention、source、product entrypoints 是唯讀重用，修改須回原 owner，不能把引用路徑當作本卡寫入權限。

**已讀依據：** [來源1](https://github.com/alfloop-dev/oday-data-platform/pull/86)；[來源2](https://github.com/alfloop-dev/oday-data-platform/pull/63)；[來源3](https://api.github.com/repos/alfloop-dev/oday-data-platform/git/trees/e6a4c59ec83d6bf840a4021768b8d27d29ae814d?recursive=1)；[來源4](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/docs/design/emgi/v0.4.1/tasks/definitions/platform-integration.json)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w33"></a>

### W33｜將 Market Intelligence 併入同一展店工作區與上下文

**優先級／責任：** P1／Network 前端 / Market Intelligence。

**接回任務：** 沿原 owner 與現役 task registry 去重後接回；本文件未新增派工。

**查核日期：** 2026-12-16（Asia/Taipei）。

**現況：** operator/page.tsx仍把MarketIntelligencePanel加在OperatorConsole外，query ws=network&panel=market-intelligence觸發；panel有實際caller，需收斂上下文/導覽而非當死碼刪除。

**未完成內容與原因：** 現有 /operator?ws=network&panel=market-intelligence 在主Console外追加面板，與HeatZone/候選/比較可能形成兩套選取與載入體驗；需要明確唯一導覽入口及資料上下文。

**證據層級：** STATIC_CODE_AND_REPO_TREE_NO_NEW_RUNTIME；不是原生任務結案宣告。

**唯一入口與實作 owner：** operator/page.tsx → OperatorConsole Network workspace → 同一 MarketIntelligencePanel/client/facade

**檔案範圍（含必要測試）：**

- [apps/web/src/app/operator/page.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/src/app/operator/page.tsx)
- [apps/web/src/features/market-intelligence/MarketIntelligencePanel.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/src/features/market-intelligence/MarketIntelligencePanel.tsx)
- [apps/web/src/features/market-intelligence/MarketExplorer.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/src/features/market-intelligence/MarketExplorer.tsx)
- [apps/web/features/operator/NetworkFindAreasWorkspace.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/NetworkFindAreasWorkspace.tsx)
- [apps/web/features/operator/OperatorConsole.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/OperatorConsole.tsx)

**實作工作：**

1. 讀目前route/workspace選擇與deep link，指定現有Network工作區承接市場資料視圖，不新建另一個console。
2. 共用tenant/region/time/selected-site與已保存的candidate context，地址採用、coverage、物件/熱區比較讀同一DataPlatformClient發布版本。
3. 保留有效舊URL的明確redirect/選擇相容，再移除在Console外重複render的生產入口；不可悄悄丟失查詢參數。
4. 連線缺失、資料過期/無覆蓋與權限拒絕沿現有shell狀態顯示，避免空面板假成功。

**可驗收的完成條件：**

- 從同一Network導航可完成市場資料→熱區→候選/比較，刷新與deep link保留同一上下文。
- 頁面不重複掛載第二份同責任panel，不造成兩套寫入/獨立session資料。
- 實際SSR與BFF身分一致、切租戶/帳號無舊資料殘留。

**依賴：** W09、W11、W25

**驗證入口（派工要求；本輪沒有重新執行產品測試）：**

- npm run typecheck --workspace=@oday-plus/web
- 沿 productionRoutes/NetworkFindAreas 既有測試加入deep-link、選取、資料版本與單一panel掛載驗證

**收斂／刪除責任：** 沿用既有入口與共用規則；本卡完成時移除被取代的實作，保留必要的邊界檢查。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/src/app/operator/page.tsx)；[來源2](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/src/features/market-intelligence/MarketIntelligencePanel.tsx)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w34"></a>

### W34｜由 canonical 證據 owner 提供 Intake 新鮮度，UI 顯示同一判定

**優先級／責任：** P1／Intake / 資料品質 / Web。

**接回任務：** 沿原 owner 與現役任務去重接回；本文件未新增派工。

**查核日期：** 2026-12-20（Asia/Taipei）；本卡限定更新，原條件與歷史保留。

**現況：** 12/17 #1963 已合併，原孤立 intakeFreshness.ts 已隨清理移除。這項刪碼不代表 canonical Intake freshness 已交付；本輪只核對清理合併與變更清單。

**未完成內容與原因：** 仍須沿 canonical evidence/source-policy owner 提供 fresh/stale/unknown 與時間依據，UI 使用同一判定。原W34整合及指定環境驗收未取得新的完成收據；不要重新新增已移除的前端私有24h判定。

**證據層級：** CLEANUP_MERGE_AND_COMPARE_RECHECK; CANONICAL_FRESHNESS_ACCEPTANCE_NOT_NEWLY_PROVEN；不是原生任務結案或發布核准。

**唯一入口與實作 owner：** 原 canonical Intake evidence read API/client → EvidencePanel；來源policy及證據時間在同一後端owner判斷

**檔案範圍（含必要測試）：**

- [apps/web/features/operator/network/intake](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/intake)
- [apps/api/app/routes/canonical_intakes.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/api/app/routes/canonical_intakes.py)
- [modules/listing](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/modules/listing)
- [tests/contract](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/tests/contract)
- [apps/web/features/operator/network/intake/__tests__/IntakeProcessingDetail.test.tsx](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/intake/__tests__/IntakeProcessingDetail.test.tsx)

**實作工作：**

1. 先確認該來源/欄位的更新政策與freshness定義，明列observed/effective/ingested時間及評估as_of；不能把所有來源統一成24h。
2. 在現有canonical evidence owner計算fresh/stale/unknown及reason/policy version，接回原read contract，不另建read API或前端timer規則。
3. EvidencePanel展示同一verdict/時間與可採取下一步；unknown/非法日期/缺coverage不顯fresh。
4. 若政策要求阻止行動，由現有授權/前置檢查owner執行；UI提醒本身不授權或取消來源權限。

**可驗收的完成條件：**

- 不同更新週期來源、剛更新/過期/未知/錯時間在API和UI一致。
- 重載、切帳號、舊snapshot版本不繼續顯示上一筆判定；不恢復第二個固定24h helper。
- 舊helper刪除與功能未完兩件事在任務狀態分開，沒有因刪測試就宣稱需求完成。

**依賴：** 沿原任務與owner接續。

**驗證入口（交辦要求，本輪沒有執行產品測試）：**

- npm run typecheck --workspace=@oday-plus/web
- npm run test --workspace=@oday-plus/web -- features/operator/network/intake/__tests__/IntakeProcessingDetail.test.tsx
- 新增既有canonical evidence read套件中的政策/時間反例，並驗實際UI讀回

**收斂／刪除責任：** 沿用既有入口與共用規則；本卡完成時移除被取代的實作，保留必要的邊界檢查。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/intake)；[來源2](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/api/app/routes/canonical_intakes.py)；[來源3](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/web/features/operator/network/intake/intakeFreshness.ts)；[來源4](https://github.com/alfloop-dev/odayplus/pull/1963)

**交件：**

- 提交 SHA、實際修改檔及入口到 owner 的呼叫鏈
- 原始驗證命令、exit code、測試選擇、環境與結果；未執行項明列
- 適用的 request/job/run/snapshot/model/record/audit 識別碼及讀回證據
- 剩餘缺口、資料來源類型與驗收範圍；獨立審查及必要 CI 狀態

<a id="w35"></a>

### W35｜以較新的 dev 版本讓 core-ops 走完 staging 到 production

**優先級／責任：** P1／Release、Platform/Ops、各閘門 owner。

**接回任務：** 沿原 owner 與現役任務去重接回；本文件未新增派工。

**查核日期：** 2026-12-20（Asia/Taipei）；本卡限定更新，原條件與歷史保留。

**現況：** 12/20最新dev ee8c9d1的push CI 50642004213成功，但產品7類lanes按tooling scope skipped；最近完整產品CI 50632601016及成功Dev部署50637131272綁4981eec7（22:57台北，dev-admin）。ee8c9d1部署50642603815在23:21查核時仍in_progress。#2001分級技術驗收已合併。

**未完成內容與原因：** 新正式候選的Staging/Production准入與正式驗收未完成；registry仍指舊f2a97 staging GO，不能覆蓋最新dev。Tier1可自動技術驗收，並不代表Runtime Release准入、Production GO或六旅程收據已完成。最新可查Production成功候選仍23959badb6e5，非本輪GCP探測。

**證據層級：** READ_EXISTING_CI_DEPLOY_LOGS; LATEST_RELEASE_IN_PROGRESS_AT_CUTOFF; NO_NEW_RUNTIME_OPERATION；不是原生任務結案或發布核准。

**唯一入口與實作 owner：** deploy-dev.yml Runtime Release → RELEASE_GATE_REGISTRY / RELEASE_MANIFEST → 既有 lease/admission

**檔案範圍（含必要測試）：**

- [.github/workflows/deploy-dev.yml](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/.github/workflows/deploy-dev.yml#L1107-L1137)
- [docs/evidence/gates/RELEASE_GATE_REGISTRY.json](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/docs/evidence/gates/RELEASE_GATE_REGISTRY.json)
- [docs/evidence/gates/RELEASE_MANIFEST.json](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/docs/evidence/gates/RELEASE_MANIFEST.json)
- [product_ops/deployment/staging_lifecycle.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/product_ops/deployment/staging_lifecycle.py)
- [product_ops/deployment/bluegreen_release.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/product_ops/deployment/bluegreen_release.py)
- [delivery_toolchain/release/check_runtime_admission.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/delivery_toolchain/release/check_runtime_admission.py)
- [shared/observability/watch_window.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/shared/observability/watch_window.py)
- [docs/release/RELEASE_GATE_CHECKLIST.md](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/docs/release/RELEASE_GATE_CHECKLIST.md)
- [tests/ops/test_ephemeral_staging_lifecycle.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/ops/test_ephemeral_staging_lifecycle.py)
- [tests/ops/test_bluegreen_release.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/ops/test_bluegreen_release.py)

**實作工作：**

1. 選候選時重新核對當時實際Dev部署完成SHA、CI scope及模型狀態，不能把in_progress算成功。
2. 依#2001分級：Staging技術驗收可用AI多角色/API-DB/截圖收據，原owner依既有流程標明tier1並記錄verify_automated；Production cutover仍具名GO。
3. 保留candidate C、dispatch_ref、evidence E及C→E evidence-only准入關係；非evidence提交前進時重選候選與重建准入。
4. 沿原Runtime Release做候選對應migration/backup/restore/rollback、production runtime讀回與WATCH_PASSED；不由文件修改准入或部署。

**驗收適用邊界：** 本卡『同一 SHA／digest』指待發布 candidate C 與其 artifact；准入證據可位於 evidence dispatch commit E。C、dispatch_ref、E 及 C→E evidence-only 關係須另外記錄，不把 C 與 E 強行視為同一提交。 依12/20已合併分級政策：資料來源SIMULATED/LIVE與驗收Tier分開。未明標層級的舊任務仍預設Tier 2；原owner依既有流程標記Tier 1並交verify_automated收據後，可採AI多角色、API/DB及瀏覽器技術驗收，無須Human/Ops逐項簽核。本文件不更改任務Tier、來源批准或正式環境授權。Tier 2 Production cutover／GO、CANARY/FULL與憑證等仍依具名批准。

**可驗收的完成條件：**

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

**依賴：** 沿原任務與owner接續。

**驗證入口（交辦要求，本輪沒有執行產品測試）：**

- make release-gate-registry
- uv run --frozen pytest -q tests/ops/test_ephemeral_staging_lifecycle.py tests/ops/test_bluegreen_release.py
- 實際 workflow/artifact/runtime readback

**收斂／刪除責任：** 沿用既有 Runtime Release、registry、manifest、lease 與 admission。gate-1 HD-07、gate-4 security、gate-5/6、staging GO、production GO 與 dev freeze 只能由具名人員決定；不得另建第二套部署或准入。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/actions/runs/49467054557)；[來源2](https://github.com/alfloop-dev/odayplus/actions/runs/49470683296)；[來源3](https://github.com/alfloop-dev/odayplus/actions/runs/47775487887)；[來源4](https://github.com/alfloop-dev/odayplus/actions/runs/47809053296)；[來源5](https://github.com/alfloop-dev/odayplus/actions/runs/48015386038)；[來源6](https://github.com/alfloop-dev/odayplus/actions/runs/49782232252)；[來源7](https://github.com/alfloop-dev/odayplus/actions/runs/49784285503)；[來源8](https://github.com/alfloop-dev/odayplus/actions/runs/49784285503/job/153387839395)；[來源9](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/docs/evidence/gates/RELEASE_GATE_REGISTRY.json)；[來源10](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/docs/evidence/runtime/ODP-PRODUCTION-CLOSEOUT-23959BADB-1783/README.md)；[來源11](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/infra/db/migrations/versions/0033_store_opening_authority_lineage.py)；[來源12](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/.github/workflows/deploy-dev.yml#L975-L988)；[來源13](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/.github/workflows/deploy-dev.yml#L1107-L1137)；[來源14](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/docs/evidence/runtime/ODP-CORE-OPS-PROD-READINESS-PACK-001/tiered-acceptance-policy.md)；[來源15](https://github.com/alfloop-dev/odayplus/actions/runs/50642004213)；[來源16](https://github.com/alfloop-dev/odayplus/actions/runs/50632601016)；[來源17](https://github.com/alfloop-dev/odayplus/actions/runs/50637131272)；[來源18](https://github.com/alfloop-dev/odayplus/actions/runs/50642603815)；[來源19](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/docs/evidence/gates/RELEASE_GATE_REGISTRY.json)

**交件：**

- 提交 SHA、實際修改檔與唯一入口呼叫鏈
- 原始命令、exit code、CI/workflow 與 durable readback 證據
- release SHA、manifest digest、gate receipts、環境與人工決策識別碼
- 剩餘缺口與 rollback/cleanup 證據

<a id="w36"></a>

### W36｜讓 main 跟隨已上線的正式版本

**優先級／責任：** P2／Release。

**接回任務：** 沿原 owner 與現役任務去重接回；本文件未新增派工。

**查核日期：** 2026-12-20（Asia/Taipei）；本卡限定更新，原條件與歷史保留。

**現況：** main仍574dde52b569（8/7）；最新promotion 50642610650在Require final production release GO失敗，job156265958522已讀到舊f2a97候選/staging界線與E2E-EXP-002/receipt-count不符。#2001未完成main對齊或改production promotion的授權語意。

**未完成內容與原因：** promotion觸發/目標仍未按實際production closeout收斂；main未首次對齊。新分級不把staging自動收據轉成production GO。祖先rollback與FF-only/main=runtime的政策例外仍需原owner定案；dev準備workflow不代表default branch已載入。

**證據層級：** READ_CURRENT_BRANCH_AND_FAILED_ACTIONS_LOG; NO_MAIN_MUTATION；不是原生任務結案或發布核准。

**唯一入口與實作 owner：** promote-dev-to-main.yml → check_product_release_gate.py → check_release_gate_registry.py

**檔案範圍（含必要測試）：**

- [.github/workflows/promote-dev-to-main.yml](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/.github/workflows/promote-dev-to-main.yml)
- [delivery_toolchain/e2e/check_product_release_gate.py](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/delivery_toolchain/e2e/check_product_release_gate.py)
- [delivery_toolchain/e2e/check_release_gate_registry.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/delivery_toolchain/e2e/check_release_gate_registry.py)
- [tests/e2e/test_release_gate_registry.py](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/e2e/test_release_gate_registry.py)

**實作工作：**

1. 沿原promotion與release checker取production closeout的不可變SHA/digest、production GO/WATCH_PASSED，拒絕舊staging或不符版本收據。
2. 正常向前發布與首次main對齊按原授權/branch protection；祖先rollback例外定案前fail closed，保留runtime與branch差異、不force push。
3. 驗實際Actions從default branch載入workflow的SHA，不能以dev YAML或新tier政策文檔當成已啟用。

**驗收適用邊界：** 下列保留的 main=production／fast-forward 條件適用正常向前發布與首次對齊。祖先 rollback 是尚待原 owner 定案的例外：無法同時保證 main 永遠等於 runtime SHA、允許祖先回滾、main 永遠只前進；此例外未定案與驗證前，W36 不能結案。

**可驗收的完成條件：**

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

**依賴：** 沿原任務與owner接續。

**驗證入口（交辦要求，本輪沒有執行產品測試）：**

- uv run --frozen pytest -q tests/e2e/test_release_gate_registry.py
- make product-release-gate EXPECTED_SHA=<production SHA>
- production closeout/promotion workflow readback；首次 fast-forward 僅負責人同意後

**收斂／刪除責任：** 只修既有 workflow/checker，不新增 promotion、GO 紀錄或 registry。首次 main alignment 等負責人明確同意；不得代行 production GO 或 branch protection bypass。

**已讀依據：** [來源1](https://github.com/alfloop-dev/odayplus/actions/runs/47809053296)；[來源2](https://github.com/alfloop-dev/odayplus/actions/runs/49470692571)；[來源3](https://github.com/alfloop-dev/odayplus/tree/574dde52b56992b5088aedc74332e2e90fb40b44)；[來源4](https://github.com/alfloop-dev/odayplus/actions/runs/49784299841)；[來源5](https://github.com/alfloop-dev/odayplus/actions/runs/49784299841/job/153375252189)；[來源6](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/.github/workflows/promote-dev-to-main.yml)；[來源7](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/delivery_toolchain/e2e/check_product_release_gate.py)；[來源8](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/delivery_toolchain/e2e/check_release_gate_registry.py)；[來源9](https://github.com/alfloop-dev/odayplus/actions/runs/50642610650/job/156265958522)；[來源10](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/.github/workflows/promote-dev-to-main.yml)；[來源11](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/delivery_toolchain/e2e/check_product_release_gate.py)；[來源12](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/docs/evidence/runtime/ODP-CORE-OPS-PROD-READINESS-PACK-001/tiered-acceptance-policy.md)

**交件：**

- 提交 SHA、實際修改檔與唯一入口呼叫鏈
- 原始命令、exit code、CI/workflow 與 durable readback 證據
- release SHA、manifest digest、gate receipts、環境與人工決策識別碼
- 剩餘缺口與 rollback/cleanup 證據


## 4. 重複實作、多入口與刪除處置表

這張表回答「最後保留哪條正式路徑」。不同URL、worker或邊界檢查不自動等於重複。下表『已刪』指原PR #1963清理差異，已於12/17合併到dev；仍有現用caller者保留切換／退役任務。12/20僅更新文件，沒有再刪同一批程式。

| 範圍 | 真正現況／唯一責任 | 本次處置及後續卡 |
|---|---|---|
| 舊Operator `state/adapters/policy` | 無runtime/test consumer，原來只被孤立barrel匯出；另有sessionStorage與前端案件/審批狀態機 | **已刪**；現行OperatorConsole使用原session/bootstrap/command APIs |
| 舊AVM Create/Approval元件 | 無caller，各自直組舊請求；現行AVMDealRoomWorkspace已有CreateCase/ApprovalPanel | **已刪**；保留現用avmDealRoomClient與同一case owner |
| Retry/Offline/FeatureFlag/DataSource孤立元件 | 無執行入口或僅自測；沒有保護現行畫面 | **已刪**；現行data-mode/shell/permission機制保留。需求以W22/W28驗收 |
| Intake固定24h freshness helper | 無runtime caller，只有孤立export與自測；現行EvidencePanel尚無等價verdict | **已刪未採用實作**；缺的真功能是W34，不能宣稱已完成 |
| 後端3個helper | unused wrapper或已被較完整的canonical owner取代 | **已刪**；None/零值、完整視窗、金額精度檢查保留 |
| `/w/dealroom/cases`與`/[caseId]` | 正常list/detail，兩者都render同一AVMDealRoomWorkspace | 保留；不是兩套估值流程 |
| Web `/api/v1/**`與AVM BFF routes | 走同一proxyApiRequest，必要的HTTP/session邊界 | 保留；不刪service/user身份驗證 |
| SSR client與BFF proxy | 有不同職責與真caller；service identity未一致接線 | W25共用身份規則，保留各自介面，禁止第三個auth client |
| Market Intelligence側掛面板與Network工作區 | 真掛載但導航/context尚需收斂 | W33保留原client/facade，移入同一展店工作區後刪重複render入口 |
| API/worker/scheduler composition | apps/api/server.py build_server/build_worker/build_scheduler共用PersistenceBundle | 部署角色分工，保留；新能力不得新增第二套bootstrap/job registry |
| Intake首評與SiteScore重新評分job | 不同生命週期，共同candidate_features/model runtime及原交易owner | 保留；W13把v3接回這兩個原owner，不新增第三種評分writer |
| SiteScore v3/Feasibility/Economics Service | 已有契約/實作，但production callers仍缺；未被替代的必要能力 | W13明確整合，接通後刪被取代計算；不是直接刪整個功能模組 |
| Native Intake與operator Intake | 有現用caller；同案/身分/人工流程依runbook移轉 | W23完成backfill/reconciliation/shadow/canary及切換後退役舊writer |
| 舊external API trigger/scheduler/worker | 共用resolve_cutover_mode/legacy_external_fetch_enabled；非三套獨立開關 | W24接新DPF後清理，不能刪掉必要source gate |
| 舊external-fetch handler | 有意保留讓舊queue job一次明確拒絕，避免unknown-job反覆重試 | W24讀queue/版本後退役或保留有界tombstone；現在保留 |
| frozen providers/connectors/provider-gateway | 仍有runtime/geocoder/rollback引用；frozen代表不能擴張 | W11/W24替代後實刪；新的採集只在DPF/Collector |
| Collector與EMGI排程 | #86規定EMGI單一source policy/schedule/dispatch/lease owner | W04只執行job，不多一套cron/registry；W32只做協調收據 |
| DPF五種產品與Collector-PUBLISH | domain builders/publisher歸原DPF-DP owners | W07補durable發布；W32不複製產品；#63 snapshot候選接回原卡 |
| AVM與SiteEconomics折舊 | 資產減值與未來現金流稅盾、時鐘/殘值用途不同；有明文契約 | 保留不同計算責任，W17對齊參數/單位/版本；禁止硬抽共同simulator |
| NetPlan local MIP與production CP-SAT | 參考求解器與正式執行都仍有caller，共用約束與結果規則 | 保留；W18以真正CP-SAT驗收，不能刪參考或只測參考冒稱正式 |
| research router/LEAN/signal-store | 研究契約存在、未查到正式transport組裝；未證明已廢棄 | 維持研究邊界，不算產品完成。若原owner決定不用，附scope處置後刪；本次無證據可直接整包刪 |

依據：[AGENTS](https://github.com/alfloop-dev/odayplus/blob/33a04ad810d378e46829439f298e2305e70a0de0/AGENTS.md)、[Intake owner責任表](../../operations/ODAY_PLUS_ASSISTED_LISTING_INTAKE_MIGRATION_ROLLOUT_RUNBOOK.md)、[legacy disposition](../../design/emgi/v0.4.1/LEGACY_EXTERNAL_DATA_DISPOSITION.yaml)、[AVM不同折舊責任](../../design/ODP_AVM_DEPRECIATION_CONTRACT_2026-09-03.md)。逐檔確認與限制另見[獨立程式審閱](verification/cleanup-independent-review.md)。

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


## 6. 已有任務／PR的去重接回表（12/20已知變動更新）

已合併程式不重新開發。原生母卡是否結案須依現役 status root；GitHub PR merged 不自動代表全需求完成。原始狀態檔仍保留為歷史；本輪狀態見 [progress-snapshot-2026-12-16.json](verification/progress-snapshot-2026-12-16.json)。

| 既有工作 | 目前可查狀態 | 本文件如何接回 |
|---|---|---|
| #1932/#1943 統一模擬資料 | 已合併 | W01只補跨模組同批版本對帳 |
| #1960 Forecast資料 | 已合併；原卡已有結案紀錄 | W02不重開四週期資料，歷史更正策略交原owner |
| #1958 seed；#1899 backfill；#1995 inventory | #1899已合併至seed-dev-data-backfill；#1995已進dev；360店apply有讀回 | W03接實際分母、資料成熟及指定環境訓練；不重作已完成開店資料 |
| DPF #86 Collector四卡 | catalog已合併，runtime/bundle/intake/publication實作未交付 | W04/W05/W06/W32接原四ID，重用入口不變成可寫範圍 |
| DPF五種Data Product；#63 | domain builders/contracts存在；#63仍open | W07各原owner補durable發布；W32不複製snapshot/materializer |
| #1929/#1947 EMGI consumer | 均已合併 | W10工程只驗證接回，W09真transport與W32另列 |
| #1939 財務基準 | 已合併 | W17補跨模組同版輸入/輸出，不重寫折舊 |
| #1937/#1980/#1981 暖機/HeatZone證據 | 均已合併 | W14補90d成熟、粒度及工程情境；真實校準留後續 |
| #1931 NetPlan多期CP-SAT | 12/20已合併到dev | W18保留指定環境決策／核准讀回，不重開歷史queue首錯 |
| #1959/#1938/#1954 action-outcome | 均已合併 | W19補實際API/UI讀回與AdLift報表映射；W16獨立處理情境配對 |
| #1956/#1970 模型/發布證據 | 均已合併 | W20補品質欄位、validation綁定、指定環境訓練與讀回 |
| #1930六旅程；#1982/#1985角色；#1996/#1998 | 角色驗證已合併；新runner／UI修正仍open | W21補audit reason、治理匯出及Growth，同版全流程收據另驗 |
| #1968 無網址人工進件 | 已合併 | W23不重寫表單；保留遷移/切換/rollback驗收 |
| #1433 F11；#1997窄版 | 12/20已有18/21畫面紀錄；issue仍blocked，#1997未合併 | W22按原owner明標Tier驗同版證據；不得把18張直接當通過 |
| #1963 本清理 | 12/17已合併dev，merge87d08723 | W27清理合併已完成；現用入口退役另沿W23/W24 |
| #1950/#1967 Supervisor | 開發調度工作線；依各原PR最新狀態接回 | 不把調度工具的測試或結案算成產品功能驗收 |
| #1847 October gapfill | open Draft，目標seed-dev-data-backfill | 原卡明列merge會觸發Dev寫入，留原資料操作准入；不當一般廢分支刪除 |

## 7. W08逐來源子卡（全部16來源保留）

下表是一個來源一個明確交付，掛回既有canonical source task。共用 owned paths 是DPF的 `external/sources/<domain>`、`defs/external/<domain>.py` 及原source測試；來源政策/排程由原owner做共同整合，不讓各source owner建立獨立registry。每項共通依賴W04/W06；本地parser開發可先行，實際獨立主機讀回最後完成。

| 來源 | 接回既有任務 | 具體剩餘工作與最小驗收 | 原有測試檔（tests/sources） |
|---|---|---|---|
| CWA | `DPF-SRC-CWA-EVENTS-001` | job-scoped API credential、實際dataset/額度、OGDL出處；沿原parser完成真HTTP輸入→retention→發布 | `test_context_events.py` |
| MARKET_EVENTS | `DPF-SRC-CWA-EVENTS-001` | 用具名真公告來源取代 sources.market.tw placeholder；discovered/candidate/approved分開，不把新聞解析當確認事件 | `test_context_events.py` |
| TDX | `DPF-SRC-OSM-TDX-001` | 沿已完成OAuth/官方numeric mapping；停車供給/即時剩位/速度/流量各保留量測來源、scope與quota | `test_transport_sources.py` |
| OSM | `DPF-SRC-OSM-TDX-001` | 沿bounded PBF reader固定graph/release與範圍；保留ODbL出處，部分資料不宣稱全台 | `test_transport_sources.py` |
| MOF | `DPF-SRC-MOF-MOI-001` | 真批次讀回與出處；自然人欄位RESTRICTED、發布前遮蔽，保留實收/隔離分母 | `test_mof_moi.py` |
| MOI_RENTAL | `DPF-SRC-MOF-MOI-001` | 既有5,744列單檔證據不是全台覆蓋；按縣市/季別讀完整頁/檔、門牌段與備註INTERNAL、逐期lineage | `test_mof_moi.py` |
| RIS | `DPF-SRC-RIS-NLSC-001` | 沿已有官方endpoint，人口期別、5/8/11碼與幾何join可重跑；未匹配/部分涵蓋明示 | `test_ris_nlsc.py` |
| NLSC | `DPF-SRC-RIS-NLSC-001` | 重用22縣市/SHP/ZIP成果；邊界與行政碼版本核對，存真geometry並與RIS同版發布 | `test_ris_nlsc.py` |
| OVERTURE | `DPF-SRC-POI-001` | 用固定開放release與bounded Parquet讀取；保留CDLA-Permissive/ODbL與欄位限制/來源 | `test_poi_sources.py` |
| FOURSQUARE | `DPF-SRC-POI-001` | 只接核准Apache-2.0開放資料集及NOTICE，不替換成付費Places API；固定release去重讀回 | `test_poi_sources.py` |
| BRAND_STORE_LOCATOR | `DPF-SRC-POI-001` | 預設brand-locators bucket在程式已記NoSuchBucket；改具名品牌官方入口/robots/每週頻率/parser，經Collector真取得 | `test_poi_sources.py` |
| TGOS | `DPF-SRC-TGOS-001` | 只在地址新增/變更發job；相同地址不輪詢/批次刷新；回傳精度/地址版與來源，不自造精準座標 | `test_tgos.py` |
| GOOGLE_PLACES | `DPF-SRC-POI-001` | 逐候選點驗證與預算上限；只留place ID/驗證結論；HTTP/log/bundle/cache/quarantine/retention均無raw，不走generic raw-first kernel | `test_poi_sources.py` |
| LISTINGS | `DPF-SRC-LISTING-001` | 現用預設FNP國產署標租、591僅在調查表；把核准商用店面channel及分頁/new/updated/removed規則接原pipeline；缺頁不當零物件 | `test_listing_sources.py` |
| MOBILITY | `DPF-SRC-MOBILITY-001` | 區分TRTC站點分時進出、synthetic OD、街道人流估計；記空間/時間粒度及observed/estimated；專有電信資料不假設已取得 | `test_mobility_sources.py` |
| SURVEY | `DPF-SRC-SURVEY-001` | 移除正式asset每次自造sub.survey.001/Alice/Bob/APPROVED；示範放明示fixture，正式讀既有提交/審核durable記錄；未審不發布 | `test_survey_ingestion.py` |

每來源必交：核准reference、exact endpoint/dataset/release、scope/時區/時間粒度、預期/實收/隔離/缺頁分母、raw/canonical/retention/publication引用（僅允許保存者）、更新/停止/撤銷結果及消費端讀回。**已取得來源不可當未取得；未取得來源不可改標SIMULATED或unknown→0。**

#1418既有核准持續有效；#86的runtime admission/credential/egress/retention具體條件仍須落實，不再問同一個「是否同意蒐集」問題。Places只有place ID/驗證結論，不能拿generic raw證據要求逼它保存禁止內容。捷運站OD也不能被描述為街道行人真實流量。

## 8. 交付與結案要求

開發單位拿每張卡即可確認五件事：**從哪裡進入、誰保存、要補什麼、舊程式何時刪、什麼證據算完成。**

1. 接手前核對本卡基準、原PR與現役task，保留原候選、來源與歷史證據；同檔案責任不能兩人同時建不同解法。
2. 交付要包含現有入口的變更與被取代程式刪除；新helper沒有真caller、規則另抄一份或只有獨立測試，不算接線完成。
3. 每張卡依具體風險跑既有必要回歸；有資料/worker/持久化時保存實際寫入與讀回，不以mock結果冒充。不用為低風險刪除新增鏡像式測試。
4. 證據至少拆成四欄：資料來源（SIMULATED/observed/estimated/manual）、執行環境、執行方式/版本、驗收範圍。真部署處理模擬營業資料是合法的本階段工程證據。
5. 最終PR交既有獨立review與必要CI；資料來源/角色/版本邊界不因『減少重複』而略過。未上線、未實際驗收或待上游的部分明列，不標全功能完成。

## 9. 來源索引與查核限制

- [原完整盤點與基準](../ODAY_PLUS_COMPREHENSIVE_PROJECT_STATUS_AUDIT_2026-12-13.md)、[工程基線](../../architecture/ODAY_PLUS_EXECUTION_BASELINE.md)、[來源邊界](../../design/emgi/v0.4.1/LEGACY_EXTERNAL_DATA_DISPOSITION.yaml)。
- [2026-12-01模擬資料決定及原Forecast收據](../runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/README.md)。
- [DPF既有manifest及Collector extension](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/docs/design/emgi/v0.4.1/tasks/manifest.json)、[來源核准#1418](https://github.com/alfloop-dev/odayplus/issues/1418)、[原snapshot PR#63](https://github.com/alfloop-dev/oday-data-platform/pull/63)。
- [DPF SiteContext固定地點/期間與metadata輸出](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/src/oday_data_platform/defs/products/site_context.py)、[Coverage metadata](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/src/oday_data_platform/defs/products/coverage.py)、[Survey示範資料入口](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/src/oday_data_platform/defs/external/survey.py)。
- [Pantheon獨立Collector模式](https://github.com/ajoe734/pantheon/blob/3770d3b0917ebac9f2040e68e233d7286231496e/deploy/collector/README.md)、[Pull adapter](https://github.com/ajoe734/pantheon/blob/3770d3b0917ebac9f2040e68e233d7286231496e/services/source_ingestion/connectors/collector_bundle.py)、[歷史獨立主機證據](https://github.com/ajoe734/pantheon/blob/3770d3b0917ebac9f2040e68e233d7286231496e/docs/deployment/evidence/COLLECTOR-HOST-PROVISION-20261110/README.md)。借鑑模式不表示共用其主機/token，也不以11月證據聲稱現在健康。
- [本批本地獨立review](verification/cleanup-independent-review.md)、[程式diff範圍](verification/cleanup-diff.json)、[前端驗證](verification/frontend-receipt.json)、[後端JUnit](verification/backend-junit.xml)、[PR狀態](verification/pr-status-snapshot.json)。

本輪對主repo做完整tracked tree搜尋與針對性呼叫鏈/入口審查；資料平台是完整tree加相關檔案查閱，沒有宣稱每一行或每個環境都執行過。沒有對現行雲端、網路來源、主機、資料庫或正式部署做變更。交付內容是詳細可承接工作卡與經驗證的確定死碼刪除。
