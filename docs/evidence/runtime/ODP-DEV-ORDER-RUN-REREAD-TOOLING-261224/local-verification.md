# 訂單還原與重讀工具：本機驗證

> 資料標示：**SIMULATED**。
> 結果：工具測試 **33 項通過、0 失敗、0 略過**；結清回歸 **10 項通過、0 失敗、0 略過**。這只證明工具在本機的行為。工具**未合併、未執行**；dev 未連線、未寫入，也**尚未修復**。

本次由 `DEV-FIX-12E2AFB1B00D44E3` 產出，接回 `ODP-PRODUCTION-MODEL-REGISTRY-001`。內容取代同目錄 [README.md](README.md) 中的審查 head、開 PR 指令（那裡用的是舊分支），以及步驟 33 無法復原的說明；`68185e6655` 與 `4ec4ee360f` 的舊結果見該檔與 git 歷史。

## 1. 測試對象

| 項目 | 值 |
|---|---|
| 工具提交 | `0b5efea821495d768531fd99d7827ddb1274bb2a` |
| 分支 | `fix/seed-dev-orders-reread-long-window-recovery-261224`，由 `4ec4ee360f` 接續；已推送，2026-12-24T21:49:15Z 讀回的遠端 SHA 相同，沒有啟動任何 Actions |
| PR | base 為 `seed-dev-data-backfill`，**尚未開立**，待 Supervisor 開立 |
| 疊加的 `dev` 程式 | `1ac2940012129b63860e75887887815a1c7e539d`（含 #2109），目錄與 workflow 的疊加步驟相同 |

開工時核對：

- #2070 已於 2026-12-24T19:28:32Z 併入 `dev`（`53e530a4b8`），其中不含工具程式。
- 工具只在 `fix/seed-dev-orders-reread-tooling-261224`（`4ec4ee360f`），**未併入** `seed-dev-data-backfill`（`e1870e563a`）。先前審過的 `68185e6655` 是它的上一個提交。
- 沒有其他開啟中的 PR 修改這些檔案。

相對 `4ec4ee360f` 只改 driver 與測試。workflow、計畫、訂單清單、backfill、`synthetic_source.py` 及其他 seed-dev workflow 與 driver 都沒有改。

## 2. 結果

2026-12-24T21:49:10Z 至 2026-12-24T21:53:18Z 執行，Python 3.12。每個案例各用一個獨立的臨時 PostgreSQL（`pgserver`），搭配記憶體版替代 Mongo，以及真正的 backfill CLI、store 與 view。

| 執行 | 測試檔 | 收集 | 通過 | 失敗 | 略過 |
|---|---|---:|---:|---:|---:|
| 修正前工具 `4ec4ee360f`，原有測試 | `test_seed_dev_orders_reread.py` | 25 | 25 | 0 | 0 |
| 同上 | `test_order_run_settlement.py` | 10 | 10 | 0 | 0 |
| **修正前工具，步驟 33 的新測試** | `test_seed_dev_orders_reread.py`（選 10 項） | 10 | 1 | **9** | 0 |
| **修正後工具 `0b5efea821`** | `test_seed_dev_orders_reread.py` | 33 | 33 | 0 | 0 |
| 同上 | `test_order_run_settlement.py` | 10 | 10 | 0 | 0 |

- 修正前的拒絕訊息：`a reread was cut off and RECOVER_RUN_ID cannot recover it. Settling run … now takes a 32-day window and this step allows 31.`
- 修正前唯一通過的一項，是「失敗且沒有寫入訂單時直接重跑」，本來就能用。
- 9 項失敗中，正式計畫逐步檢查那一項是因為舊版沒有它呼叫的屬性；其餘 8 項是行為不符。
- `68185e6655` 時的 17 項目標測試全部保留並實跑。之後新增的 `test_a_killed_31_day_settlement_is_refused_before_any_write` 驗證的是被取代的「拒絕」行為，已由新測試取代。
- 離線檢查 `OPERATION=offline` 通過：58 個步驟、145 筆訂單。兩份清單的雜湊未變：`reread-plan.json` 為 `d189ed9c…2001`，`d665-orders-missing-from-source.json` 為 `c4f37e88…565f`。

重跑方式（在 repo 內執行；不需要 Docker 或任何連線設定）。要重現修正前結果，把 driver 換成 `4ec4ee360f` 的版本再跑：

```bash
git fetch origin dev fix/seed-dev-orders-reread-long-window-recovery-261224
git worktree add --detach /tmp/reread-check 0b5efea821495d768531fd99d7827ddb1274bb2a && cd /tmp/reread-check
git checkout 1ac2940012129b63860e75887887815a1c7e539d -- apps modules shared packages pipelines services models product_ops solver \
  infra/vendor pyproject.toml uv.lock tests/conftest.py tests/integration/test_order_run_settlement.py \
  docs/evidence/runtime/ODP-DEV-ORDER-RUN-SETTLEMENT-261223
UV_PYTHON=3.12 uv sync --frozen
env -u INTAKE_TEST_DATABASE_URL .venv/bin/python -m pytest -rs \
  tests/integration/test_seed_dev_orders_reread.py tests/integration/test_order_run_settlement.py
OPERATION=offline python3 .github/scripts/seed_dev_orders_reread_driver.py
# 修正前對照
git checkout 4ec4ee360f6b8495b7b0895d02a28da5ff1b4ec7 -- .github/scripts/seed_dev_orders_reread_driver.py
env -u INTAKE_TEST_DATABASE_URL .venv/bin/python -m pytest -rs tests/integration/test_seed_dev_orders_reread.py \
  -k "whole_month or dev_code or section_6_accepts or every_reviewed"
```

## 3. 步驟 33 的復原

測試資料與步驟 33 同形：31 天視窗、原 run 為 `RECONCILIATION_FAILED`、次日訂單先前已載入，中斷的重讀已寫入一筆新訂單。

| 要求 | 測試 |
|---|---|
| `RUNNING`、`FAILED`、`RECONCILIATION_FAILED` 三種中斷狀態，復原後未結清 0 筆；原 run、中斷的 run 與既有訂單時間不變 | `test_a_cut_off_whole_month_step_is_recovered`（3 項） |
| 只列原 run、未滿 24 小時的 `RUNNING`、缺任一核准欄位、33 天視窗都被拒絕，沒有新 run 也沒有新核准 | 同上；33 天另見 `test_every_reviewed_step_plans_a_recovery_the_cli_accepts_or_refuses` |
| 兩段之間因停止標籤、每日餵送或時間上限而停；續跑只做第二段 | `test_a_whole_month_recovery_yields_between_its_rereads_and_continues` |
| 復原的任一段本身又被切斷 | `test_a_whole_month_recovery_killed_itself_can_be_recovered`（2 項） |
| `dev` 程式不支援重複 `--settle-run` 或 32 天視窗，連線前失敗並說明原因 | `test_dev_code_that_cannot_recover_a_whole_month_is_refused_before_any_access` |
| 第 6 節核對只接受本次列出的 run 的核准，多一筆或少一筆都失敗 | `test_section_6_accepts_only_the_approvals_of_this_reread` |

**與工作卡字面不同的一點**：中斷狀態為 `RECONCILIATION_FAILED` 時，工具略過 32 天那一段，只做 31 天視窗。這種 run 必須重現自己記錄的 checksum，而 06-01 的訂單在步驟 32 已載入，32 天視窗會多算它們。實測結果如下，其他兩種狀態仍依序做兩段：

| 次日訂單先前是否已載入 | 32 天視窗 | 31 天視窗同列兩筆 |
|---|---|---|
| 否 | 結清 | 結清 |
| 是（dev 的情況） | 拒絕：`reproduces 33 of the 32 records` | 結清，未結清 0 筆 |

## 4. 其他功能的測試

| 要求 | 測試 |
|---|---|
| 補回：正常、重複執行、名單或雜湊不符即整批不寫 | `test_restore_inserts_exactly_the_deleted_orders_once`、`test_restore_writes_nothing_when_any_precondition_differs` |
| 重讀：依序、續跑、略過已完成、台北營業日 | `test_plan_runs_in_order_resumes_and_skips_completed_steps` |
| 中途失敗或取消即停止，可續跑，不洩漏密鑰 | `test_a_failed_step_stops_the_plan_and_can_be_resumed`（2 項） |
| 其他步驟的單筆復原 | `test_a_killed_reread_needs_an_approved_recovery`（2 項）、`test_a_recovery_that_is_killed_itself_can_be_recovered`（2 項）等 |
| 缺任一核准資訊，在連線前拒絕 | `test_writes_are_refused_before_any_access_without_explicit_approval`（3 項） |
| 寫入前後核對有差異就失敗 | `test_any_section_6_difference_fails_the_step` |
| 不與其他載入同時執行；停止標籤、時間上限、讓出每日餵送 | `test_gate_refuses_while_any_other_order_job_is_active`、`test_other_jobs_the_stop_tag_and_the_time_budget_hold_steps_back` |
| 合併只觸發離線檢查 | `test_merging_registers_the_workflow_without_reaching_dev` |

「其他載入」與「停止標籤」使用模擬的 GitHub API 回應。

## 5. 已知限制與無法在本機驗證的部分

- **步驟 53 被切斷後可能無法復原（既有問題，本次未改）。** 它的原 run 也是 `RECONCILIATION_FAILED`，工具沿用的 10 天視窗會多出 10-23 的訂單。用相同形狀的模擬資料重現，結果為 `SETTLEMENT_REFUSED`（`reproduces 10 of the 9 records`），原 run 維持未結清。本卡要求其他步驟的行為不變，因此只記錄；需另行決定是否讓它也改用原視窗同列兩筆。
- **步驟 22、24、54 的重讀以 `RECONCILIATION_FAILED` 中斷時無法復原（既有限制，本次未改）。** 工具改用多 1 天的視窗，而那天的訂單先前已載入，內容不符。由 Claude2 審查時發現。
- **一般重讀步驟有兩筆以上中斷，且其中有 `RECONCILIATION_FAILED` 時，那一筆無法復原（既有限制，本次未改）。** 原因相同。
- 步驟 58 同一個營業日被切斷兩次，仍無法復原。

  上述第二、三項以工具 `0b5efea821` 加 `dev` `1ac2940012`，在隔離 PostgreSQL 用模擬資料實測（2026-12-24）。資料為 4 天視窗，次日訂單先前已載入，每次都照工具提示操作。這是一次性檢查，程式沒有加入工具測試：

  | 步驟類型 | 中斷的重讀 | 結果 |
  |---|---|---|
  | 核准結清 | `FAILED` 或 `RUNNING` | 結清，原 run 也結清 |
  | 核准結清 | `RECONCILIATION_FAILED` | 連續 3 次都 `SETTLEMENT_REFUSED`（`reproduces 6 of the 5 records`），每次多一筆 run；原 run 與中斷的 run 都未結清 |
  | 核准結清 | `RECONCILIATION_FAILED` 加 `RUNNING` | `RUNNING` 結清；另一筆被拒絕，原 run 未結清 |
  | 一般重讀 | 只有一筆 `RECONCILIATION_FAILED` | 結清 |
  | 一般重讀 | `FAILED` 加 `RUNNING` | 兩筆都結清 |
  | 一般重讀 | `RECONCILIATION_FAILED` 加 `RUNNING`（兩種先後順序） | `RUNNING` 結清；另一筆被拒絕 |
  | 一般重讀 | 兩筆 `RECONCILIATION_FAILED` | 兩筆都未結清 |
  | 每日證明 | 只有一筆 `RECONCILIATION_FAILED` | 結清 |

- **GitHub 行為**：新 workflow 的登記與手動觸發、concurrency 排隊與讓出、取消訊號能否送達工具、job 時限。
- **真正的 Mongo**：本次用記憶體替代品。Atlas 帳號是否允許 transaction 也未知。
- **連線**：Cloud SQL Proxy 與 GCP 憑證能否維持整個 job。
- **dev 的實際內容與負載**：145 筆缺少名單、4,190 筆 lineage、5 筆待核准 run 能否重現、結清 view 是否已安裝。

## 6. 開立工具 PR 與接回原卡

工具分支含前一張卡的提交，`task_finalize.sh` 的身分檢查因此拒絕發佈，worker 也不得自行開 PR。請 Supervisor 執行：

```bash
sed '1,/^---$/d' docs/evidence/runtime/ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224/pr-description.md | gh pr create --repo alfloop-dev/odayplus --draft \
  --base seed-dev-data-backfill --head fix/seed-dev-orders-reread-long-window-recovery-261224 \
  --title "DEV-FIX-12E2AFB1B00D44E3: restore and reread tooling for dev orders runs" --body-file -
```

在 `ODP-PRODUCTION-MODEL-REGISTRY-001` 記錄：兩個 PR、核准 head、`dev` 合併 SHA、工具 SHA 及是否已合併。補回 145 筆訂單、安裝 view、結清、57 步重讀與每日證明，仍須蔡尚志或 Ops 核准後執行。

## 7. 完整本機輸出

`seed-dev-data-backfill` 的 PR 不會執行 CI，所以逐項列出。以下取自各次 pytest 的 `-v` 輸出。

<details><summary>修正後 <code>0b5efea821</code>：43 項</summary>

```text
PASSED test_order_run_settlement.py::test_a_32_day_reread_recovers_an_interrupted_whole_month_reread[FAILED]
PASSED test_order_run_settlement.py::test_a_32_day_reread_recovers_an_interrupted_whole_month_reread[RECONCILIATION_FAILED]
PASSED test_order_run_settlement.py::test_a_32_day_reread_recovers_an_interrupted_whole_month_reread[RUNNING]
PASSED test_order_run_settlement.py::test_a_run_whose_content_is_not_reproduced_stays_unsettled
PASSED test_order_run_settlement.py::test_a_settlement_ends_when_the_run_or_its_proof_changes
PASSED test_order_run_settlement.py::test_running_quarantined_or_uncovered_runs_stay_unsettled
PASSED test_order_run_settlement.py::test_runs_listed_together_are_settled_all_or_none
PASSED test_order_run_settlement.py::test_settlement_options_are_checked_before_any_read
PASSED test_order_run_settlement.py::test_stranded_runs_block_forecast_until_each_is_reread_and_approved
PASSED test_order_run_settlement.py::test_the_dev_reread_plan_settles_every_recorded_dev_run
PASSED test_seed_dev_orders_reread.py::test_a_cancelled_reread_that_projected_new_orders_needs_recovery
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_whole_month_step_is_recovered[FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_whole_month_step_is_recovered[RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_whole_month_step_is_recovered[RUNNING]
PASSED test_seed_dev_orders_reread.py::test_a_failed_step_stops_the_plan_and_can_be_resumed[cancelled]
PASSED test_seed_dev_orders_reread.py::test_a_failed_step_stops_the_plan_and_can_be_resumed[error]
PASSED test_seed_dev_orders_reread.py::test_a_killed_reread_needs_an_approved_recovery[approved]
PASSED test_seed_dev_orders_reread.py::test_a_killed_reread_needs_an_approved_recovery[plain]
PASSED test_seed_dev_orders_reread.py::test_a_plain_step_killed_twice_can_be_recovered
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_killed_twice_is_refused_before_any_write
PASSED test_seed_dev_orders_reread.py::test_a_recovery_that_is_killed_itself_can_be_recovered[cut-off-run]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_that_is_killed_itself_can_be_recovered[own-run]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_that_pauses_halfway_continues_without_recover_run_id
PASSED test_seed_dev_orders_reread.py::test_a_rejected_backfill_call_still_reports_section_6
PASSED test_seed_dev_orders_reread.py::test_a_whole_month_recovery_killed_itself_can_be_recovered[longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_whole_month_recovery_killed_itself_can_be_recovered[own-window]
PASSED test_seed_dev_orders_reread.py::test_a_whole_month_recovery_yields_between_its_rereads_and_continues
PASSED test_seed_dev_orders_reread.py::test_a_whole_month_step_that_failed_empty_is_just_run_again
PASSED test_seed_dev_orders_reread.py::test_any_section_6_difference_fails_the_step
PASSED test_seed_dev_orders_reread.py::test_configuration_and_redaction
PASSED test_seed_dev_orders_reread.py::test_dev_code_that_cannot_recover_a_whole_month_is_refused_before_any_access
PASSED test_seed_dev_orders_reread.py::test_every_reviewed_step_plans_a_recovery_the_cli_accepts_or_refuses
PASSED test_seed_dev_orders_reread.py::test_gate_refuses_while_any_other_order_job_is_active
PASSED test_seed_dev_orders_reread.py::test_merging_registers_the_workflow_without_reaching_dev
PASSED test_seed_dev_orders_reread.py::test_other_jobs_the_stop_tag_and_the_time_budget_hold_steps_back
PASSED test_seed_dev_orders_reread.py::test_plan_runs_in_order_resumes_and_skips_completed_steps
PASSED test_seed_dev_orders_reread.py::test_restore_inserts_exactly_the_deleted_orders_once
PASSED test_seed_dev_orders_reread.py::test_restore_writes_nothing_when_any_precondition_differs
PASSED test_seed_dev_orders_reread.py::test_reviewed_plan_uses_taipei_days_and_fits_the_limits
PASSED test_seed_dev_orders_reread.py::test_section_6_accepts_only_the_approvals_of_this_reread
PASSED test_seed_dev_orders_reread.py::test_writes_are_refused_before_any_access_without_explicit_approval[gate]
PASSED test_seed_dev_orders_reread.py::test_writes_are_refused_before_any_access_without_explicit_approval[reread]
PASSED test_seed_dev_orders_reread.py::test_writes_are_refused_before_any_access_without_explicit_approval[restore]
```

</details>

<details><summary>修正前 <code>4ec4ee360f</code>，新測試：10 項</summary>

```text
FAILED test_seed_dev_orders_reread.py::test_a_cut_off_whole_month_step_is_recovered[FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_cut_off_whole_month_step_is_recovered[RECONCILIATION_FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_cut_off_whole_month_step_is_recovered[RUNNING]
FAILED test_seed_dev_orders_reread.py::test_a_whole_month_recovery_killed_itself_can_be_recovered[longer-window]
FAILED test_seed_dev_orders_reread.py::test_a_whole_month_recovery_killed_itself_can_be_recovered[own-window]
FAILED test_seed_dev_orders_reread.py::test_a_whole_month_recovery_yields_between_its_rereads_and_continues
PASSED test_seed_dev_orders_reread.py::test_a_whole_month_step_that_failed_empty_is_just_run_again
FAILED test_seed_dev_orders_reread.py::test_dev_code_that_cannot_recover_a_whole_month_is_refused_before_any_access
FAILED test_seed_dev_orders_reread.py::test_every_reviewed_step_plans_a_recovery_the_cli_accepts_or_refuses
FAILED test_seed_dev_orders_reread.py::test_section_6_accepts_only_the_approvals_of_this_reread
```

</details>

<details><summary>修正前 <code>4ec4ee360f</code>，原有測試：35 項</summary>

```text
PASSED test_order_run_settlement.py::test_a_32_day_reread_recovers_an_interrupted_whole_month_reread[FAILED]
PASSED test_order_run_settlement.py::test_a_32_day_reread_recovers_an_interrupted_whole_month_reread[RECONCILIATION_FAILED]
PASSED test_order_run_settlement.py::test_a_32_day_reread_recovers_an_interrupted_whole_month_reread[RUNNING]
PASSED test_order_run_settlement.py::test_a_run_whose_content_is_not_reproduced_stays_unsettled
PASSED test_order_run_settlement.py::test_a_settlement_ends_when_the_run_or_its_proof_changes
PASSED test_order_run_settlement.py::test_running_quarantined_or_uncovered_runs_stay_unsettled
PASSED test_order_run_settlement.py::test_runs_listed_together_are_settled_all_or_none
PASSED test_order_run_settlement.py::test_settlement_options_are_checked_before_any_read
PASSED test_order_run_settlement.py::test_stranded_runs_block_forecast_until_each_is_reread_and_approved
PASSED test_order_run_settlement.py::test_the_dev_reread_plan_settles_every_recorded_dev_run
PASSED test_seed_dev_orders_reread.py::test_a_cancelled_reread_that_projected_new_orders_needs_recovery
PASSED test_seed_dev_orders_reread.py::test_a_failed_step_stops_the_plan_and_can_be_resumed[cancelled]
PASSED test_seed_dev_orders_reread.py::test_a_failed_step_stops_the_plan_and_can_be_resumed[error]
PASSED test_seed_dev_orders_reread.py::test_a_killed_31_day_settlement_is_refused_before_any_write
PASSED test_seed_dev_orders_reread.py::test_a_killed_reread_needs_an_approved_recovery[approved]
PASSED test_seed_dev_orders_reread.py::test_a_killed_reread_needs_an_approved_recovery[plain]
PASSED test_seed_dev_orders_reread.py::test_a_plain_step_killed_twice_can_be_recovered
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_killed_twice_is_refused_before_any_write
PASSED test_seed_dev_orders_reread.py::test_a_recovery_that_is_killed_itself_can_be_recovered[cut-off-run]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_that_is_killed_itself_can_be_recovered[own-run]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_that_pauses_halfway_continues_without_recover_run_id
PASSED test_seed_dev_orders_reread.py::test_a_rejected_backfill_call_still_reports_section_6
PASSED test_seed_dev_orders_reread.py::test_any_section_6_difference_fails_the_step
PASSED test_seed_dev_orders_reread.py::test_configuration_and_redaction
PASSED test_seed_dev_orders_reread.py::test_every_reviewed_step_plans_a_recovery_the_cli_accepts_or_refuses
PASSED test_seed_dev_orders_reread.py::test_gate_refuses_while_any_other_order_job_is_active
PASSED test_seed_dev_orders_reread.py::test_merging_registers_the_workflow_without_reaching_dev
PASSED test_seed_dev_orders_reread.py::test_other_jobs_the_stop_tag_and_the_time_budget_hold_steps_back
PASSED test_seed_dev_orders_reread.py::test_plan_runs_in_order_resumes_and_skips_completed_steps
PASSED test_seed_dev_orders_reread.py::test_restore_inserts_exactly_the_deleted_orders_once
PASSED test_seed_dev_orders_reread.py::test_restore_writes_nothing_when_any_precondition_differs
PASSED test_seed_dev_orders_reread.py::test_reviewed_plan_uses_taipei_days_and_fits_the_limits
PASSED test_seed_dev_orders_reread.py::test_writes_are_refused_before_any_access_without_explicit_approval[gate]
PASSED test_seed_dev_orders_reread.py::test_writes_are_refused_before_any_access_without_explicit_approval[reread]
PASSED test_seed_dev_orders_reread.py::test_writes_are_refused_before_any_access_without_explicit_approval[restore]
```

</details>
