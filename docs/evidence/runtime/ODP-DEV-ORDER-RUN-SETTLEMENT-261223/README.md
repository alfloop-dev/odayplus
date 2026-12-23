# dev 訂單 run 結清：證據與操作手冊

> 資料標示：**SIMULATED**。dev 的訂單全部是合成資料。
> 狀態：**只交付程式與步驟，dev 尚未寫入**。寫入並讀回合格筆數之前，不得宣稱 dev 已修復或模型可訓練。
> 執行需由蔡尚志或 Ops 另行核准。

## 1. 結論

- 任何一筆未結清的 orders run 都會讓 `forecast_store_days` 的 `orders_scope` 為假，因此 Forecast 合格數為 0。這條規則沒有放寬。
- 乾淨的舊格式 run 用現有規則重讀就能結清。另外 **5** 筆需要核准結清，比開卡時多 1 筆：`d665b471` 也需要。它失敗前已寫入 4,190 筆 lineage，現有「空失敗」規則永遠不會接受它。
- **目前有一個前置阻擋**：`d665b471` 寫入的訂單中有 145 筆已從模擬來源刪除，內容無法重現，結清會被拒絕。先還原這 145 筆（第 4 節），否則 dev 的合格數仍是 0。
- 每日餵送若不改用 dev 版程式，每天仍會新增 1 筆未結清 run。修正已推到 `fix/seed-dev-orders-dev-code-261223`（`5b7d6dd42d`），**但 PR 尚未開立**：auto worker 執行 `gh pr create` 未獲授權。

## 2. 重新核對的事實

來源是 GitHub Actions 紀錄（截至 2026-12-23T02:17Z），**不是資料庫即時狀態**。逐筆清單在 `dev-orders-runs.json`；其中 24 筆週視窗 run 的 receipt 因 job 取消而缺失，由 log 推導，`run_id` 為 null。

| 項目 | 2026-12-20 | 2026-12-23（推算） |
|---|---:|---:|
| orders run 總數 | 312 | 315 |
| 已結清 | 223 | 223 |
| 未結清 | 89 | 92 |
| 其中舊格式成功 run（視窗為 NULL） | 84 | 87 |
| 其中需核准結清 | 5 | 5 |

`test_the_dev_reread_plan_settles_every_recorded_dev_run` 把清單放進本機 PostgreSQL，實際 view 得到同樣的 312/223 與 `geographic_order_utc_days` 0 天。

| run | 狀態 | 為何不能自行結清 | 證明所需的重讀視窗 |
|---|---|---|---|
| `9903ec60-76d5-464c-a939-b1ea1b45dd3b` | RECONCILIATION_FAILED | 讀 540 筆，全部早已屬於先前的 run（Actions 43036475386） | 2026-05-01 → 06-01 |
| `a6a6ee0e-7a60-42d8-abe3-b4311658496d` | RECONCILIATION_FAILED | 讀 335 筆，只有 183 筆屬於自己（43706615923） | 2026-10-14 → 10-23 |
| `4d1e4c36-fa3d-47fa-806c-c932117e5a8b` | RUNNING | job 於 2026-11-11 取消（43018462413） | 2026-10-16 → 10-24 |
| `80c261e1-7dc6-49e8-b42d-6314527d5c56` | RUNNING | job 於 2026-12-09 取消（48261658064） | 2026-02-26 → 03-12 |
| `d665b471-3585-43d1-bf11-b40ffe5d6292` | FAILED（CursorNotFound） | 失敗前已投影 4,190 筆（48221187283） | 2026-02-12 → 03-11 |

重跑不會改變 lineage 歸屬（只插入、不覆寫），所以這 5 筆不可能靠重跑變乾淨。

## 3. 結清方式

入口是現有的 `product_ops.data_platform.backfill`，加上 `--settle-run`。同一次執行先完整重讀，再核對內容並記錄核准：

1. 重讀必須從頭開始、讀到結尾、對帳成功、無隔離，且晚於原 run。RUNNING 的 run 必須比重讀早 24 小時以上。
2. 原 run 寫入過的每一筆，都要以相同內容出現在重讀中。
3. RECONCILIATION_FAILED 還要能重現原 run 自己記錄的來源 checksum。
4. 核准人、紀錄人、理由、佐證、核准時間都必填，核准人與紀錄人不得相同。
5. 紀錄寫入 `model_ready.order_run_settlement_approvals`。是否結清仍只由 `model_ready.order_run_settlements` 判定；它不接受時整筆紀錄回滾。

原 run 與既有 lineage 不會被改寫。任何核對失敗都回傳 `SETTLEMENT_REFUSED`、exit 1；乾淨的重讀本身仍會留下紀錄。
系統只能檢查核准人與紀錄人的名字不同，不能驗證身分，所以 `--settlement-evidence` 要指向可查的核准紀錄。

## 4. 前置：還原 `d665b471` 的 145 筆來源訂單

清單在 `d665-orders-missing-from-source.json`，`createdAt` 全在 2026-03-10。這是用產生器重播推得，數字與 log 完全吻合，但**執行前要先用唯讀查詢確認**：

```sql
SELECT l.source_id, r.content_sha256
FROM data_plane.canonical_lineage l
JOIN fongniao_raw.raw_orders r ON r.source_snapshot_id::text = l.source_snapshot_id::text
WHERE l.run_id = 'd665b471-3585-43d1-bf11-b40ffe5d6292' ORDER BY 1;   -- 預期 4,190 列
```

拿 `source_id` 與模擬 Mongo 的 `orders._id` 比對，列出缺少者。還原只補缺少的文件：以 `raw_orders.source_document` 為內容、把 `createdAt`／`updatedAt` 轉回 datetime、只插入不覆寫，並在寫入前重算 `content_sha256`，不符就停止。這是對模擬來源的寫入，需另行核准，本卡沒有提供腳本。

不建議把「來源已刪除」當成結清理由，那等於放寬內容核對。若 Ops 不同意還原，需另行決定規則。

## 5. 執行順序

**A. 先停止新增問題**：開立每日餵送修正 PR（只開不合併），核准後再合併：

```bash
gh pr create --repo alfloop-dev/odayplus --draft --base seed-dev-data-backfill \
  --head fix/seed-dev-orders-dev-code-261223 \
  --title "ODP-DEV-ORDER-RUN-SETTLEMENT-261223: daily orders feed uses dev data-platform code" \
  --body-file docs/evidence/runtime/ODP-DEV-ORDER-RUN-SETTLEMENT-261223/daily-feed-pr-body.md
```

合併本身會觸發一次 dev 寫入。

**B. 安裝本版 view**（合約版本 `2026-12-23.1`）：走既有部署流程，或 `python -m product_ops.modeling.install_views install`。

**C. 依序執行下表。** 必須由舊到新，因為重讀會讓資料的可用時間變成重讀當天，Forecast 訓練會排除在預測起點當時已成熟的 label。`9903ec60` 排在五月各週之後。任何一步不是成功就停止。

| 步驟 | 類型 | 視窗（UTC，含起不含迄） | 結清對象 | 預估筆數 |
|---:|---|---|---|---:|
| 1 | 一般重讀 | 2024-09-15 → 2024-10-13 | `2024-09-15__2024-10-12` | 333 |
| 2 | 一般重讀 | 2024-10-12 → 2024-11-09 | `2024-10-12__2024-11-08` | 353 |
| 3 | 一般重讀 | 2024-11-08 → 2024-12-06 | `2024-11-08__2024-12-05` | 417 |
| 4 | 一般重讀 | 2024-12-05 → 2025-01-02 | `2024-12-05__2025-01-01` | 496 |
| 5 | 一般重讀 | 2025-01-01 → 2025-01-29 | `2025-01-01__2025-01-28` | 554 |
| 6 | 一般重讀 | 2025-01-28 → 2025-02-25 | `2025-01-28__2025-02-24` | 692 |
| 7 | 一般重讀 | 2025-02-24 → 2025-03-24 | `2025-02-24__2025-03-23` | 717 |
| 8 | 一般重讀 | 2025-03-23 → 2025-04-20 | `2025-03-23__2025-04-19` | 818 |
| 9 | 一般重讀 | 2025-04-19 → 2025-05-17 | `2025-04-19__2025-05-16` | 835 |
| 10 | 一般重讀 | 2025-05-16 → 2025-06-13 | `2025-05-16__2025-06-12` | 840 |
| 11 | 一般重讀 | 2025-06-12 → 2025-07-10 | `2025-06-12__2025-07-09` | 835 |
| 12 | 一般重讀 | 2025-07-09 → 2025-08-06 | `2025-07-09__2025-08-05` | 785 |
| 13 | 一般重讀 | 2025-08-05 → 2025-09-02 | `2025-08-05__2025-09-01` | 768 |
| 14 | 一般重讀 | 2025-09-01 → 2025-09-16 | `2025-09-01__2025-09-15` | 402 |
| 15 | 一般重讀 | 2025-09-15 → 2025-10-06 | `2025-09-15__2025-10-05` | 565 |
| 16 | 一般重讀 | 2025-10-05 → 2025-10-26 | `2025-10-05__2025-10-25` | 576 |
| 17 | 一般重讀 | 2025-10-25 → 2025-11-15 | `2025-10-25__2025-11-14` | 610 |
| 18 | 一般重讀 | 2025-11-14 → 2025-12-05 | `2025-11-14__2025-12-04` | 644 |
| 19 | 一般重讀 | 2025-12-04 → 2025-12-25 | `2025-12-04__2025-12-24` | 771 |
| 20 | 一般重讀 | 2026-01-14 → 2026-02-04 | `2026-01-14__2026-02-03` | 2,643 |
| 21 | 一般重讀 | 2026-02-03 → 2026-02-24 | `2026-02-03__2026-02-23` | 3,887 |
| 22 | 核准結清 | 2026-02-12 → 2026-03-11 | `d665b471-3585-43d1-bf11-b40ffe5d6292` | 5,738 |
| 23 | 一般重讀 | 2026-02-23 → 2026-03-16 | `2026-02-23__2026-03-15` | 3,757 |
| 24 | 核准結清 | 2026-02-26 → 2026-03-12 | `80c261e1-7dc6-49e8-b42d-6314527d5c56` | 2,986 |
| 25 | 一般重讀 | 2026-03-15 → 2026-04-05 | `2026-03-15__2026-04-04` | 875 |
| 26 | 一般重讀 | 2026-04-04 → 2026-04-25 | `2026-04-04__2026-04-24` | 897 |
| 27 | 一般重讀 | 2026-04-24 → 2026-05-15 | `2026-04-24__2026-05-14` | 916 |
| 28 | 一般重讀 | 2026-05-01 → 2026-05-09 | `2026-05-01__2026-05-08` | 349 |
| 29 | 一般重讀 | 2026-05-08 → 2026-05-16 | `2026-05-08__2026-05-15` | 352 |
| 30 | 一般重讀 | 2026-05-15 → 2026-05-23 | `2026-05-15__2026-05-22` | 353 |
| 31 | 一般重讀 | 2026-05-22 → 2026-05-30 | `2026-05-22__2026-05-29` | 356 |
| 32 | 一般重讀 | 2026-05-29 → 2026-06-06 | `2026-05-29__2026-06-05` | 357 |
| 33 | 核准結清 | 2026-05-01 → 2026-06-01 | `9903ec60-76d5-464c-a939-b1ea1b45dd3b` | 1,363 |
| 34 | 一般重讀 | 2026-06-05 → 2026-06-13 | `2026-06-05__2026-06-12` | 356 |
| 35 | 一般重讀 | 2026-06-12 → 2026-06-20 | `2026-06-12__2026-06-19` | 356 |
| 36 | 一般重讀 | 2026-06-19 → 2026-06-27 | `2026-06-19__2026-06-26` | 353 |
| 37 | 一般重讀 | 2026-06-26 → 2026-07-04 | `2026-06-26__2026-07-03` | 354 |
| 38 | 一般重讀 | 2026-07-03 → 2026-07-11 | `2026-07-03__2026-07-10` | 355 |
| 39 | 一般重讀 | 2026-07-10 → 2026-07-18 | `2026-07-10__2026-07-17` | 351 |
| 40 | 一般重讀 | 2026-07-17 → 2026-07-25 | `2026-07-17__2026-07-24` | 338 |
| 41 | 一般重讀 | 2026-07-24 → 2026-08-01 | `2026-07-24__2026-07-31` | 333 |
| 42 | 一般重讀 | 2026-07-31 → 2026-08-08 | `2026-07-31__2026-08-07` | 319 |
| 43 | 一般重讀 | 2026-08-07 → 2026-08-15 | `2026-08-07__2026-08-14` | 317 |
| 44 | 一般重讀 | 2026-08-14 → 2026-08-22 | `2026-08-14__2026-08-21` | 303 |
| 45 | 一般重讀 | 2026-08-21 → 2026-08-29 | `2026-08-21__2026-08-28` | 300 |
| 46 | 一般重讀 | 2026-08-28 → 2026-09-05 | `2026-08-28__2026-09-04` | 289 |
| 47 | 一般重讀 | 2026-09-04 → 2026-09-12 | `2026-09-04__2026-09-11` | 285 |
| 48 | 一般重讀 | 2026-09-11 → 2026-09-19 | `2026-09-11__2026-09-18` | 272 |
| 49 | 一般重讀 | 2026-09-18 → 2026-09-26 | `2026-09-18__2026-09-25` | 269 |
| 50 | 一般重讀 | 2026-09-25 → 2026-10-03 | `2026-09-25__2026-10-02` | 256 |
| 51 | 一般重讀 | 2026-10-02 → 2026-10-10 | `2026-10-02__2026-10-09` | 253 |
| 52 | 一般重讀 | 2026-10-09 → 2026-10-17 | `2026-10-09__2026-10-16` | 262 |
| 53 | 核准結清 | 2026-10-14 → 2026-10-23 | `a6a6ee0e-7a60-42d8-abe3-b4311658496d` | 335 |
| 54 | 核准結清 | 2026-10-16 → 2026-10-24 | `4d1e4c36-fa3d-47fa-806c-c932117e5a8b` | 291 |
| 55 | 一般重讀 | 2026-10-23 → 2026-11-12 | `2026-10-23__2026-11-11` | 600 |
| 56 | 一般重讀 | 2026-11-11 → 2026-12-10 | `2026-11-11__2026-11-12 … 2026-12-08__2026-12-09（25 筆）` | 1,043 |
| 57 | 一般重讀 | 2026-12-09 → 2026-12-24 | `2026-12-09__2026-12-12 … 2026-12-22__2026-12-23（12 筆）` | 573 |

合計約 45,600 筆。依過去 GitHub runner 的速度（每筆約 1.3–1.8 秒）約需 **16–23 小時**，要分成多個 job；單步最久是步驟 22，約 2–3 小時。筆數是由 log 推估。

- 若切換每日餵送前又多了幾天，把步驟 57 的迄日往後延，涵蓋所有舊格式 run 標籤的**隔天**；迄日必須已過，否則不算關閉的視窗。
- 環境變數沿用每日餵送 driver 的 `ODP_DATA_*`，另外**必須**設 `ODP_DATA_BATCH_SIZE=20000`。步驟 22 約 5,700 筆，超過預設批次 5,000，跨批次時 Mongo cursor 會再次逾時。

一般重讀（以步驟 1 為例；`--partition-days` 等於整段天數）：

```bash
uv run --frozen python -m product_ops.data_platform.backfill --kind orders --no-resume \
  --start 2024-09-15T00:00:00Z --end 2024-10-13T00:00:00Z --partition-days 28 --max-partitions 1
```

核准結清（以步驟 53 為例）：

```bash
uv run --frozen python -m product_ops.data_platform.backfill --kind orders --no-resume \
  --start 2026-10-14T00:00:00Z --end 2026-10-23T00:00:00Z --partition-days 9 --max-partitions 1 \
  --settle-run a6a6ee0e-7a60-42d8-abe3-b4311658496d \
  --settlement-reason '<理由>' --settlement-evidence '<核准紀錄網址>' \
  --settlement-approved-by '<核准人>' --settlement-approved-at '<ISO 時間>' \
  --settlement-recorded-by '<操作人>'
```

**D. 補每日證明**（約 2,500 筆、71 個視窗，約 1.5 小時）。長視窗不能證明單日，2026-10-14 之後仍需逐日重讀：

```bash
uv run --frozen python -m product_ops.data_platform.backfill --kind orders --no-resume \
  --start 2026-10-13T16:00:00Z --end 2026-12-23T16:00:00Z --partition-days 1 --max-partitions 71
```

這裡必須用台北營業日。UTC 單日視窗會與舊每日 run 同標籤，兩者一起維持未結清，反而新增阻擋（已有測試）。

不建議現在補 2024-09-15 至 2026-03-09 的逐日證明：會多 541 筆 run，而結清 view 的成本隨 run 數快速上升。

## 6. 寫入前後核對

每次寫入前保存，寫入後比對：

```sql
-- 未結清清單：每完成一步，該步對象應消失，且不得出現新的 run
SELECT run_id, status, partition_key, window_start FROM data_plane.ingestion_runs
WHERE source_kind = 'orders'
  AND run_id NOT IN (SELECT run_id FROM model_ready.order_run_settlements) ORDER BY started_at;

-- 原 run 不變：執行前後應完全相同
SELECT * FROM data_plane.ingestion_runs WHERE run_id IN (
 '9903ec60-76d5-464c-a939-b1ea1b45dd3b','a6a6ee0e-7a60-42d8-abe3-b4311658496d',
 '4d1e4c36-fa3d-47fa-806c-c932117e5a8b','80c261e1-7dc6-49e8-b42d-6314527d5c56',
 'd665b471-3585-43d1-bf11-b40ffe5d6292') ORDER BY run_id;

-- 既有訂單時間不變：先另存快照，之後以 transaction_id 比對，差異應為 0
SELECT transaction_id, observation_time, ingested_at FROM core.transactions ORDER BY 1;

-- 稽核紀錄
SELECT run_id, completion_run_id, run_status, reason, evidence_ref, approved_by, approved_at,
       recorded_by, recorded_at, revoked_at FROM model_ready.order_run_settlement_approvals;

-- 全部完成後
SELECT min(partition_date), max(partition_date), count(*) FROM model_ready.geographic_order_utc_days;
SELECT count(*) FILTER (WHERE is_training_eligible), count(*) FROM model_ready.forecast_training_view;
```

全部完成時預期：未結清 0 筆，`geographic_order_utc_days` 為 2026-03-10 至 2026-12-22、共 288 天（由本機重播清單得到）。
**合格筆數無法預先保證**：label 成熟時間會變成重讀日期，需重跑六模型盤點才知道。

## 7. 回復

- 撤回單筆結清：`python -m product_ops.data_platform.backfill --revoke-settlement <run_id> --settlement-reason '<理由>' --settlement-recorded-by '<操作人>'`。紀錄保留，該 run 立即回到未結清。
- 撤回規則：從前一版 commit 重新安裝 view。核准表會留下但沒有人讀取，不必刪除。
- 重讀產生的 run 是正常成功紀錄，不需也不應刪除。

## 8. 風險與未完成

- **dev 未寫入、未讀回。** 5 筆 run 的內容是否能重現，只有在 dev 執行時才知道；本機測試用合成內容證明判定邏輯。
- 每日餵送修正的 PR 尚未開立（見第 5 節 A）。該分支已在本機驗證，60 天匯出正常；細節在 `daily-feed-pr-body.md`。
- `d665b471` 的 145 筆尚未還原。
- 2026-12-20 的 diagnose 在查 view 約 20 分鐘後被取消。本機 372 筆 run 時結清 view 約 3.6 秒，修改前同資料約 3.4 秒；dev 規模下的 Forecast view 時間未量測。
- 不使用 PR #1847。

## 9. 測試對照

| 要求 | 測試（`tests/integration/test_order_run_settlement.py`） |
|---|---|
| 修正前為 0、結清後恢復；相同內容重讀不改時間；可撤回 | `test_stranded_runs_block_forecast_until_each_is_reread_and_approved` |
| 內容不符維持未結清 | `test_a_run_whose_content_is_not_reproduced_stays_unsettled` |
| 執行中、有隔離、視窗不足、重讀不完整 | `test_running_quarantined_or_uncovered_runs_stay_unsettled` |
| 核准後 run 或證明改變即失效 | `test_a_settlement_ends_when_the_run_or_its_proof_changes` |
| 未核准、自我核准、參數不全 | `test_settlement_options_are_checked_before_any_read` |
| dev 清單 312/223 與本計畫可全部結清 | `test_the_dev_reread_plan_settles_every_recorded_dev_run` |
| SiteScore／HeatZone 沿用同一判定 | `test_model_ready_geo_views.py` 的 modern bounded 測試第 8 項 |
