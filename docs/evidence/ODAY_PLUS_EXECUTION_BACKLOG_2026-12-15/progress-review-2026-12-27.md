# 12/27 開發進度複查與接手順序

**先沿現有任務取證。** 本次查核 36 張卡、16 項外部來源與 5 項管理能力。14 張卡的下一步是指定環境驗收。這個數字僅描述工作性質，不代表 14 張已驗收。W11 與 W33 共用一個實作任務，W27 保留原結案紀錄。

[總表與詳細工作卡](README.md#cards) · [JSON 索引](work-items.json) · [提交與部署摘要](verification/progress-snapshot-2026-12-27.json) · [文件核對結果](verification/progress-document-checks-2026-12-27.json) · [12/20 歷史報告](progress-review-2026-12-20.md)

**[後續執行紀錄](execution-readback-2026-12-27.md)**　下列版本與 PR 狀態為原查核時間點。之後 #2196、#2199 已合併，seed 工具修正另見 [#2206](https://github.com/alfloop-dev/odayplus/pull/2206)。W25 已接回 #1891，分別核對加盟主 SSR 與市場情報 BFF。

## 一、接下來要先確認的事

| 可並行的工作 | 沿用的任務與證據 | 交接時要取得的結果 |
|---|---|---|
| [W01](README.md#w01)–[W03](README.md#w03) 訂單及樣本 | [#2194](https://github.com/alfloop-dev/odayplus/pull/2194) 記錄核准。[#2195](https://github.com/alfloop-dev/odayplus/pull/2195)、[#2196](https://github.com/alfloop-dev/odayplus/pull/2196) 仍為候選 | 先看原批次逐步收據與實際載入的 seed 版本，再核對分母。暫停時即使退出碼為 0，也不能推論已完成 |
| [W14](README.md#w14)、[W20](README.md#w20) 模型 | [#2190](https://github.com/alfloop-dev/odayplus/pull/2190) 修 Gate 2 報表，[#2192](https://github.com/alfloop-dev/odayplus/pull/2192) 查模型啟用條件，兩者仍待審 | 分開核對正式誤差門檻、合格標籤、核准、訓練、推論與回滾 |
| [W21](README.md#w21) 業務旅程 | 母卡 [#1891](https://github.com/alfloop-dev/odayplus/pull/1891)，[#2166](https://github.com/alfloop-dev/odayplus/pull/2166) 已合併，[#2199](https://github.com/alfloop-dev/odayplus/pull/2199) 為前置說明候選 | 逐組準備角色、資料 ID 與同筆讀回。治理額外需要兩個租戶的已完成決策 |
| [W08](README.md#w08)、[W09](README.md#w09)、[W32](README.md#w32) 外部資料 | [DPF #95](https://github.com/alfloop-dev/oday-data-platform/pull/95) 的實機前置盤點與 [#2193](https://github.com/alfloop-dev/odayplus/pull/2193) 的 ODay 消費端候選 | 已發布資料可先驗讀取。主機准入後分別交三類來源的實際軌跡、停止與撤回結果 |
| [W22](README.md#w22)、[W23](README.md#w23)、[W35](README.md#w35) 操作與切換 | [#2037](https://github.com/alfloop-dev/odayplus/pull/2037) 待複驗，[#2184](https://github.com/alfloop-dev/odayplus/pull/2184)、[#2180](https://github.com/alfloop-dev/odayplus/pull/2180) 已合併 | 視覺驗收、Intake 遷移、staging 讀回分開。未獲正式切換核准前保留現用寫入 |

### 資料批次的界線

[第 23–58 步核准紀錄](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/evidence/runtime/ODP-DEV-ORDER-RUN-EXECUTION-261227/approval-record.md) 只證明核准範圍。[原操作手冊](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/evidence/runtime/ODP-DEV-ORDER-RUN-SETTLEMENT-261223/README.md) 區分重讀、結清與每日證明。[DPF #94](https://github.com/alfloop-dev/oday-data-platform/pull/94) 的 lookback 與 [DPF #96](https://github.com/alfloop-dev/oday-data-platform/pull/96) 的分區恢復候選亦分開看待。接手時先從原執行卡核對已完成步驟，避免重送寫入。

[#2015](https://github.com/alfloop-dev/odayplus/pull/2015) 已補模擬批次對帳與中段更正排除。10 店交易、[360 店開店寫入](https://github.com/alfloop-dev/odayplus/actions/runs/50615566198)、每模型 3 列的隔離測試各有用途。對照同一 view 與版本的有效、排除、未知、缺標籤及各資料切分後，才可報訓練分母。W01 先交 manifest，財務、模型與決策的讀回由對應消費卡驗。

## 二、六條旅程各自驗收

[Dev run 52030009768](https://github.com/alfloop-dev/odayplus/actions/runs/52030009768) 的部署版本 `0d737a2b7736`，晚於此版本的程式請另取收據。既有 dev-admin 煙霧測試 16/16、部署檢查 84/84。`full_acceptance.receipt_provided=false`，六組均為 `NOT_ADMITTED`，原因是此 profile 沒有 full 准入。收據未提供本次模擬全六組通過的證據，也不能據此判為六組執行失敗。

前置計數時間為 `2026-12-27T00:54:25Z`。兩租戶已完成 SiteScore 決策分別為 0 與 0。已接受邀請且啟用的角色彙總僅有 operations_manager 1、platform_admin 5，不能據此宣稱各組帳號齊備。[#2192](https://github.com/alfloop-dev/odayplus/pull/2192) 已在處理準備度，標籤核准沿 `ODP-SITESCORE-LABEL-PROMOTION-GATE-261227` 追蹤。

| 旅程 | 必要資料與角色 | 操作後要讀回什麼 | 要求已完成 SiteScore 決策 |
|---|---|---|---|
| `franchise` | 兩租戶的 store_id 與門市範圍 | 本人門市報表與同範圍結果，驗外店拒絕。 | 否 |
| `operations` | 兩租戶的 issue_id | 同步處置與狀態轉換，讀回同一 issue 與歷程。 | 否 |
| `growth` | 兩租戶的 plan_id、主租戶 campaign_id，核准人與建立者分開 | 核對 PriceOps 原因與角色，輪詢 AdLift job 並讀回保存報告。 | 否 |
| `intake` | 兩租戶的 intake_id、可寫 listing 的角色與留存政策 | 讀回案件與來源。另送政策反例，驗 transition、audit、outbox 及 QUARANTINED。 | 否 |
| `expansion` | 兩租戶的 scenario_id、avmready 門市、rebalance_store_id、兩種 class 及 approval_ref | 核對 NetPlan 求解終態與 completedAt，再驗再平衡、方案與核准。 | 否 |
| `governance` | 兩租戶各有待核准的 approval_id 及完成的 evidence_decision_id，另備 approval_ref | 核准與匯出依職責分開。驗本次決策、canonical export、下載與稽核。 | 是 |

[runner](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/delivery_toolchain/e2e/live_business_journeys.py) 允許符合條件的 Dev 使用 `--evidence-class SIMULATED` 與 `--journey`。核對封存版本、帳戶角色、邀請、本人讀回與跨租戶拒絕，勿把單獨 404 計成通過。僅 growth、expansion 及 intake 政策反例在步驟中設 `worker_trigger=True`，按各步實際結果取證。完整工程驗收仍需同版六組收據，LIVE 另需 full。

## 三、外部來源的證據界線

- **已合併**　[DPF #87](https://github.com/alfloop-dev/oday-data-platform/pull/87)、[DPF #90](https://github.com/alfloop-dev/oday-data-platform/pull/90)、[DPF #91](https://github.com/alfloop-dev/oday-data-platform/pull/91)、[DPF #92](https://github.com/alfloop-dev/oday-data-platform/pull/92) 已涵蓋派送、執行、封裝與接收。[DPF #88](https://github.com/alfloop-dev/oday-data-platform/pull/88) 提供五類持久產品。[DPF #93](https://github.com/alfloop-dev/oday-data-platform/pull/93) 的 Collector 發布目前接 Site Context 與 Coverage。[DPF #97](https://github.com/alfloop-dev/oday-data-platform/pull/97) 修正離線測試。
- **仍待准入**　[原始盤點](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/docs/evidence/runtime/DPF-EMGI-CROSS-HOST-READINESS-261227/cross-host-readiness-audit.json) 的七項實機條件均為 false。現有執行身分標為 OFFLINE_UNIT，需另核對獨立主機、實際控制端、出站、額度、留存與逐來源條件。沿用 [#1418](https://github.com/alfloop-dev/odayplus/issues/1418) 已核准範圍。
- **逐來源限制**　[16 項來源](README.md#sources) 中 12 項尚未接正規化。TDX 僅停車有離線發布，CWA 場址欄位與氣象元件待對齊，RIS 總量尚未對帳。Google Places 禁存原文，僅在另有單筆准入時保留 ID 及結論。無真實端點的兩項為 MARKET_EVENTS、BRAND_STORE_LOCATOR。
- **跨主機驗收**　依 [Collector 交接手冊](https://github.com/alfloop-dev/oday-data-platform/blob/52c5378c3fa465fbbd5fc52a1c164675078261e9/docs/runbooks/emgi-collector-handoff.md) 分別保留政府 API、開放資料、核准 HTTP／瀏覽器的軌跡。現行同期間、同範圍再次寫入單一來源可能觸發 `would_drop_sources`。撤銷新工作授權後，還須驗既有版本撤回與 ODay 停止顯示。

## 四、已修正事項只保留回歸

| 歷史工作 | 目前依據 | 尚需核對 |
|---|---|---|
| W14 成熟度 | [#2013](https://github.com/alfloop-dev/odayplus/pull/2013) | 店齡、觀測窗、合法零值與同版收據 |
| W03、W20 品質與核准 | [#2017](https://github.com/alfloop-dev/odayplus/pull/2017)、[#2002](https://github.com/alfloop-dev/odayplus/pull/2002) | 身分錯配、低品質、shadow 自動角色與 CANARY/FULL 獨立核准 |
| W19、W21、W25、W29 角色、匯出與 SSR | [#2028](https://github.com/alfloop-dev/odayplus/pull/2028)、[#1996](https://github.com/alfloop-dev/odayplus/pull/1996)、[#1998](https://github.com/alfloop-dev/odayplus/pull/1998)、[#1999](https://github.com/alfloop-dev/odayplus/pull/1999)、[#2063](https://github.com/alfloop-dev/odayplus/pull/2063) | 同一 action、角色、決策版本與下載內容 |
| W11、W12、W13、W33 展店 | [#2031](https://github.com/alfloop-dev/odayplus/pull/2031)、[#2061](https://github.com/alfloop-dev/odayplus/pull/2061)、[#2027](https://github.com/alfloop-dev/odayplus/pull/2027) | 清單服務保存座標，照片與歷程驗來源，初評和重評驗各自的同筆讀回 |
| W22、W23、W34 旗標與時間 | [#2002](https://github.com/alfloop-dev/odayplus/pull/2002)、[#2052](https://github.com/alfloop-dev/odayplus/pull/2052)、[#2088](https://github.com/alfloop-dev/odayplus/pull/2088) | 同版來源政策與旗標稽核，正式核准保留。遷移依[現行責任表](../../operations/ODAY_PLUS_ASSISTED_LISTING_INTAKE_MIGRATION_ROLLOUT_RUNBOOK.md) |
| W24、W27 退役 | [#2077](https://github.com/alfloop-dev/odayplus/pull/2077)、[#1963](https://github.com/alfloop-dev/odayplus/pull/1963) | 前者追舊佇列終態，後者保留歷史證據即可 |

## 五、發布與查核範圍

[staging 原卡](https://github.com/alfloop-dev/odayplus/blob/bf683659d769fc63d1bff33f550f8a67aa63e330/docs/evidence/runtime/ODP-STAGING-ADMISSION-P10-20261226/README.md) 的 core-ops 候選 `6141dc09a9b7` 有 [build 51999207429](https://github.com/alfloop-dev/odayplus/actions/runs/51999207429)。gate-0 通過，gate-2 有條件通過，gate-1、3、4、5、6 仍 blocked。須補 web/API 實際版本、資料新鮮度與血緣，另核對 production GO、WATCH_PASSED 與回滾目標。[預設分支 workflow](https://github.com/alfloop-dev/odayplus/blob/574dde52b56992b5088aedc74332e2e90fb40b44/.github/workflows/promote-dev-to-main.yml) 仍監聽 dev CI，W36 沿原負責人確認正式對齊條件。

原盤點對照 [ODay Plus](https://github.com/alfloop-dev/odayplus/compare/ee8c9d1bd7cea3350153d0996cc42dd15fe42986...bf683659d769fc63d1bff33f550f8a67aa63e330) 與 [Data Platform](https://github.com/alfloop-dev/oday-data-platform/compare/e6a4c59ec83d6bf840a4021768b8d27d29ae814d...52c5378c3fa465fbbd5fc52a1c164675078261e9) 的固定版本、實際呼叫鏈、相關測試與已存收據。快照只收入相關候選、版本、摘要與計數。未逐行複查全部程式，未執行產品測試、業務操作、部署或外部採集。未修改任務登記、派工、驗收層級或批准狀態。
