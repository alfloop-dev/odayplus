# ODay Plus 專案進度與剩餘工作複查

> **12/20交付註記（歷史快照）：** 以下為12/16固定基準。原清理#1963與NetPlan#1931、角色#1982/#1985已有後續合併；SSR/Growth與治理匯出另有#1996–#1999候選。最新狀態、分級驗收及修正工作見 [12/20報告](progress-review-2026-12-20.md)，不把舊狀態當現在未完成項。

日期：**2026-12-16，Asia/Taipei**。
產品查核基準：[dev 72da41adccb6](https://github.com/alfloop-dev/odayplus/tree/72da41adccb63f44180f220e9f519ad96d844784)。
外部資料平台基準：[dev e6a4c59ec83d](https://github.com/alfloop-dev/oday-data-platform/tree/e6a4c59ec83d6bf840a4021768b8d27d29ae814d)。
接續文件：[36 張詳細工作卡](README.md)、[機器可讀工作清單](work-items.json)、[本輪證據快照](verification/progress-snapshot-2026-12-16.json)。

本輪更新原 PR #1963，原分支讀取頭為 053298ba016e。工作卡是開發交接文件，沒有新增派工、改原生任務狀態、合併程式、部署或簽署 GO。**營業資料先採 SIMULATED、外部資料真實取得、另設獨立 Collector 主機**的需求維持不變。

## 1. 現在進度的判斷

**主要功能的工程實作與 Dev 部署持續前進；完整第一版仍待外部資料鏈、幾個產品接線、六組實際業務流程及正式發布驗收完成。**

這次與原 12/15 清理基準 33a04ad810d3 比較，dev 的 first-parent 新增 18 次 PR 合併，異動 94 個檔案。合併內容包含真正產品程式、資料契約與訓練流程，也有大量驗收工具／測試補強；提交數、測試數或檔案數不能直接換算產品完成率。各功能應按「實作、合併、指定環境部署、實際業務驗收」分別認列。

| 面向 | 本輪可認列成果 | 仍未達成的完成條件 |
|---|---|---|
| 模擬營業資料 | Forecast 四週期、觀測語意；360 店 opening lineage；統一模擬來源契約已有交付 | 跨 Forecast／SiteScore／財務／決策同批版本對帳；合格訓練分母與指定環境讀回 |
| 產品前後端 | PriceOps、LearningHub、NetPlan、AVM、治理等均有實作及現用入口；無網址人工進件已合併 | 地址採用、照片／附件、部分評分服務與 AdLift 報表映射仍有接線缺口 |
| 模型與決策 | 實際 LightGBM 隔離訓練、temporal／OOF、發布收據、成熟效果及回滾檢查已補強 | 品質欄位、90 日成熟、驗證紀錄綁定、完整指定環境訓練／推論／registry 證據 |
| 營運四燈與根因 | 營收相關 Forecast alerts、issue／處置框架存在 | 四個業務維度尚未齊備；十一類根因仍缺 Stage C 證據產生 |
| 外部資料 | 現有 API／reader／normalizer／policy、來源核准與消費端驗證可沿用 | 獨立主機四段實作、五種資料產品持久發布、真正 transport、跨主機讀回 |
| 六組業務流程 | #1930 runner／gate 已合併，拒絕不完整／矛盾證據 | 沒有新的六條完整 HTTP／UI 實跑與逐筆持久化、audit 收據；#1982 邀請驗證仍在 review |
| Dev 環境 | 72da41 已於 12/16 19:52 完成 Dev deploy | dev-admin 範圍不含完整業務驗收；不能推定 production 已更新 |
| 正式環境與 main | 最新可查 production 成功收據為 23959badb6e5 core-ops，已有 12/8 WATCH_PASSED | 新候選 staging／production 收斂、發布前置與 main 跟隨 production 的流程仍待完成 |
| 廢碼清理 | #1963 已有實際清理差異、原候選 CI 成功；本輪核對 patch 可套到最新 dev | PR 仍 Draft，未完成正式 reviewer／task-review-gate、合併與部署 |

主要依據：[Forecast #1960](https://github.com/alfloop-dev/odayplus/pull/1960)、[seed #1958](https://github.com/alfloop-dev/odayplus/pull/1958)、[action-outcome #1959](https://github.com/alfloop-dev/odayplus/pull/1959)、[模型 #1970](https://github.com/alfloop-dev/odayplus/pull/1970)、[六旅程 #1930](https://github.com/alfloop-dev/odayplus/pull/1930)、[外部 consumer #1929](https://github.com/alfloop-dev/odayplus/pull/1929)、[Collector catalog #86](https://github.com/alfloop-dev/oday-data-platform/pull/86)。

## 2. 本輪確實增加的完成項目

| 原工作／PR | 目前狀態 | 交付的實際範圍 | 保留的界線 |
|---|---|---|---|
| W02／#1960 | 已合併，已有原卡結案紀錄 | Forecast 4／8／12／24 週、觀測狀態、同內容重投冪等 | 歷史中段訂單更正仍有成熟度處理策略待定；不用真實營業資料不算缺陷 |
| W03／#1958 | 已合併 | 360 店開店日期／來源、640 筆 lineage、PIT 與本機 registry 對帳 | 360 店 opening-only 不等於 360 店合格訓練資料；指定 Dev 全模型訓練另驗 |
| W10／#1929 | 已於 12/16 15:24 合併 | Listing 跨文件讀回、Coverage freshness／conflict、共同 evidence／digest 驗證 | 真 transport 屬 W09；真外部資料跨主機鏈屬 W32 |
| W19／#1959 | 已於 12/16 05:36 合併 | PriceOps／AdLift／Intervention 的 action-outcome、來源版本、鎖、回滾與持久化整合 | 指定環境 UI／HTTP 回放及 Growth 報表映射尚待證明 |
| W20／#1956、#1970 | 均已合併 | 分期回測收據一致性、真正估計器訓練、temporal／OOF、FAILED 收據與發布保護 | 成功測試使用合成資料及隔離 transport／SQLite 等；部分採測試門檻，不能當正式品質通過 |
| W14／#1937、#1980、#1981 | 均已合併 | M6／M12 店齡／成熟度、收據回驗、HeatZone 觀測窗不得超過 as_of | 90 日成熟規則、粒度仍有缺口；固定暖機曲線沒有因此變成已校準曲線 |
| W21／#1930 | 已於 12/16 19:07 合併 | 六旅程 runner／gate 與大量離線回歸；PriceOps 原生 solver／durable repository 有隔離檢查 | PR 明載沒有實跑任何 SIMULATED／LIVE 六旅程；診斷 BLOCKED 且零請求只證明拒絕行為 |
| W23／#1968 | 已於 12/16 06:29 合併 | 無網址人工進件沿原表單建立、同案補錄、原回執與防重送 | 整體 migration／shadow／canary／rollback 仍未驗收；不重寫另一套表單 |

來源：[#1956](https://github.com/alfloop-dev/odayplus/pull/1956)、[#1937](https://github.com/alfloop-dev/odayplus/pull/1937)、[#1980](https://github.com/alfloop-dev/odayplus/pull/1980)、[#1981](https://github.com/alfloop-dev/odayplus/pull/1981)、[#1968](https://github.com/alfloop-dev/odayplus/pull/1968)，其餘如上一節。時間使用 GitHub merged_at，與 merge commit 的作者時間不同。

原 #1899 仍 open，部分 seed 成果已由 #1958 交付；接手者應核對它剩餘的 registry／指定環境範圍，不能把同一份 seed 實作重複合併。#1847 目標是 seed-dev-data-backfill，PR 明列合併會觸發 Dev 資料寫入，仍需走原資料操作准入，不能視為一般無用分支刪除。來源：[舊 #1899](https://github.com/alfloop-dev/odayplus/pull/1899)、[#1847](https://github.com/alfloop-dev/odayplus/pull/1847)。

## 3. 現在最需要完成的工程工作

### 3.1 外部資料從獨立主機到產品的完整路徑

DPF dev 自 #86 後未前進。完整 tree 共 800 項、未截斷；四張 Collector 卡對應的 runtime／bundle／intake／publication、部署與測試路徑尚未交付。這表示 **repo 內還沒有可驗收的獨立主機實作與收據**，不以 repo 盤點推論任何未入庫遠端主機的實際存在狀態。

| 接回原卡 | 開發單位要交付的內容 | 完成時必須看見 |
|---|---|---|
| W04／DPF-COLLECTOR-RUNTIME-001 | 獨立主機容器、唯一 job runner；重用原來源 adapter，依 EMGI job／lease 執行 | 指定 host／image SHA、實際 job 收據、停止／失效後不再請求來源 |
| W05／DPF-COLLECTOR-BUNDLE-001 | 有身分驗證的不可變 HTTPS pull bundle | exact bytes／長度／hash／source／job／policy 綁定，重讀與撤銷行為可核對 |
| W06／DPF-COLLECTOR-INTAKE-001 | 把 pull 結果接回既有 retention／normalizer／quarantine | 原始證據與 canonical 結果持久讀回；重啟／重送冪等，不重新抓來源 |
| W07／原五個 DPF-DP owner | Coverage、MarketCell、Catchment、SiteContext、Acquisition 的真正持久發布 | 不同地區／期間可由另一 process 查回相同版本與 backing evidence |
| W09／原 ODay client／facade owner | 真正 DataPlatformTransport 及 composition 注入 | 重啟後產品仍讀到已發布資料；缺件／過期／拒絕保持明示 |
| W32／DPF-COLLECTOR-PUBLISH-001 | 跨 repo 協調與整條讀回收據 | 原 catalog 規定的至少三類來源，capture→retention→publication→authorized consumer 全程版本一致 |

現有 DataPlatformTransport 仍只有 protocol 與 InMemory 實作，live 未注入時明確回 MARKET_INTELLIGENCE_PRODUCTION_BINDING_REQUIRED。五種資料產品中，四種 asset 仍只回 metadata；SiteContext 雖有真正組裝／hash 校驗，但仍固定信義區／2026-08，尚未交付另一 process 可讀的持久文件。

**來源採集不全部重寫。** 16 來源原核准、API／reader 與 normalizer 保留；優先修 MARKET_EVENTS placeholder、失效品牌入口、591 尚未成為現用來源、Survey 正式 asset 仍有硬編示範審核結果等具體缺口。人流資料須保留站點、行政區、街道量測／估計的粒度，不把捷運站量當店門人流。

程式依據：[DPF 原四卡](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/docs/design/emgi/v0.4.1/tasks/definitions/platform-integration.json)、[coverage asset](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/src/oday_data_platform/defs/products/coverage.py)、[site context asset](https://github.com/alfloop-dev/oday-data-platform/blob/e6a4c59ec83d6bf840a4021768b8d27d29ae814d/src/oday_data_platform/defs/products/site_context.py)、[ODay client](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/external_data/infrastructure/data_platform_client.py)、[composition](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/api/oday_api/main.py)。

Collector 只執行工作，EMGI 保留來源核准／排程／dispatch／停止／lease 的單一責任。四張 Collector 卡的 owned_paths 已按原 catalog 校正；被重用的 parser、retention、publisher 明列為唯讀入口，改動回原 owner。

### 3.2 六組 SIMULATED 業務流程

W21 目前有三個具體交付切片：

1. **七角色邀請／接受證據：** 接 #1982／ODP-SIM-JOURNEY-INVITE-261213。已經有 review 候選，尚未合併；不另做第二個身分驗證器。
2. **PriceOps 稽核理由：** 原 API 的 simulate／optimize／activate／approve 未把真正 reason 寫進同一 audit 事件。沿原 transition／audit owner 修正，與 plan history、action、correlation、idempotency 對帳。
3. **實際逐條執行：** 同一 API／Web SHA、模擬租戶、角色、scope 與資料版本，跑 Operations、Growth、Expansion、Governance、Franchise、Intake，逐筆保留寫入 ID、GET、audit、worker 終態、重送與跨範圍拒絕證據。匯出／核准必須由正確角色操作，不放寬角色或自我核准；收據保存 runner hash 與 receipt seal。

Intake 可使用已准入 Listing 或授權人工輔助進件；**Collector 全鏈完成不是六旅程模擬驗收的必要前置**。這兩條工程線可以平行。

來源：[六旅程交付與未驗項 #1930](https://github.com/alfloop-dev/odayplus/pull/1930)、[七角色候選 #1982](https://github.com/alfloop-dev/odayplus/pull/1982)、[PriceOps 現用 audit owner](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/apps/api/app/routes/priceops.py)。

### 3.3 四個營運維度與處置

使用者要的是 **營收、費用單位量、客服主題、設備停機**四個維度。現行 StoreOps materializer 只有 demand 綁 Forecast alerts，其餘 operations／staffing／margin 為 None。四種告警顏色與四個畫面槽，不能作為四個業務指標已齊的證據。

W28 應先定同一資料契約中的維度、單位、分母、觀測窗、門檻及 unknown，再以同批模擬成本／服務量／客服／設備事件補齊 producer，接原 materializer→issue→intervention。W15 的十一類根因 Stage C 仍需可追溯來源；W30 補上命令申請、上游回覆與失敗／逾時／不明結果，不能只有 UI 顯示選項。

驗收重點：四維均可重算，缺資料顯示 unknown，重放不重建處置，畫面／明細／報告引用同一來源版本。來源：[materializer](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/opsboard/application/store_ops_materializer.py)、[根因 owner](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/forecastops/application/root_cause_evidence.py)。

### 3.4 模型／資料品質的精確修補

以下切片接回 W14／W20，不另建訓練、回測或模型發布系統。本輪將這兩卡的**工程修補**建議提升 P0；真實營運校準仍留後續階段，沒有改原生 task registry。

| 精確切片 | 目前缺口 | 既有責任入口 | 驗收條件 |
|---|---|---|---|
| W14：90 日成熟度 | 90d mature_records 未依店齡完整核對；M6／M12 已有修正 | opening_outcome、既有 receipt verifier | 不足觀測窗及日期矛盾不得算成熟，合法零營收有效；收據可重算 |
| W20：資料品質欄位 | 正式 loader 沒選完整品質欄位，snapshot mapping 卻可預設 1.0 | ModelSpec／model-ready source→release snapshot | 原低品質數值不變成 1.0；缺測保持未知，沿現行 admission 判定 |
| W20：ValidationRun 綁定 | register／release 共用 owner 未一致核對其模型名／版本；正常 POST 本身會建匹配資料 | LearningHubService.register_model_version／release gate | ModelVersion、ModelCard、ValidationRun 的模型／版本／snapshot 一致；寫入前與發布前拒絕錯配，保留 GET/runtime 檢查 |
| W20：分期／回測語意 | horizon 門檻仍須明確政策；rolling 單點目標與 Forecast h 週平均須對齊；部分 segment key 僅 store_id | 原 backtest／training／validation owner | tenant＋store 分群不混淆，明示每期分母與既定門檻，訓練目標與驗收目標一致 |

這些判斷來自指定 SHA 程式、既有測試與原 PR 已揭露項；本輪沒有新增反例執行，也沒有認定已發生正式錯發布。工程完成後，仍須以 SIMULATED 營業資料在指定環境跑真正模型、artifact、registry／alias、inference、重啟及 rollback，才可認列環境閉環。

模擬比較保留標準店設備假設 **3 大 27kg＋3 中 17kg**。SiteScore 暖機情境的 baseline／enhance 使用同一 cohort；Forecast、SiteScore、HeatZone、AVM 各自以相同時間／地理切分比較，列明模型適用指標、分母、不足與版本。這是工程可比性要求，真實營業成效校準仍留 W26。

依據：[90d 原交回 #1981](https://github.com/alfloop-dev/odayplus/pull/1981#issuecomment-7763115867)、[品質 known-gap 測試](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_model_training_release.py)、[snapshot mapping](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/product_ops/modeling/release.py)、[LearningHub 共用 owner](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/modules/learninghub/application/release.py)、[既有版本讀回測試](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/tests/integration/test_model_registry_artifacts.py)。

### 3.5 NetPlan 多期候選先解決整合失敗

#1931 有多期 CP-SAT 候選與原測試收據，仍未進 dev。最新 merge queue run 49788208224 中，product-lint-unit (2) 有 **1 failed／5779 passed／23 skipped**；首錯為 test_real_netplan_decide_producer_is_root_approval_and_reads_same_record，預期 PASSED 而實際 FAILED。其他產品 lanes 通過。

原 owner／reviewer 應沿該案例比對 NetPlan decide producer、保存結果、approval 與最新 JourneyRunner 契約，修同一候選再送審／入隊。這是已見的整合回歸；本輪沒有重跑或確認根因，不能直接下結論說 CP-SAT solver 本身壞掉。來源：[PR #1931](https://github.com/alfloop-dev/odayplus/pull/1931)、[失敗 job](https://github.com/alfloop-dev/odayplus/actions/runs/49788208224/job/153388946495)。

## 4. 其餘產品缺項仍需完成

| 工作卡 | 剩餘成果 | 完成判定 |
|---|---|---|
| W01／W03／W17 | 模擬資料、模型、財務假設跨模組同版串接 | 同一店／候選／資料批次／假設／模型版本可追溯 |
| W11 | 地址搜尋後採用座標，保存 canonical candidate | 刷新後讀回同一候選；目前 onSelect 仍為 no-op |
| W12 | Listing 照片與更新歷程 | 來源／檔案／snapshot 明確；placeholder 不算取得照片 |
| W13 | SiteScore v3、Feasibility、Economics 接既有 score job | API／worker／UI 讀同一決策結果；不能只留 class 與測試 |
| W16 | 對照店選擇加入店型／店齡／價格／促銷／施工／停機 | 自動取得情境與選入／排除理由；現行按營收配對明列 baseline，補平衡／前趨勢／placebo |
| W19 | AdLift report／job 與 Growth 行動對接、成熟結果讀回 | 同 action／campaign／report／job 可在現用畫面追蹤 |
| W22 | 既有治理／通知／附件五項能力及 F11 | 真操作與二進位內容、大小限制／到期拒絕；同版 7 routes×390／1024／1440 三種寬度、VDC-001～005 |
| W23／W24 | Intake 與 frozen producer 正式遷移／退役 | backfill、reconciliation、shadow、canary、rollback、queue 終態證據齊全才刪舊 caller |
| W25 | SSR／BFF 共用服務身分規則 | 相同使用者與 private API 的讀取結果一致；目前是靜態接線差異，未遠端重現 |
| W29 | 完整預測／選址／估值報告及 AVM 原始附件 | 匯出與畫面同版、檔案內容／hash 可核對；JSON 索引不當原件 |
| W30 | 客服／設備事件→issue→命令→結果→audit | 不明結果不標成功，重送冪等；沿原 integration owner |
| W31 | 轉折「機率」定義與校準標示 | 現行 abs(delta_ratio)×0.8 明列 heuristic；若稱機率須有相應證據 |
| W33 | Market Intelligence 併入 Network 共用上下文 | region／time／candidate／snapshot 一致，保留有效 deep link |
| W34 | Intake evidence 的 canonical freshness | 來源政策／時間判定 fresh／stale／unknown，由後端同一 owner 提供 |
| W26 | 後續真實營運成效與商用品質校準 | 不阻擋上述 SIMULATED 工程完成，另訂真資料驗收 |

逐項程式路徑、原 owner、實作步驟、驗收與驗證命令都已同步在 [README 工作卡](README.md#w01) 及 [work-items.json](work-items.json)。前端九個 feature 的實際接線另見 [Web → API 接線矩陣](../WEB_API_BINDING_MATRIX.md)。

## 5. 發布與驗收必須補齊的部分

### Dev、production、main 是三個不同狀態

| 位置／證據 | 本輪確認狀態 | 解讀 |
|---|---|---|
| dev code | 72da41adccb6 | #1930 合併後的查核基準 |
| 最新 push CI | 49782232252 success | 7 個產品 lanes 按 scope skipped；不是本 SHA 重跑全部產品測試 |
| 最近完整產品 lanes | 78bbb04adc55／49760569702 全通過 | 與目前 dev 差 5 個 E2E tooling／test 檔；精確 scope 記在快照 |
| Dev deployment | 49784285503，12/16 19:52 成功 | 真 deploy job 已執行，profile=dev-admin；不含 full business acceptance |
| production 最新可查成功收據 | 23959badb6e5／47809053296，core-ops | 另有 12/8 WATCH_PASSED；本輪未直接探測 GCP 現場 |
| release registry | f2a97f430890 的舊 staging GO | gate-1／3／4／5／6 blocked，gate-2 只屬舊 staging 偏離 |
| main | 574dde52b569，2026-08-07 | 比上述 production 提交落後 5,329 commits，沒有獨有提交 |
| 最新 main promotion | 49784299841 failure | 舊 candidate／staging GO／E2E receipt 不符新版本；原因已讀到 |

來源：[最新 CI](https://github.com/alfloop-dev/odayplus/actions/runs/49782232252)、[最近完整產品 CI](https://github.com/alfloop-dev/odayplus/actions/runs/49760569702)、[Dev deploy](https://github.com/alfloop-dev/odayplus/actions/runs/49784285503)、[deploy job](https://github.com/alfloop-dev/odayplus/actions/runs/49784285503/job/153387839395)、[production run](https://github.com/alfloop-dev/odayplus/actions/runs/47809053296)、[release registry](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/docs/evidence/gates/RELEASE_GATE_REGISTRY.json)、[promotion failure](https://github.com/alfloop-dev/odayplus/actions/runs/49784299841/job/153375252189)。

W35 下一步是選取當下具有 CI／Dev 部署依據的精確候選，完成同 SHA staging、migration 0033、備份／還原／rollback、適用 gate 收據與具名 production GO，正式發布後再讀 WATCH_PASSED。dev 比最新可查 production 提交已多 **556 commits／374 檔**，不能把舊發布收據套給現在版本。

交件須分別記錄 **candidate C、dispatch_ref、解析後的 evidence dispatch SHA E**。Artifact 與環境必須對上 C；現有 admission 從 E 讀批准文件，且 C→E 僅能含允許的 evidence 變更。若以持續前進的 dev 作 dispatch_ref，原 owner 須協調發布窗口；出現非 evidence 變更時重新選候選／build／准入，不能沿用舊核准或繞過 ancestry check。來源：[現用 admission checkout](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/.github/workflows/deploy-dev.yml#L975-L988)、[C／E ancestry 檢查](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/.github/workflows/deploy-dev.yml#L1107-L1137)。

W36 應讓既有 promotion 流程按 production closeout 選目標，使用不可變 production GO／WATCH_PASSED 收據；不是每次 dev CI 成功就推 dev tip 到 main。原卡「看不到失敗 log」已不成立，本輪已取得具體失敗原因；workflow 修正、首次 main 對齊仍未執行。首次 fast-forward 依既有 owner 的明確授權及 branch protection 執行。

這裡另有兩個必須明訂的完成條件。第一，**production 若回滾到祖先版本，main 無法靠 fast-forward 回到舊 SHA**；正常向前發布的 main=production 規則不能直接套用。原 release owner 尚須定案回滾一致性政策，未定案前暫停自動 promotion，保存不可變 runtime／rollback 指向與 branch 差異，不為追求 SHA 相等而 force push。第二，**在 dev 改 workflow 不等於預設分支已載入新邏輯**；本次 promotion run 使用 main 574dde52 的 workflow。新邏輯須循正式 release 到達預設分支，或採原 owner 確認的受控啟用方案，並讀回實際 run 的 workflow SHA 才能驗收。來源：[現用 promotion workflow](https://github.com/alfloop-dev/odayplus/blob/72da41adccb63f44180f220e9f519ad96d844784/.github/workflows/promote-dev-to-main.yml)、[實際 run](https://github.com/alfloop-dev/odayplus/actions/runs/49784299841)。

F11 的最新可讀 issue 在 12/15 記錄 staging /operator 503、Web LB 未掛 backend group；**這是既有紀錄，本輪沒有重新登入確認**。須由原 Release/Ops 恢復同版驗收入口，再由使用者按原清單操作並交獨立審查。來源：[F11 #1433](https://github.com/alfloop-dev/odayplus/issues/1433)。

## 6. 廢碼、重複入口與文件收斂

### 已做但尚未合併的清理

原 #1963 包含 **18 個程式／測試檔，新增 7 行、刪除 1,781 行，淨減 1,774 行**。本輪以完整 diff 重新計算：

- SHA-256：4a39bbd53f52c655abfa5472639ddca12402191fc1fe30b55cb662336569af73。
- 長度：70,060 bytes。
- 原頭 053298 與原始清理內容一致。
- 對 dev 72da41 的 git apply --check 為 exit 0；僅檢查，沒有套用至 dev。
- 原頭三個 PR workflows 成功、20 個 checks success／1 skipped；GitHub submitted reviews 為空、task-review-gate 未見。

因此正確狀態是 **清理已交付在草稿 PR，尚未合併**。原 184 個前端與 181 個後端回歸保留原日期／環境，本輪沒有重跑。新增文件提交的 CI 另按新 SHA 核對，不能沿用 053298 的綠燈。來源：[PR #1963](https://github.com/alfloop-dev/odayplus/pull/1963)、[原頭 CI](https://github.com/alfloop-dev/odayplus/actions/runs/49696297133)、[本輪 patch 檢查](verification/cleanup-check-2026-12-16.json)。

### 不應以刪碼代替整合的部分

Native／operator Intake、frozen external producer、external-fetch 舊 job 終態 handler 都仍有 caller，依 W23／W24 完成切換證據後退役。SSR／BFF、案件清單／明細、初評／重新評分是各自有效的邊界或生命週期；共用規則應收斂，不能直接刪掉必要入口。SiteScore v3／Feasibility／Economics 屬已規劃的必要能力，缺 caller 要接回 W13，不能為了降低檔案數刪整個功能。

本輪也更新 [Web → API 矩陣](../WEB_API_BINDING_MATRIX.md)，移除過期的「PriceOps／LearningHub 沒有後端」與全域 fixture fallback 敘述。現用入口、缺件行為與尚未證明的 AdLift 報表映射分開列出，避免開發單位再造 API、帳號管理、附件庫或另一個 Operator Console。

## 7. 建議交付次序與工作責任

| 工作線 | 立即可做 | 接續驗收 | 沿用責任 |
|---|---|---|---|
| 產品阻塞修補 | #1982 七角色、PriceOps audit reason、#1931 queue 首錯；W14／W20 精確品質切片 | W21 同版六旅程逐筆實跑 | 原 API／identity／model／NetPlan owners；共用檔案序列整合 |
| 外部資料 | W04→W05；W08 來源可各自補 parser／fixture 隔離與契約 | W06→W07／W09→W32 跨主機讀回 | DPF 原四卡、五種 product owners、ODay client／facade |
| 產品功能完整性 | W28 四維、W11 地址採用、W13 評分接線、W19 報表映射 | W15／W16／W29／W30／W31；同版資料與結果回填 | 原 workspace／service／worker／repository |
| 入口收斂 | W25 身分規則、W33 共用上下文、W34 freshness | W23／W24 具體切換／舊入口退役 | 原 migration／cutover／evidence owners |
| 交付與發布 | #1963 正式審查；W35 新候選準備；W36 promotion 修正 | F11、staging／production／WATCH_PASSED、main 對齊 | 原 reviewer／Release／Ops；不自動代簽 |

已在審查的 #1950／#1967 是開發 Supervisor 修復，應在原候選與共享檔案責任內完成；它們影響交付效率，但不把調度工具的測試數當作產品功能完成。

每次交件至少包含：**實際入口與改動路徑、相同 SHA 的驗證命令／結果、資料與模型版本、持久化／audit 讀回、未完成項、原 reviewer 與必要 CI 狀態**。未找到新 canonical task 的切片由既有 owner／Supervisor 去重登記，本文件沒有建立第二套任務系統。

## 8. 本次查核方法與限制

本次固定 clone 的產品 dev，檢視既有 36 張工作卡、主要 API／UI／worker／模型呼叫鏈、18 次新合併的差異、目前 open PR、DPF 全 tree 與相關來源／產品程式、GitHub Actions jobs／logs／發布收據。README 與 JSON 一起更新，保留 16 來源子項、5 既有能力子項及原始清理測試證據。

本輪實際新執行的檢查只有文件結構／同步／路徑／差異格式、原 code diff hash 與對最新 dev 的 patch apply --check。沒有重跑產品測試、瀏覽器業務操作、六旅程、採集、模型訓練或部署；引用的測試數均歸屬原 PR／Actions。Production 使用最新可查成功收據，沒有聲稱做過即時 GCP 探測。工作卡／PR 狀態會隨新提交變動，後續操作須重新核對當下版本。
