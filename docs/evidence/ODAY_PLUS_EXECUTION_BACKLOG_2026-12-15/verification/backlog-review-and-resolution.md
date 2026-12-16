# 34 張交付工作卡：只讀技術與依賴審查

日期：2026-12-15（Asia/Taipei）。審查基準為 ODay Plus `33a04ad810d378e46829439f298e2305e70a0de0`；對照 `docs/evidence/ODAY_PLUS_EXECUTION_BACKLOG_2026-12-15/README.md` 與 `work-items.json`，沒有修改這兩份文件或任何程式。這是規劃 quality review，不是 GitHub PR 核准，不建立新任務 registry。

## 結論

目前工作卡已明確保留完整產品範圍，以及「營業資料模擬、外部資料真實取得」的要求；沒有把缺少真實營業資料列為現階段 blocker。JSON 的 34 個 ID 皆唯一、所有依賴 ID 存在、**沒有字面上的依賴循環**。然而 W13/W17 的交付邊界會造成語意上的互等；另有幾處未指到實際 owner 的檔案範圍，值得在交付前直接修正。

## Finding 1 — P1：W13 沒有列出真正執行與提交結果的 owner

**位置：** W13 的 `entrypoint_and_owner`、`owned_paths`、步驟 1。README 約 646 行起。

**問題：** 卡片寫「唯一正式執行 owner」，但範圍主要是 `NetworkScoringService`、三個待接線 service 與 persistence factory，沒有列實際初評／重評 job handler 與 fenced result commit owner。開發者仍需自行猜要接在哪裡，可能在 facade 新增第二條直接計算及保存路徑。

**現行證據：**

- `apps/worker/oday_worker/handlers.py:1524–1550` 在唯一 registry 註冊 `intake-sitescore` 與 `sitescore-execution`，共同引用 `modules/sitescore/application/intake_score_worker.py` 的兩個 handler。
- `modules/sitescore/application/intake_score_worker.py` 明定 delivery repository 負責 authorization／SQL checkpoint；推論在鎖外，結果於既有 fence 下提交。其 `_JobResultRepository` 保留每個 job 的不可變結果 identity。
- `modules/listing/application/intake_score_delivery.py:IntakeScoreJobRepository` 與 `modules/sitescore/application/score_delivery.py:ScoreExecutionJobRepository` 分別負責初評與已完成初評後的重評；後者繼承前者共用 delivery 規則，兩者不是可任意刪掉的一套重複流程。

**直接修改建議：**

1. 在 W13 明列 `modules/sitescore/application/intake_score_worker.py`、`modules/listing/application/intake_score_delivery.py`、`modules/sitescore/application/score_delivery.py`、`modules/sitescore/application/score_execution.py` 為現行整合／邊界 owner；`apps/worker/oday_worker/handlers.py` 以現有 registry 接點列出，不授權新增 registry。
2. 規定初評／重評保留各自 lifecycle，三個新 decision service 接回共同計算／結果組裝責任；不得因名稱「唯一入口」把初評／重評硬併成單一狀態機。
3. 驗收加上原 job 重試、stale fence 拒絕、結果不重複保存、重評不重新開啟原 promotion／initial job。已有相關整合測試，沿原測試擴充即可。

## Finding 2 — P1：W17 的 NetPlan 財務轉換責任指向 solver，遺漏既有 integration owner

**位置：** W17 的 `entrypoint_and_owner`、`owned_paths`、步驟 3。README 約 825 行起。

**問題：** W17 要求 economics snapshot 同版／同 hash 進 NetPlan，卻只把 `modules/netplan/application/production.py` 列為 NetPlan 範圍。這個檔案是正式 solver 執行 owner，也是 W18／active #1931 的範圍；已有的 economics→candidate mapping owner 未被列出，可能導致轉換或 hash 驗證再寫一份到 solver。

**現行證據：**

- `modules/netplan/integrations/emgi.py` 文件直接指定自己為 NetPlan 讀 EMGI decision stack 的唯一位置。
- `NetPlanEmgiIntegrationService.build_candidate` 讀 market context、SiteScore v3、feasibility 與 economics，核對 manifest、tenant、site、內容 hash；約 967 行起把 `average_monthly_ebitda`、`total_initial_cash_outlay` 轉為 solver candidate inputs。
- W17 已引用的 `tests/integration/test_netplan_economics_content_binding.py` 正是在測這個既有 integration，包含錯 hash／外店／缺來源等情境；不是在 `production.py` 重新計算財務。
- `NetPlanProductionExecutor.execute` 消費已建好的 `NetPlanScenario`，負責 OR-Tools、CVXPY 等執行與結果，不是 economics document adapter。

**直接修改建議：**

1. W17 加入 `modules/netplan/integrations/emgi.py`，明示同版內容的 mapping／admission 沿 `NetPlanEmgiIntegrationService`；OpsBoard 核准 evidence 的衝突驗收沿原 `modules/opsboard/integrations/emgi.py` 相關 owner 查核，不能另建核准 store。
2. 將 `modules/netplan/application/production.py` 從 W17 的預設可寫範圍移為 W18 的消費／協作邊界；若實際必須修改，由原整合者序列承接 active 候選，不能平行各改一份。
3. 驗收補一句「NetPlan adapter 不重算 SiteEconomics；solver 只消費 adapter 已核對的版本化財務輸入」。AVM 資產折舊與 SiteEconomics 稅盾保留原本分工，現有文件這點是正確的。

## Finding 3 — P1：W17 完成條件反向需要 W13，造成語意上的依賴互等

**位置：** W13 `depends_on=[W03,W09,W17]`；W17 步驟 3 與第一項驗收。

**問題：** W13 是「把尚無正式 caller 的 SiteEconomics／v3／feasibility 接上既有 API/job 並保存讀回」，但它必須等 W17；W17 卻要求「走現有產品入口保存資金需求、月現金流、NPV/IRR」及「UI/API/export 同版一致」。在 W13 尚未接線前，W17 的這部分不能完成。JSON 沒有循環，實際交件會互相等待；也與 W29 的報告／export 交付重疊。

**直接修改建議（不減少 scope、不增設 registry）：**

- W17 作為 W13/W18 的前置交付只負責：已合併財務基準核對、有版本模擬案例、finance document 契約與既有 NetPlan adapter 內容 binding／錯版拒絕。
- W13 承擔原 API/job → service → 原結果持久化／GET 的正式接線；新增對 W17 已產出 finance document 的同版讀回驗收。
- W29 承擔 UI/API/export 一致性的最後產品驗收；依賴中已包含 W13、W17，不需再新建工作卡。
- W17 的步驟 3 改為「產出可由原 job/產品入口保存的版本化 finance document，並驗既有 NetPlan adapter 的內容 binding；正式 API/job 讀回由 W13、報告與 export 由 W29 交付」。第一項驗收相應拆出 UI/export 部分。

如要讓 W17 本身保留最後整合收據，則應將前置依賴明確表達為 W17 的契約里程碑，不能寫成 W13 必須等整張 W17 完成。

## Finding 4 — P2：W14 指到不存在的 HeatZone 實作路徑

**位置：** W14 `owned_paths`。

**問題與證據：** `modules/heatzone/domain/absorption.py` 在固定基準不存在；實際檔案為 `modules/heatzone/v3/absorption.py`。卡片指定的 `modules/heatzone/tests/test_absorption.py` 正是現有吸收能力相關測試。

**直接修改建議：** README 與 JSON 同步將該路徑替換為 `modules/heatzone/v3/absorption.py`。保留現有 `application/absorption_inputs.py` 的完整 store/day 輸入檢查，不為校準另建一個 domain absorption 實作。

## Finding 5 — P2：W31 的模型校準範圍指向只有 README 的目錄，沒有列現有 model adapter

**位置：** W31 `owned_paths`、步驟 2/3。

**問題與證據：** `models/forecastops/` 目前只有 `README.md`。現行正式模型輸出 adapter 是 `modules/forecastops/application/production_model.py:RegisteredEstimatorForecastEngine`；其他既有 engine 在 `modules/forecastops/infrastructure/forecast_engines.py`，訓練在 `product_ops/modeling/forecast_training.py`。W31 的目標含 engine/model/dataset 與轉折輸出同版，若只依卡片範圍容易把新模型流程另外建進空目錄。

**直接修改建議：**

- 將上述既有 adapter/engine 列為執行 owner；涉及實際訓練部分接 W20 原 training owner，避免另建訓練入口。
- 當本卡只是將未校準值明示為 index，domain＋client 變更可獨立先做；當本卡要產出校準概率，才依現有 model contract、adapter 與 W20 交付同版結果。
- 保留真實營運校準效度屬 W26 的區隔；本階段以模擬情境完成資料、版本與工程行為驗證。

## 兩項事實補正／交付說明建議

1. **W18 不必斷言舊盤點「只看參考 solver」。** 固定基準的共用 `solver/netplan/model.py:238–240` 明文 `period_key` 尚無時間維度、未受約束；正式 `_solve_ortools_cp_sat` 也以 `(entity_id,index)` 選取、每 entity 一個 action，沒有讀 `period_key`。可直接改寫為：「固定基準仍未由正式 CP-SAT 證明跨期資源與狀態連續性；#1931 為既有多期候選，須驗候選的正式路徑，不能只驗 reference solver。」此修改既保留既有候選進度，也避免不必要且缺乏證據的歷史歸因。
2. **W22 的 JSON 收據路徑是待產生產物。** `docs/evidence/operator_console_r7_remote_visual_approval.json` 尚不存在，而 checker 預期該路徑。可標「待指定環境正式驗收後產生」，不要把它寫成已存在 owner 或由本次規劃補一份核准 JSON。卡片本身已禁止自造核准，這是釐清檔案角色，不是阻塞開發。

## 已確認而不應改壞的部分

- 34 張卡完整保留 P0/P1 scope；真實營運資料沒有被拿來阻止模擬資料工程。
- 本地 merge history 已含 #1932、#1943、#1955、#1954、#1947、#1953 等增量；卡片有區分合併子項與未結案母項。**PR merged 不等於整張母任務完成**，本 review 不會據此改寫其 canonical 狀態。
- W17 正確保留 AVM 資產價值與 SiteEconomics 未來現金流／稅盾的分工；不能為減碼強迫共用 simulator。
- W18 正確區分正式 CP-SAT 與 reference solver，不應把 reference 當死碼刪除。
- W23/W24 有保留遷移與舊 job 終態處理責任，沒有因「多入口」先刪現用 operator 或 frozen external producer。
- W21 指向的原六旅程是 `operations/growth/expansion/governance/franchise/intake`，與原 runner 一致。不要另把六個模型模組定義成六旅程，或在沒有 runner 證據時任意擴張其 blocker。
- 文件明列 `authoritative_task_registry=false`、`dispatch_performed=false`；角色分工與建議路徑不是已指派、已執行或授權覆蓋其他候選。

## 審查方式與限制

逐卡讀 README/JSON、以 Python 檢查 ID/依賴圖/本地路徑，再沿 scoring worker、finance adapter、CP-SAT、Forecast model adapter 與六旅程宣告查核。沒有重跑本次規劃列出的開發驗收命令，沒有部署、操作正式資料或進行新的 GitHub approval。本 review 的具體程式事實綁固定 SHA；仍開啟 PR 是否新增提交或剛合併，交付者應沿已讀 GitHub 快照在發布前確認，不可把本 review 當即時任務狀態庫。

## 修正後確認 — 2026-12-15（Asia/Taipei）

依整合者通知，只讀確認更新後 README 與 JSON 中原 5 項 finding、2 項補正，**全部已關閉**。此處「關閉」僅表示工作卡的規劃缺陷已修正，不代表卡片開發或指定環境驗收已完成。

| 原項目 | 確認結果 | 更新證據 |
|---|---|---|
| Finding 1：W13 正式 score owner | CLOSED | README／JSON 均加入四個 score owner 檔與既有 worker registry；入口明列初評／重評不同生命週期；驗收包括重試不重複保存、stale fence 拒絕、重評不重新開啟 initial job／promotion。 |
| Finding 2：W17 NetPlan integration owner | CLOSED | 明列 `NetPlanEmgiIntegrationService` 與 `modules/netplan/integrations/emgi.py`；W17 不再持有 `production.py`；驗收明定 adapter 不重算 SiteEconomics、solver 只消費核對後輸入，核准 evidence 沿原 owner。 |
| Finding 3：W17／W13 語意互等 | CLOSED | W17 步驟與驗收改成財務文件及既有 adapter 的同版交付；正式 v3 job/UI 接線交 W13、報告／export 交 W29，明文不等待兩者才交付。既有依賴方向因此可成立。 |
| Finding 4：W14 HeatZone 路徑 | CLOSED | README／JSON 均改為現存 `modules/heatzone/v3/absorption.py`。 |
| Finding 5：W31 模型執行 owner | CLOSED | README／JSON 均指 `RegisteredEstimatorForecastEngine`、現有 engines 與 `forecast_training.py`；訓練接 W20 原 owner，不在空目錄另建 pipeline。 |
| 補正 1：W18 固定基準事實 | CLOSED | 已改述共用 model 尚未約束 period_key、正式 CP-SAT 跨期證據待 #1931 候選驗證；移除對舊盤點「只看 reference」的無證據歸因。 |
| 補正 2：W22 視覺收據 | CLOSED | 收據路徑明列「原任務待產生收據」，沒有被表達成現存核准。 |

原六旅程清單亦已在 README 明列 `operations/growth/expansion/governance/franchise/intake`。本次僅讀上述修正並追加此確認；沒有重跑測試、擴大審查、修改正式文件、改任務狀態或作 canonical approval。


## 第二輪複查補充 — A0～A5、W35/W36（2026-12-15）

原審查只涵蓋 W01～W34；本段是作者自述的修改紀錄，不是獨立審查。W35、W36 尚待獨立審查。

- A0：核對 #1960 merged_at `2026-12-15T04:56:58Z`，交付 Forecast 24w、觀測狀態與分群品質；W02 改為已結案；唯一待決問題為歷史中段訂單更正觸發成熟度拒絕、使整批 Forecast 載入失敗，交原 owner 決定處理方式。未重跑其 tests/runtime。
- A1：W22 移除已刪 apps/web/src/components owned_paths；FeatureFlagGuard 已刪，全 UI 旗標守門仍逐 route/API/job 驗收。
- A2：W21 移除 W32，因 runner Intake 接受 approved listing source 或 authorized manual assisted entry；W32 加入 W26；W18/W19 改 P0。
- A3：W11 加 geocoderClient.ts、HeatZoneMap.tsx、geocoderClient.test.ts 及測試命令；程式碼核對環境變數與 map config 呼叫。
- A4：同步指定 full-index SHA 4a39bbd53f52c655abfa5472639ddca12402191fc1fe30b55cb662336569af73 / 70,060 bytes；複查方已於 2026-12-15 在完整 clone 重算一致：SHA-256 4a39bbd53f52c655abfa5472639ddca12402191fc1fe30b55cb662336569af73、70,060 bytes。
- A5：WEB_API_BINDING_MATRIX 不再把 DataSourceBadge 列為 active；資料可用性由 operatorDataMode 與 OperatorDataUnavailableGate 顯示；loadApiBinding() 只供 Network find-areas loader 使用。
- W35/W36：新增 core-ops staging→production 與 main follows production 工作卡；只新增文件，沒有執行部署/GO/main promotion。
- 去重：補列 #1806、23959 closeout、Terraform IAM、#137/#138 原 owner 判斷。

本輪只改文件；未登記任務、未改 workflow、未部署、未改 registry、未簽 GO、未推 main、未改 .orchestrator/config.json。
