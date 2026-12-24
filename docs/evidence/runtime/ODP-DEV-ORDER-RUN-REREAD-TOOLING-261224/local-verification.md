# 訂單還原與重讀工具：本機驗證

> 資料標示：**SIMULATED**。
> 結果：目標測試 **17 項通過、0 失敗、0 略過**。這只證明工具在本機的行為；工具**尚未推送**，dev 未連線、未寫入，也**尚未修復**。

原卡：`ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224`。本報告由子卡 `-DEV-2` 產出。

## 1. 測試對象

| 項目 | 值 |
|---|---|
| 工具提交 | `68185e665500f73c285f94aa2be16678f0302359`，本機版本庫可讀 |
| 共同基準（`seed-dev-data-backfill`） | `9a726855a2ba37b002da5624adbdb96c82f169b1` |
| 疊加的 `dev` 程式 | `f3e01ded11dd3e1b417887702b25703c83fa9fb4`，目錄與 workflow 的疊加步驟相同 |
| 工具原工作樹（`…-tooling-261224-seed`） | HEAD 為 `68185e665500f73c285f94aa2be16678f0302359`，乾淨 |
| 原卡 dev 分支工作樹（`…-tooling-261224`） | HEAD 為 `ba941fa7979f0b8299e688b16eaf28be42dba2c2`，乾淨 |

測試在另外建立的分離工作樹執行，兩個原工作樹都沒有更動。

相對共同基準，該提交只新增 3 個檔案：

```text
A  .github/scripts/seed_dev_orders_reread_driver.py
A  .github/workflows/seed-dev-orders-reread.yml
A  tests/integration/test_seed_dev_orders_reread.py
```

沒有修改 `synthetic_source.py`、既有 seed-dev workflow 或其 driver。`seed-dev-data-backfill` 之後多了一筆每日 tick（`e1870e563a`），只改 `.github/seed-dev-daily/tick`；直接比對兩個分支頂端會看到這個檔案，那不是工具的修改。

## 2. 結果

2026-12-24T10:13:50Z 至 10:17:14Z 執行，Python 3.12.14。每個案例各用一個獨立的臨時 PostgreSQL 16.2（`pgserver`），搭配記憶體版替代 Mongo，以及真正的 backfill CLI、store 與 view。

| 測試檔 | 收集 | 通過 | 失敗 | 錯誤 | 略過 |
|---|---:|---:|---:|---:|---:|
| `test_seed_dev_orders_reread.py`（目標測試） | 17 | 17 | 0 | 0 | 0 |
| `test_order_run_settlement.py`（原卡指定的回歸） | 6 | 6 | 0 | 0 | 0 |

23 個案例分成 23 個程序執行，全部 exit 0，並與收集清單核對無遺漏。離線檢查 `OPERATION=offline` 也通過：58 個步驟、145 筆訂單，兩份清單的雜湊相符。

重跑方式（在 repo 內執行；不需要 Docker 或任何連線設定）：

```bash
git worktree add --detach /tmp/reread-check 68185e665500f73c285f94aa2be16678f0302359 && cd /tmp/reread-check
git checkout f3e01ded11dd3e1b417887702b25703c83fa9fb4 -- apps modules shared packages pipelines services models product_ops solver \
  infra/vendor pyproject.toml uv.lock tests/conftest.py tests/integration/test_order_run_settlement.py \
  docs/evidence/runtime/ODP-DEV-ORDER-RUN-SETTLEMENT-261223
UV_PYTHON=3.12 uv sync --frozen
env -u INTAKE_TEST_DATABASE_URL .venv/bin/python -m pytest -rs \
  tests/integration/test_seed_dev_orders_reread.py tests/integration/test_order_run_settlement.py
OPERATION=offline python3 .github/scripts/seed_dev_orders_reread_driver.py
```

## 3. 對照原卡驗收

以下測試都在 `tests/integration/test_seed_dev_orders_reread.py`。

| 要求 | 測試 | 結果 |
|---|---|---|
| 補回：正常 | `test_restore_inserts_exactly_the_deleted_orders_once` | 通過 |
| 補回：重複執行不再寫入 | 同上 | 通過 |
| 補回：名單多一筆或少一筆，整批不寫 | `test_restore_writes_nothing_when_any_precondition_differs` | 通過 |
| 補回：雜湊不符，整批不寫 | 同上 | 通過 |
| 重讀：正常，由舊到新；每日證明用台北營業日 | `test_plan_runs_in_order_resumes_and_skips_completed_steps` | 通過 |
| 重讀：續跑並略過已完成步驟 | 同上 | 通過 |
| 重讀：中途失敗或取消即停止，之後可續跑；輸出不含密鑰 | `test_a_failed_step_stops_the_plan_and_can_be_resumed`（2 項） | 通過 |
| 重讀：被切斷後需核准才能復原 | `test_a_killed_reread_needs_an_approved_recovery`（2 項）、`test_a_cancelled_reread_that_projected_new_orders_needs_recovery` | 通過 |
| 缺任一核准資訊，在連線前拒絕 | `test_writes_are_refused_before_any_access_without_explicit_approval`（3 項） | 通過 |
| 寫入前後核對有差異就失敗 | `test_any_section_6_difference_fails_the_step` | 通過 |
| 不與其他載入同時執行；停止標籤、時間上限、讓出每日餵送 | `test_gate_refuses_while_any_other_order_job_is_active`、`test_other_jobs_the_stop_tag_and_the_time_budget_hold_steps_back` | 通過 |
| 合併不觸發寫入；批次大小與計畫上限 | `test_merging_registers_the_workflow_without_reaching_dev`、`test_reviewed_plan_uses_taipei_days_and_fits_the_limits` | 通過 |
| 連線設定與密鑰遮蔽 | `test_configuration_and_redaction` | 通過 |

「其他載入」與「停止標籤」使用模擬的 GitHub API 回應。

## 4. 無法在本機驗證

- **GitHub 行為**：新 workflow 的登記與手動觸發、concurrency 排隊與讓出、取消訊號能否送達工具、job 時限。
- **真正的 Mongo**：本次用記憶體替代品。Atlas 帳號是否允許 transaction 也未知；不允許時 `restore` 應會失敗。
- **連線**：Cloud SQL Proxy 與 GCP 憑證能否維持整個 job。
- **dev 的實際內容**：145 筆缺少名單、4,190 筆 lineage、5 筆待核准 run 能否重現、結清 view 是否已安裝。
- **dev 資料庫負載**：手冊的評估是推估，沒有實際量測。

原卡先前曾用本機 MongoDB 7.0.26 與真正的 dlt 做過一次演練，本次沒有重做，不列入上述結果。

## 5. 接回原卡

合併後，在原卡記錄本 PR、合併 SHA 與第 2 節結果。原卡仍須完成：

1. 推送工具分支，並讀回遠端 SHA。
2. 對 `68185e665500f73c285f94aa2be16678f0302359` 做正式獨審。
3. 處理 PR #2070。它與本 PR 都修改同一份操作手冊，本 PR 合併後會有衝突，應以本版為準。
