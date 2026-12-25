# 訂單還原與重讀工具：本機驗證

> 資料標示：**SIMULATED**。
> 結果：工具測試 **78 項通過、0 失敗、0 略過**；結清回歸 **10 項通過、0 失敗、0 略過**。這只證明工具在本機的行為。工具**未合併、未執行**；dev 未連線、未寫入，也**尚未修復**。

本次由 `DEV-FIX-35F18D56DDCF5DD4` 產出，接回 `ODP-PRODUCTION-MODEL-REGISTRY-001`。內容取代同目錄 [README.md](README.md) 中的審查 head 與開 PR 指令，以及先前關於步驟 53、22、24、54 與多筆中斷無法復原的說明。`0b5efea821` 以前的結果見本檔的 git 歷史。

## 1. 測試對象

| 項目 | 值 |
|---|---|
| 工具提交 | `a3a30d601335d9b1b9820e7f217e4304cd52c16e` |
| 分支 | `fix/seed-dev-orders-reread-same-window-recovery-261225`，由 `0b5efea821` 接續；已用一般 `git push` 推送，2026-12-25T14:26:11Z 讀回的遠端 SHA 相同 |
| PR | base 為 `seed-dev-data-backfill`，**尚未開立**，由 Ops 另行開立 |
| 疊加的 `dev` 程式 | `1ac2940012129b63860e75887887815a1c7e539d`（含 #2109），目錄與 workflow 的疊加步驟相同 |

開工時核對（2026-12-25）：`DEV-FIX-12E2AFB1B00D44E3` 已結案；遠端 `fix/seed-dev-orders-reread-long-window-recovery-261224` 仍為 `0b5efea821495d768531fd99d7827ddb1274bb2a`；開啟中的 PR 沒有同一工作的分支。

相對 `0b5efea821` 只改 driver 與測試。`store.py`、結清 view、workflow、計畫與訂單清單都沒有改。

## 2. 結果

主要執行於 2026-12-25T10:57:38Z 至 11:15:57Z；修正前工具的 `test_a_proof_day_killed_twice_is_refused_before_any_write` 於 2026-12-25T12:26:31Z 補跑。Python 3.12。每個案例各用一個獨立的臨時 PostgreSQL（`pgserver`），搭配記憶體版替代 Mongo，以及真正的 backfill CLI、store 與 view。測試分成數個互不重疊的程序同時執行，每個程序的 exit code 與 JUnit 分開保存。

| 執行 | 測試檔 | 收集 | 通過 | 失敗 | 略過 |
|---|---|---:|---:|---:|---:|
| 修正前工具 `0b5efea821`，原有測試 | `test_seed_dev_orders_reread.py` | 33 | 33 | 0 | 0 |
| 同上 | `test_order_run_settlement.py` | 10 | 10 | 0 | 0 |
| **修正前工具，新增與改寫的測試** | `test_seed_dev_orders_reread.py` | 48 | 6 | **42** | 0 |
| **修正後工具 `a3a30d6013`** | `test_seed_dev_orders_reread.py` | 78 | 78 | 0 | 0 |
| 同上 | `test_order_run_settlement.py` | 10 | 10 | 0 | 0 |

- 修正前工具在新增與改寫的測試中，通過的 6 項都是步驟 33 的復原，表示那部分行為沒有改變。其餘失敗有一部分是先停在 `RECOVER_RUN_ID` 的輸入檢查，因為舊工具一次只收一筆；結清結果見下方「修正前輸出」。
- 離線檢查 `OPERATION=offline` 通過：58 個步驟、145 筆訂單。兩份清單的雜湊未變：`reread-plan.json` 為 `d189ed9c…2001`，`d665-orders-missing-from-source.json` 為 `c4f37e88…565f`。
- 原有 33 項都保留並實跑。其中 3 項因為操作介面改變而改寫，沒有刪除案例：

  | 測試 | 改了什麼 |
  |---|---|
  | `test_a_recovery_that_pauses_halfway_continues_with_the_same_recover_run_id`（原名結尾為 `without_recover_run_id`） | 原本在兩段之間讓出後，不帶 `recover_run_id` 就能續跑。現在第二段會再列一次中斷的重讀，所以必須再次填入；沒填時確認在寫入前拒絕並印出內容 |
  | `test_every_reviewed_step_plans_a_recovery_the_cli_accepts_or_refuses` | 切斷兩次時改為填入兩筆。原本只檢查視窗範圍，現在逐步檢查確切視窗，並加上 `RECONCILIATION_FAILED` |
  | `test_a_proof_day_killed_twice_is_refused_before_any_write` | 多檢查一種輸入：兩筆同列也拒絕 |

  共用的輔助函式 `_follow_the_hints` 改為照填工具印出的整串內容，原本只取第一個 id。

### 修正前輸出

由一次性檢查取得，沒有加入工具測試：用 `0b5efea821` 的工具，每次都照它自己印出的 `RECOVER_RUN_ID` 操作，直到失敗或完成。視窗次日訂單都先載入。

| 案例 | 中斷的重讀 | 最後一次結果 | 未結清 |
|---|---|---|---:|
| 步驟 53 同形 | `RUNNING` | `SETTLEMENT_REFUSED`（`reproduces 7 of the 6 records`） | 1 |
| 步驟 53 同形 | `FAILED` | `SETTLEMENT_REFUSED`（`reproduces 7 of the 6 records`） | 1 |
| 步驟 53 同形 | `RECONCILIATION_FAILED` | `SETTLEMENT_REFUSED`（`reproduces 8 of the 7 records`） | 2 |
| 步驟 22 同形 | `RECONCILIATION_FAILED` | `SETTLEMENT_REFUSED`（`reproduces 8 of the 7 records`） | 2 |
| 步驟 24 同形 | `RECONCILIATION_FAILED` | `SETTLEMENT_REFUSED`（`reproduces 8 of the 7 records`） | 2 |
| 步驟 54 同形 | `RECONCILIATION_FAILED` | 結清 | 0 |
| 一般重讀步驟 | `RECONCILIATION_FAILED` → `RUNNING` | `SETTLEMENT_REFUSED`（`reproduces 6 of the 5 records`） | 1 |
| 一般重讀步驟 | `RUNNING` → `RECONCILIATION_FAILED` | `SETTLEMENT_REFUSED`（`reproduces 7 of the 6 records`） | 1 |
| 一般重讀步驟 | `RECONCILIATION_FAILED` → `FAILED` | `SETTLEMENT_REFUSED`（`reproduces 6 of the 5 records`） | 2 |
| 一般重讀步驟 | `FAILED` → `RECONCILIATION_FAILED` | `SETTLEMENT_REFUSED`（`reproduces 7 of the 6 records`） | 1 |
| 一般重讀步驟 | `RECONCILIATION_FAILED` → `RECONCILIATION_FAILED` | `SETTLEMENT_REFUSED`（`reproduces 6 of the 5 records`） | 2 |

代表性的原始輸出（步驟 53 同形，中斷狀態 `RUNNING`；每行是一次重讀的視窗、狀態與錯誤）：

```text
2026-01-06__2026-01-13 SUCCEEDED
2026-01-06__2026-01-13 SETTLEMENT_REFUSED The reread reproduces 7 of the 6 records run 3ea1d98c-7273-40b7-902e-eff8a0dbbe0a read, not its recorded source checksum
```

**與工作卡不符的反例**：步驟 54 同形的 `RECONCILIATION_FAILED` 在修正前就能復原。它的原 run 沒有記錄視窗，標籤迄日又比步驟視窗早一天，所以不會擋住原視窗，舊工具本來就用原視窗結清中斷的重讀。先前手冊與工具提交訊息把步驟 54 列為無法復原，並不正確；真正受影響的是步驟 53、22、24 與多筆中斷。步驟 54 在修正後同樣能復原。

### 重跑方式

在 repo 內執行；不需要 Docker 或任何連線設定。

```bash
git fetch origin dev fix/seed-dev-orders-reread-same-window-recovery-261225
git worktree add --detach /tmp/reread-check a3a30d601335d9b1b9820e7f217e4304cd52c16e && cd /tmp/reread-check
git checkout 1ac2940012129b63860e75887887815a1c7e539d -- apps modules shared packages pipelines services models product_ops solver \
  infra/vendor pyproject.toml uv.lock tests/conftest.py tests/integration/test_order_run_settlement.py \
  docs/evidence/runtime/ODP-DEV-ORDER-RUN-SETTLEMENT-261223
UV_PYTHON=3.12 uv sync --frozen
env -u INTAKE_TEST_DATABASE_URL .venv/bin/python -m pytest -rs \
  tests/integration/test_seed_dev_orders_reread.py tests/integration/test_order_run_settlement.py
OPERATION=offline python3 .github/scripts/seed_dev_orders_reread_driver.py
# 修正前對照
git checkout 0b5efea821495d768531fd99d7827ddb1274bb2a -- .github/scripts/seed_dev_orders_reread_driver.py
env -u INTAKE_TEST_DATABASE_URL .venv/bin/python -m pytest -rs tests/integration/test_seed_dev_orders_reread.py \
  -k "cut_off_approved_step or cut_off_several_times or cut_off_in_any_state or failed_reconciliation_is_only or every_reviewed or pauses_halfway or killed_twice_is_refused"
```

## 3. 中斷後的復原

所有案例的視窗次日訂單都先載入，與 dev 相同；每次中斷的重讀都已寫入至少一筆新訂單。復原一律照工具印出的內容操作。

| 要求 | 測試 |
|---|---|
| 步驟 22、24、53、54 同形，各以 `RUNNING`、`FAILED`、`RECONCILIATION_FAILED` 中斷；復原後未結清 0 筆，原 run、中斷的 run 與既有訂單時間不變 | `test_a_cut_off_approved_step_is_recovered`（12 項） |
| 兩筆以上中斷，含不同先後順序；一般重讀步驟與核准結清步驟 | `test_a_step_cut_off_several_times_is_recovered`（14 項） |
| 復原的任一段又以三種狀態中斷；一般重讀步驟、核准結清步驟與步驟 33 | `test_a_recovery_cut_off_in_any_state_can_be_recovered`（18 項） |
| 漏列、多列、重複、缺任一核准欄位：寫入前拒絕，沒有新 run 也沒有新核准 | 以上三組每項都檢查 |
| 兩段之間讓出後續跑 | `test_a_recovery_that_pauses_halfway_continues_with_the_same_recover_run_id`、`test_a_whole_month_recovery_yields_between_its_rereads_and_continues` |
| 步驟 33 的既有行為不變 | `test_a_cut_off_whole_month_step_is_recovered`（3 項）等原有測試，未修改 |
| 步驟 58 同一天切斷兩次仍在寫入前拒絕，與中斷狀態無關 | `test_a_proof_day_killed_twice_is_refused_before_any_write`、`test_a_proof_day_that_failed_reconciliation_is_only_recoverable_once` |
| 正式計畫 58 步逐步檢查復原視窗符合 CLI 上限 | `test_every_reviewed_step_plans_a_recovery_the_cli_accepts_or_refuses` |

各種組合實際做的重讀（其餘規則見操作手冊第 5 節停止方法第 4 點）：

| 中斷的重讀 | 核准結清步驟 | 一般重讀步驟 |
|---|---|---|
| 只有一筆 `RUNNING` 或 `FAILED` | 加長視窗，再原視窗 | 原視窗（與修正前相同） |
| 兩筆以上，都是 `RUNNING` 或 `FAILED` | 加長視窗，再原視窗 | 加長視窗 |
| 只有 `RECONCILIATION_FAILED` | 原視窗 | 原視窗 |
| 兩類都有 | 加長視窗，再原視窗 | 加長視窗，再原視窗 |

另外用一次性檢查（未提交）跑了 22 組隨機順序：先切斷 1 至 3 次，復原途中再隨機切斷最多 3 次，涵蓋步驟 22、24、53、54 同形與一般重讀步驟。照工具提示操作後，未結清全部為 0，途中沒有出現 `SETTLEMENT_REFUSED`。

**與工作卡字面不同的一點**：工作卡寫 `RUNNING` 或 `FAILED` 先用加長視窗，再回原視窗。一般重讀步驟沒有需要核准的原 run，只有這兩種狀態時一段就能全部結清，所以不多做第二段；實測未結清為 0 筆。

## 4. 其他功能的測試

| 要求 | 測試 |
|---|---|
| 補回：正常、重複執行、名單或雜湊不符即整批不寫 | `test_restore_inserts_exactly_the_deleted_orders_once`、`test_restore_writes_nothing_when_any_precondition_differs` |
| 重讀：依序、續跑、略過已完成、台北營業日 | `test_plan_runs_in_order_resumes_and_skips_completed_steps` |
| 中途失敗或取消即停止，可續跑，不洩漏密鑰 | `test_a_failed_step_stops_the_plan_and_can_be_resumed`（2 項） |
| 缺任一核准資訊，在連線前拒絕 | `test_writes_are_refused_before_any_access_without_explicit_approval`（3 項） |
| `dev` 程式不支援重複 `--settle-run` 或 32 天視窗，連線前失敗並說明原因 | `test_dev_code_that_cannot_recover_a_whole_month_is_refused_before_any_access` |
| 寫入前後核對有差異就失敗；只接受本次列出的 run 的核准 | `test_any_section_6_difference_fails_the_step`、`test_section_6_accepts_only_the_approvals_of_this_reread` |
| 不與其他載入同時執行；停止標籤、時間上限、讓出每日餵送 | `test_gate_refuses_while_any_other_order_job_is_active`、`test_other_jobs_the_stop_tag_and_the_time_budget_hold_steps_back` |
| 合併只觸發離線檢查 | `test_merging_registers_the_workflow_without_reaching_dev` |

「其他載入」與「停止標籤」使用模擬的 GitHub API 回應。

## 5. 已知限制與無法在本機驗證的部分

- **仍無法復原**：步驟 58 同一個營業日被切斷兩次，工具在寫入前拒絕。
- **仍無法復原**：中斷後來源訂單被刪除或改寫，或該 run 有被隔離的紀錄，內容因此無法重現。結清規則會拒絕，這項核對沒有放寬。
- 步驟 22 的兩段復原合計超過單次觸發的 270 分鐘上限，預期會在兩段之間停一次，再用同一個 `recover_run_id` 續跑。這是依預估筆數推算，未量測。
- **GitHub 行為**：新 workflow 的登記與手動觸發、concurrency 排隊與讓出、取消訊號能否送達工具、job 時限。
- **真正的 Mongo**：本次用記憶體替代品。Atlas 帳號是否允許 transaction 也未知。
- **連線**：Cloud SQL Proxy 與 GCP 憑證能否維持整個 job。
- **dev 的實際內容與負載**：145 筆缺少名單、4,190 筆 lineage、5 筆待核准 run 能否重現、結清 view 是否已安裝。

## 6. 開立工具 PR 與接回原卡

工具 PR 由 Ops 另行開立，不是本卡的結案條件：

```bash
sed '1,/^---$/d' docs/evidence/runtime/ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224/pr-description.md | gh pr create --repo alfloop-dev/odayplus --draft \
  --base seed-dev-data-backfill --head fix/seed-dev-orders-reread-same-window-recovery-261225 \
  --title "DEV-FIX-35F18D56DDCF5DD4: restore and reread tooling for dev orders runs" --body-file -
```

在 `ODP-PRODUCTION-MODEL-REGISTRY-001` 記錄：工具 SHA、文件 PR 與合併 SHA，以及第 5 節仍無法復原的情況。補回 145 筆訂單、安裝 view、結清、57 步重讀與每日證明，仍須蔡尚志或 Ops 核准後執行。

## 7. 完整本機輸出

`seed-dev-data-backfill` 的 PR 不會執行 CI，所以逐項列出。以下取自各次 pytest 的 JUnit。

<details><summary>修正後 <code>a3a30d6013</code>：88 項</summary>

```text
PASSED test_seed_dev_orders_reread.py::test_a_cancelled_reread_that_projected_new_orders_needs_recovery
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[22-FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[22-RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[22-RUNNING]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[24-FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[24-RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[24-RUNNING]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[53-FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[53-RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[53-RUNNING]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[54-FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[54-RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[54-RUNNING]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_whole_month_step_is_recovered[FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_whole_month_step_is_recovered[RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_whole_month_step_is_recovered[RUNNING]
PASSED test_seed_dev_orders_reread.py::test_a_failed_step_stops_the_plan_and_can_be_resumed[cancelled]
PASSED test_seed_dev_orders_reread.py::test_a_failed_step_stops_the_plan_and_can_be_resumed[error]
PASSED test_seed_dev_orders_reread.py::test_a_killed_reread_needs_an_approved_recovery[approved]
PASSED test_seed_dev_orders_reread.py::test_a_killed_reread_needs_an_approved_recovery[plain]
PASSED test_seed_dev_orders_reread.py::test_a_plain_step_killed_twice_can_be_recovered
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_killed_twice_is_refused_before_any_write
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_that_failed_reconciliation_is_only_recoverable_once
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[approved-FAILED-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[approved-FAILED-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[approved-RECONCILIATION_FAILED-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[approved-RECONCILIATION_FAILED-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[approved-RUNNING-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[approved-RUNNING-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[month-FAILED-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[month-FAILED-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[month-RECONCILIATION_FAILED-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[month-RECONCILIATION_FAILED-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[month-RUNNING-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[month-RUNNING-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[plain-FAILED-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[plain-FAILED-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[plain-RECONCILIATION_FAILED-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[plain-RECONCILIATION_FAILED-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[plain-RUNNING-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[plain-RUNNING-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_that_is_killed_itself_can_be_recovered[cut-off-run]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_that_is_killed_itself_can_be_recovered[own-run]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_that_pauses_halfway_continues_with_the_same_recover_run_id
PASSED test_seed_dev_orders_reread.py::test_a_rejected_backfill_call_still_reports_section_6
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[FAILED+RECONCILIATION_FAILED-approved]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[FAILED+RECONCILIATION_FAILED-plain]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[FAILED+RUNNING-approved]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[FAILED+RUNNING-plain]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+FAILED-approved]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+FAILED-plain]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+RECONCILIATION_FAILED-approved]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+RECONCILIATION_FAILED-plain]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+RUNNING+RECONCILIATION_FAILED-approved]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+RUNNING+RECONCILIATION_FAILED-plain]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+RUNNING-approved]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+RUNNING-plain]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RUNNING+RECONCILIATION_FAILED-approved]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RUNNING+RECONCILIATION_FAILED-plain]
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
```

</details>

<details><summary>修正前 <code>0b5efea821</code>，新增與改寫的測試：48 項</summary>

```text
FAILED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[22-FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[22-RECONCILIATION_FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[22-RUNNING]
FAILED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[24-FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[24-RECONCILIATION_FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[24-RUNNING]
FAILED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[53-FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[53-RECONCILIATION_FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[53-RUNNING]
FAILED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[54-FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[54-RECONCILIATION_FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[54-RUNNING]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_killed_twice_is_refused_before_any_write
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_that_failed_reconciliation_is_only_recoverable_once
FAILED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[approved-FAILED-longer-window]
FAILED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[approved-FAILED-own-window]
FAILED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[approved-RECONCILIATION_FAILED-longer-window]
FAILED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[approved-RECONCILIATION_FAILED-own-window]
FAILED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[approved-RUNNING-longer-window]
FAILED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[approved-RUNNING-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[month-FAILED-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[month-FAILED-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[month-RECONCILIATION_FAILED-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[month-RECONCILIATION_FAILED-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[month-RUNNING-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[month-RUNNING-own-window]
FAILED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[plain-FAILED-longer-window]
FAILED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[plain-FAILED-own-window]
FAILED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[plain-RECONCILIATION_FAILED-longer-window]
FAILED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[plain-RECONCILIATION_FAILED-own-window]
FAILED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[plain-RUNNING-longer-window]
FAILED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[plain-RUNNING-own-window]
FAILED test_seed_dev_orders_reread.py::test_a_recovery_that_pauses_halfway_continues_with_the_same_recover_run_id
FAILED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[FAILED+RECONCILIATION_FAILED-approved]
FAILED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[FAILED+RECONCILIATION_FAILED-plain]
FAILED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[FAILED+RUNNING-approved]
FAILED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[FAILED+RUNNING-plain]
FAILED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+FAILED-approved]
FAILED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+FAILED-plain]
FAILED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+RECONCILIATION_FAILED-approved]
FAILED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+RECONCILIATION_FAILED-plain]
FAILED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+RUNNING+RECONCILIATION_FAILED-approved]
FAILED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+RUNNING+RECONCILIATION_FAILED-plain]
FAILED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+RUNNING-approved]
FAILED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+RUNNING-plain]
FAILED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RUNNING+RECONCILIATION_FAILED-approved]
FAILED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RUNNING+RECONCILIATION_FAILED-plain]
FAILED test_seed_dev_orders_reread.py::test_every_reviewed_step_plans_a_recovery_the_cli_accepts_or_refuses
```

</details>

<details><summary>修正前 <code>0b5efea821</code>，原有測試：43 項</summary>

```text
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
```

</details>
