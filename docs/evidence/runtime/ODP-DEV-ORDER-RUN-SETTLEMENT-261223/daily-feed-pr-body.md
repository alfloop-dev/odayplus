**請勿直接合併。** 合併到 `seed-dev-data-backfill` 會立即觸發 dev 寫入，需蔡尚志或 Ops 先核准。因此以 draft 開啟。資料全部為 SIMULATED。

## 問題
`seed-dev-orders-daily` 使用本分支的舊 data-platform 程式，不記錄 `window_start`／`window_end`。每天因此多 1 筆未結清 run，使 Forecast 合格數維持 0。

## 修改
- workflow：沿用 `seed-dev-forecast-train` 的既有做法，執行前改用 `dev` 版程式，種子工具保留本分支版本。
- driver：補多天時改成一天一個視窗。多天合成一個視窗時，無法證明任何單日已完整。

## 本機驗證
依 workflow 的步驟換成 `dev`（a163a0799d）程式，用隔離 PostgreSQL、記憶體版來源與合成訂單，執行真正的 driver 和 Forecast 匯出：
- 補 3 天產生 3 筆 SUCCEEDED run，都有時間窗，未結清 0 筆，三天都有單日證明。
- 既有訂單的 `observation_time`／`ingested_at` 不變。
- 匯出涵蓋最近 60 天（2026-10-24 至 12-22）、15 家店、893 個店日，與來源有成功訂單的店日完全一致，品質皆為 1.0。部分店少 1–2 天，是來源當天沒有成功訂單。

未驗證：GitHub runner 上的實際 workflow、真實 dlt、Mongo 與 Cloud SQL。這條本機檢查是一次性腳本，未加入本 PR。

## 核准後
- 合併會執行一次每日餵送和後續 Forecast 匯出。完成後確認新 run 的 `window_start` 不為 NULL。
- 這不會修復既有未結清 run；步驟見 dev 分支 PR（ODP-DEV-ORDER-RUN-SETTLEMENT-261223）的操作手冊。
- 回復：revert 本 PR。revert 同樣會觸發一次寫入。

🤖 Generated with [Claude Code](https://claude.com/claude-code)
