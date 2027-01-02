# 12 月 29 日執行讀回

[工作卡總表](README.md) · [驗證摘要與執行版本](verification/execution-readback-2026-12-29.json) · [12 月 27 日的歷史讀回](execution-readback-2026-12-27.md)

本頁依作業時間記錄，時間均為 UTC。ODay Plus 採 [Dev 1159b5cdd](https://github.com/alfloop-dev/odayplus/tree/1159b5cddabd20ef75854038305b0b2706fc83b8)，資料平台採 [44da8c6d](https://github.com/alfloop-dev/oday-data-platform/tree/44da8c6d2b4aa77c1e2401b273219829afded74e)。模擬資料讀回修正在 [#2271](https://github.com/alfloop-dev/odayplus/pull/2271)，尚未整合進這個 Dev。

## 訂單與模型

### W01 訂單

[最後的唯讀核對](https://github.com/alfloop-dev/odayplus/actions/runs/52187437923/job/161379303196) 在 12 月 27 日 23:23 顯示，第 1–57 步完成，未結清 0，145 筆來源訂單缺漏及內容差異都是 0。之後 [28 日](https://github.com/alfloop-dev/odayplus/actions/runs/52208063752) 與 [29 日](https://github.com/alfloop-dev/odayplus/actions/runs/52431568936) 的每日作業成功，仍須重新讀回現況。

[交接文件 #2195](https://github.com/alfloop-dev/odayplus/pull/2195) 已合併。[工具 #2269](https://github.com/alfloop-dev/odayplus/pull/2269) 由核對過的提交 `887515ea969e40ca783013206d67f0d584d56f78` 合入 seed `ebd44ba38225`。[合併後的離線檢查](https://github.com/alfloop-dev/odayplus/actions/runs/52564844910/job/162641256527) 通過，gate 與 run 均略過。原計畫離線檢查為 58 步及 145 筆，30 項隔離 PostgreSQL 回歸通過。

[執行卡 #2261](https://github.com/alfloop-dev/odayplus/pull/2261) 保留第 34–52 步合批、派送方式及停止標籤的審查意見。16:39 原卡登錄了接受 33–57 步既有結果和偏差、只執行一次模擬第 58 步的裁定。按原看板等待 Orchestrator 處理退回事件 v47，由指派的 worker 確認沒有其他載入並先唯讀核對，再按核准範圍派出第 58 步，核對執行結果和最後唯讀收據。未重派任何歷史批次，未更動停止標籤。

### W02 與 W20 預測讀回

[原 CLI 的修正版](https://github.com/alfloop-dev/odayplus/blob/727fc667a81ef48a8d824b13b7dc9f95e519af79/docs/evidence/runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/simulated_history_readback.py) 以固定種子 20261111、截至 2026-12-02、10 店、210 天重跑。原始輸入為模擬資料，使用本機一次性 PostgreSQL 與 PostGIS。收據標示 SIMULATED。

| 核對項目 | 實測 |
|---|---|
| 訂單落地 | 5,742 筆來源、交易、不同來源血緣各 5,742。12 筆跨台北日期，仍各只落地一次 |
| 訂單批次 | 213 次成功，首輪核對通過。資料庫已清理 |
| 觀測 | 2,092 個正收入店日、18 個僅失敗或退款的店日。沒有把未知日補成零。本批有效零收入日為 0 |
| 每日預測資料 | 1,544 筆符合基礎條件，具有品質量測的筆數為 0 |
| 4、8、12、24 週 | 1,211、951、699、96 筆候選，共 2,957 筆 |
| 快照 | 2,957 筆缺少 `confidence`，准入 0。命令退出 1，留下拒絕摘要，未產生跨模組核對或重跑成功證據 |

[欄位規格](https://github.com/alfloop-dev/odayplus/blob/1159b5cddabd20ef75854038305b0b2706fc83b8/docs/data/MODEL_READY_FIELD_LINEAGE.md#L73) 分開定義資料來源完整性及預測信心。下一項輸入是具來源、量測時點與版本的預測信心。驗證不得代填常數。原 10 店批次的 SiteScore 合格 0 筆，HeatZone 沒有列，AVM 缺成熟的實現交易結果。以下效能測試使用另一批資料，分母分開。

快照及拒絕路徑的 137 項測試通過。另以 3 店測試明示提供測試用信心值，通過快照保存、重載、全量重播、跨模組重用及財務對帳。該測試不提供 10 店批次缺失的預測信心。

### W20 模型盤點與訓練工具

[Dev 上次盤點](https://github.com/alfloop-dev/odayplus/actions/runs/52189822589/job/161386656170) 在 SiteScore 達 180 秒上限，筆數未知。[#2230](https://github.com/alfloop-dev/odayplus/pull/2230) 已部署。以[專案效能測試](https://github.com/alfloop-dev/odayplus/blob/1159b5cddabd20ef75854038305b0b2706fc83b8/tests/integration/benchmark_model_ready_geo_inventory.py)在隔離 PostgreSQL 16.9 比較 4 租戶、384 店、38,400 筆交易及 61,824 筆血緣。舊查詢 180.22 秒逾時，新查詢 29.98 秒，經原 release 入口 29.07 秒。120 筆合格，分割為訓練 72、驗證 24、測試 24。未重跑 Dev 盤點。既有 inventory 工作會先安裝 views，仍須由原流程執行。

[訓練工具 #2206](https://github.com/alfloop-dev/odayplus/pull/2206) 按 seed `ebd44ba38225` 及 Dev `1159b5cddabd` 的工作流程覆蓋順序驗證，29 項通過。基準與候選的驅動程式均有第 426 行的 I001 匯入排序提示。為保持與原交接補丁一致，未改該處。未執行雲端訓練、登錄、晉級或回滾。

## W21 與 W25 六組業務旅程

[Dev 部署 52531949718](https://github.com/alfloop-dev/odayplus/actions/runs/52531949718) 的環境檢查 83/83。重算兩份部署附件的 SHA-256，並以原 runner 核對提交與 manifest 摘要相符。`dev-admin` 允許 `SIMULATED`。正式收據未附，六組均為 `NOT_ADMITTED`。兩租戶的啟用受邀帳號各有 10、7 個，仍須逐一核對角色、授權、資源及反向拒絕。建立帳號前先核對既有邀請，避免重發。

| 旅程 | 最近可核對的情況 | 接回原卡要驗的項目 |
|---|---|---|
| 加盟主 | 04:53 在 `cfede160fb34` 執行 SIMULATED，40/41 通過，缺 `audit:report`。[#2266](https://github.com/alfloop-dev/odayplus/pull/2266) 已在之後部署 | 用綁定部署版本的授權 scope 及既有角色重跑。讀回同一回報、業務稽核、本人門市與外店拒絕 |
| 成長 | 前次核對缺活動來源快照及 AdLift 報表 | 核對 campaign 的來源、活動結果、報表與持久紀錄 |
| 營運 | 前次核對外租戶沒有可選議題 | 兩租戶各核對一筆議題及處置歷程 |
| Intake | 前次核對清單沒有可選案件 | 從現行入口核對案件、政策、工作結果與稽核 |
| 展店 | 前次核對沒有可用的網路調整門市與 AVM 報表 | 核對候選、版本、門市、報表和畫面讀回 |
| 治理 | 部署收據顯示兩租戶完成的 SiteScore 決策都是 0 | 兩邊各須完成決策、核准與匯出。這項只影響治理 |

[旅程測試](https://github.com/alfloop-dev/odayplus/actions/runs/52562102264/job/162631836512) 1,775 項及[證據驗證](https://github.com/alfloop-dev/odayplus/actions/runs/52562102264/job/162631836943) 2,239 項在 GitHub 通過，均排除需要實機環境的案例。本機重跑其中 81 項均通過。另有 9 項針對已部署版本的回歸通過，使用隔離 PostgreSQL 和 SQLite 核對交易回滾、併發重送、跨程序重啟讀回、身分及稽核內容。

舊執行目錄已不存在，本次環境未取得綁定新版的授權範圍與角色執行入口。這一輪未對 Dev 發出業務寫入。沿 [#1891](https://github.com/alfloop-dev/odayplus/pull/1891) 保留同版完整收據和畫面驗收的要求。

## W08、W09 與 W32 獨立 Collector

[平台准入清單](https://github.com/alfloop-dev/oday-data-platform/blob/44da8c6d2b4aa77c1e2401b273219829afded74e/docs/evidence/runtime/DPF-EMGI-CROSS-HOST-READINESS-261227/cross-host-readiness-audit.json) 的 7 項實機條件皆未通過。對版本內的 ConfigMap 執行原生 `--assert-sources-off`，16 個來源全關閉、16 份核准收據皆空。14 個來源尚未採集，另 2 個沒有真實端點。依[平台手冊](https://github.com/alfloop-dev/oday-data-platform/blob/44da8c6d2b4aa77c1e2401b273219829afded74e/docs/runbooks/emgi-platform-runtime.md#L175-L177)核對範例檔只供樣板用途後，補齊離線檔案集。原生 `--check --gate` 通過，[既有發布收據](https://github.com/alfloop-dev/oday-data-platform/blob/44da8c6d2b4aa77c1e2401b273219829afded74e/docs/evidence/runtime/DPF-EMGI-LIVE-ROLLOUT-001/live-rollout-receipt.json) 綁定同一映像摘要。沒有查詢即時叢集或開啟來源。

以合成的停車資料執行兩個專案原有的發布與消費流程，同機分程序測試 4 種停用原因、2 種撤回狀態和 4 個階段。32 次讀取的其他租戶均取不到資料，摘要及快照相符。**停用來源後仍要撤回已發布版本。**

| 階段 | 消費端仍能讀取 |
|---|---|
| 發布完成 | 8/8 |
| 停用或撤銷核准，尚未撤回 | 8/8 |
| 已暫停或撤回 | 0/8 |
| 已撤回後恢復原設定 | 0/8 |

每次撤回影響 3 份產品，重送撤回影響 0 份，原始文件位元組不變。實機仍須由 Ops 依[原交接手冊](https://github.com/alfloop-dev/oday-data-platform/blob/44da8c6d2b4aa77c1e2401b273219829afded74e/docs/runbooks/emgi-collector-handoff.md)提供主機准入，落實隔離、受控對外連線、工作身分與來源授權，再做三類真實採集、跨主機讀回、畫面、停用撤回及具名驗收。
