# 步驟 58：同一營業日多次中斷的單日復原

> 資料標示：**SIMULATED**。所有測試資料都是合成資料，不是實際事故。
> 狀態：**只有離線驗證**。新版工具未合併、未在 GitHub 或 dev 執行；本卡沒有連線 dev、沒有寫入，也沒有觸發任何 workflow。
> 實際寫入仍須由蔡尚志或 Ops 另行核准，本文件不構成核准。

接回 `ODP-PRODUCTION-MODEL-REGISTRY-001`，接續已結案的 `DEV-FIX-35F18D56DDCF5DD4`（#2148、#2170）。操作方式見[操作手冊](../ODP-DEV-ORDER-RUN-SETTLEMENT-261223/README.md)第 5 節停止方法第 5、6 點。

## 1. 交付內容

| 項目 | 值 |
|---|---|
| 工具提交 | `116f4115c5b19b30efc781661bea12978dd33703`（第五版；第一版 `7d8177d9ced7131169ce3873398eaa8bdbe9b113`、第二版 `56a871f2133eb7b93b24ec77fe1afab87ba0253c`、第三版 `d2e77272c071e036352828c17267137dad10d82a` 與第四版 `f15ab2b4f200de1f3658e02ea6e7f58119954b5a` 經獨審退回，見第 2 節） |
| 工具分支 | `fix/seed-dev-orders-reread-daily-recovery-261227`；2026-12-27T06:29:28Z 讀回的遠端 SHA 相同 |
| 工具基準 | `seed-dev-data-backfill` 的 `2a4a388bb41fd2c2cdaa8020bb5bb7bcb0addb1b`（#2170 的合併提交）。該分支之後只多了每日餵送的 `0df15c8181`，只改 `.github/seed-dev-daily/tick`，與本次兩檔無關 |
| 工具差異 | 只有 `.github/scripts/seed_dev_orders_reread_driver.py` 與 `tests/integration/test_seed_dev_orders_reread.py` |
| 測試疊加的 `dev` 程式 | `2d6dc66845bc7284ddd4d590bf2fd4bab32a902c`（已併入 PR #2196 與 PR #2199；均未異動 `apps/data_platform/store.py`） |
| 工具 PR | 未開立，由 Ops 依原流程另開；`seed-dev-data-backfill` 的 PR 不會跑 CI |

本文件 PR 只有文件，不含工具程式。兩個分支不互相合併。

## 2. 問題與修正

同一天的重讀被切斷兩次後，舊版要求一個兩天的視窗，而步驟 58 只准讀一天，所以照填 `RECOVER_RUN_ID` 也一律拒絕。

結清規則其實不需要兩天：同一天的一次完整重讀，可以同次結清它列出的全部 run，前提是該視窗所有需要核准的 run 都有列出。因此：

- **`settling_writes`**：步驟 58 對每個需要復原的日子只規劃一次單日重讀，列出那一天所有中斷的 run，包括先前已結清的。步驟 1 至 57 的規則沒有改。
- **判定實際要投影的那一次讀取，並共用單一 canonical transaction**（`judged_read`、`_PendingProjection`、`guarded_apply_batch`）：復原步驟 58 時，backfill CLI 自己的那次讀取會先讀到結尾，在單一 canonical transaction 內以 `store.py` 現有的 `apply_batch` 投影一次。投影前於既有 `_guard_deleted` 取得 Level 1（scope）與 Level 2（canonical target）advisory lock 之後，立即對既有 `core.transactions` 列執行 `SELECT ctid::text, observation_time, ingested_at ... FOR SHARE` 取鎖並記錄前後值；若該 `transaction_id` 尚不存在，則在呼叫 `store._upsert_transaction` 前以與 `origin/dev:apps/data_platform/store.py` 第 1419–1430 行一致的 `INSERT INTO core.transactions (...) VALUES (...) ON CONFLICT (transaction_id) DO NOTHING RETURNING transaction_id` 原子占位（`new_rows` 僅在 `upsert` 成功後記錄，避免被隔離的 savepoint 汙染追蹤集合）。以下任一情況在載入任何 raw 之前就立即回復（rollback）該交易並拒絕：
  - 尚不存在的 `transaction_id` 在 `SELECT ... FOR SHARE` 與占位之間遭遇同鍵併發新增（`RETURNING` 為空），避免 `store.py` 後續 `ON CONFLICT DO UPDATE` 覆蓋另一交易的資料與雙時鐘；
  - 既有訂單的 `(ctid, observation_time, ingested_at)` 有任何變動（涵蓋兩個時鐘前進與同微秒列更新）；
  - 有訂單會被隔離（這樣的重讀無法結清，還會擋住同一天之後的復原）；
  - 有效投影筆數不等於讀取筆數；
  - 筆數超過單批上限。
- 判定通過後，該交易與所有列鎖、advisory lock 及新增鍵的唯一鍵寫鎖保持開啟，橫跨 `raw_loader.load`，直到 pipeline 最後一次呼叫 `guarded_apply_batch` 核對批次信封（`source_snapshot_id`、`content_sha256`、`run_id`）完全相符才提交；若批次不符或 raw load 失敗，整筆待提交交易立即回復。兩個 hook 都限定在擁有交易的原執行緒，以免影響其他併發 canonical writer 走真實 `store.apply_batch` 與鎖定。
- 只用於步驟 58 的復原。每筆訂單只投影一次，因此時間估計回到單次投影計算。

**第一版的缺陷（獨審退回）**：第一版在呼叫 CLI 前另外掃描一次來源，之後 CLI 再讀一次。訂單若在兩次讀取之間改變，比對會通過，pipeline 仍投影新內容並改變訂單時間，最後才拒絕結清。第二版起移除那次額外掃描，兩次讀取之間的空檔不存在了。

**第二版的缺陷（獨審退回）**：第二版只比對來源快照 ID。快照相同時，`store.py` 仍會在三種情況下更新既有訂單與兩個時間：既有投影的欄位不同、權威來源是 `transaction` 或 `trade`、沒有權威紀錄。第二版都會放行；實測中訂單時間改變，**而且核准已經寫入**，之後才由第 6 節差異發現。第三版起改以 store 自己的投影結果為準，不另維護規則。

**第三版的缺陷（獨審退回）**：第三版 `d2e77272c0` 的預演交易必定回復，在 `raw_loader.load` 與 pipeline 正式投影之前就釋放了所有鎖。獨審反例在 `after-the-read` 以獨立交易把既有訂單金額改為 1（時鐘不動、來源 envelope 不變）：第三版仍印出 `JUDGED`，正式投影把金額改回、兩個時鐘都移動，且寫入兩筆核准並結清兩筆原 run，最後才由第 6 節拒絕。第四版改由單一受保護的 canonical transaction 持有鎖橫跨判斷、raw load 與提交，徹底消除該競爭空檔。

**第四版的缺陷（獨審退回）**：第四版 `f15ab2b4f2` 對尚不存在的 `transaction_id` 執行 `SELECT ... FOR SHARE` 時不會取得鎖，也不將該鍵加入 `before_rows`。若獨立 SQL 交易在查無該列之後（或於 `FOR SHARE` 之前未提交並於寫入期間提交）新增相同 UUID，`store.py` 第 1418–1430 行的首次 `INSERT ... DO NOTHING` 會略過，後續第 1504–1545 行的 `ON CONFLICT DO UPDATE` 會覆蓋新列與 `observation_time`、`ingested_at`；由於 `before_rows` 與第 6 節基準都沒有該列，第四版會繼續 raw load 並結清。第五版在 `locking_upsert` 對缺列先以 `INSERT ... ON CONFLICT (transaction_id) DO NOTHING RETURNING transaction_id` 原子占位，競爭時在 raw load 前直接拋出 `Refused` 回復整筆交易並保留對方列與雙時鐘；正常新訂單則持有唯一鍵寫鎖橫跨 raw load 至提交。

拒絕時 CLI 已登記這次 run，因此會多一筆 `FAILED`、沒有載入任何資料的紀錄。它不需要核准，原因排除後，用同一串 `RECOVER_RUN_ID` 重跑就會一併結清。

核准欄位、`RUNNING` 滿 24 小時、`store.py`、結清 view、workflow、計畫與訂單清單都沒有改。

## 3. 結果

執行於 2026-12-27，各程序的收據見第 9 節。Python 3.12；每個案例各用一個獨立的臨時 PostgreSQL 資料庫（`pgserver`）、記憶體版替代 Mongo，以及真正的 backfill CLI、store 與 view。

| 執行 | 測試檔 | 收集 | 通過 | 失敗 | 略過 |
|---|---|---:|---:|---:|---:|
| **第五版 `116f4115c5`**，全部測試 | `test_seed_dev_orders_reread.py` | 129 | 129 | 0 | 0 |
| 同上 | `test_order_run_settlement.py` | 10 | 10 | 0 | 0 |
| **反例：第四版 driver `f15ab2b4f2`**，本次新增 3 項同鍵併發新增測試 | `test_seed_dev_orders_reread.py` | 3 | 1 | 2 | 0 |

- 第四版反例中有 2 項判定期間同鍵併發新增測試失敗（`committed-after-for-share` 與 `uncommitted-before-for-share`），兩者都出現 `assert (0 == 1)`：第四版印出 `JUDGED step 4 recovery`、執行 raw load、覆蓋外部 SQL 新增的列與雙時鐘，寫入兩筆核准並完成結清，第 6 節 `order_clocks_changed` 為 `0`；第 3 項 `after-the-read` 通過（因無判定前競態時 `upsert` 已先寫入新列）。第五版 3 項全部通過，證明缺列併發新增在 raw load 前拒絕且正常新訂單持有唯一鍵寫鎖橫跨 raw load 至提交。
- 第三版的反例（8 項併發與回復測試中 3 項失敗）於第四版送審時執行，本次沒有重跑，清單見第 9 節；相同的情況已包含在上表第五版的全部測試中，全部通過。
- 第二版的反例（11 項，針對快照相同但既有投影／權威不同或新訂單隔離）於第三版送審時執行，本次沒有重跑，清單見第 9 節；相同的情況已包含在上表第五版的全部測試中，全部通過。
- 第一版的反例（6 項）於第二版送審時執行，本次沒有重跑，清單見第 9 節；相同的情況已包含在上表第五版的全部測試中，全部通過。
- 更早的反例（修正前的 driver `2a4a388bb4`，步驟 58 相關的 26 項全部失敗，訊息為 `takes a 2-day window and this step allows 1`）於 2026-12-26 執行，本次沒有重跑；清單見第 9 節。
- 離線檢查 `OPERATION=offline` 通過：58 個步驟、145 筆訂單，exit 0。
- `ruff check` 通過。

另外用一次性比對（第 8 節）檢查修正前的 `2a4a388bb4` 與第五版的規劃（2026-12-27 重跑，結果與前四版相同）：正式計畫 58 步，每步 0 至 3 筆中斷，涵蓋三種狀態、原視窗與加長視窗、已結清與未結清，共 28,665 種。

- 步驟 1 至 57：新舊版的視窗、結清名單與拒絕訊息完全相同。
- 步驟 58：需要復原的 371 種都規劃為每天一次單日重讀。其中 302 種舊版拒絕，69 種與舊版相同。

## 4. 要求與測試

| 要求 | 測試（`tests/integration/test_seed_dev_orders_reread.py`） |
|---|---|
| 三種狀態的九種雙筆組合、三筆與四筆混合：一次單日重讀、讀到結尾、逐筆同次結清；原 run 與既有訂單時間不變 | `test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day`（11 項） |
| 結清後同一天再中斷 | `test_a_settled_proof_day_that_is_cut_off_again_lists_every_run_again`（3 項） |
| 復原本身又被切斷 | `test_a_proof_day_recovery_that_is_cut_off_itself_can_be_recovered`（3 項） |
| 兩天各中斷兩次，每天各一次重讀；停在兩天之間後續跑 | `test_two_proof_days_cut_off_twice_take_one_reread_each`、`test_a_recovery_that_pauses_between_two_proof_days_continues` |
| 漏列、錯列、重複、缺任一核准欄位：寫入前拒絕 | 以上除最後一項外都檢查 |
| 24 小時內的 `RUNNING`：寫入前拒絕，時間不變 | `test_a_proof_day_with_a_recent_running_reread_waits` |
| 訂單在工具檢查之後、CLI 讀取之前改變（中斷的 run 寫入的，或更早載入的；各測兩個時間點，每批只放 1 筆，且改變的訂單排在新訂單之後）：載入前拒絕，時間、核准、lineage、raw 都不變；內容恢復後可復原 | `test_an_order_that_changes_after_the_checks_is_refused_before_any_load`（4 項） |
| 訂單在 CLI 讀完之後才改變：只投影已判定的內容，正常結清，時間不變 | `test_an_order_that_changes_after_the_read_does_not_reach_the_pipeline` |
| 來源快照相同，但既有訂單的金額或狀態不同、權威是 `transaction` 或 `trade`、或沒有權威紀錄（中斷的 run 寫入的，或更早載入的）：載入前拒絕，既有投影、兩個時間、raw、原 run、核准都不變；還原後可復原 | `test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load`（10 項） |
| 新訂單會被隔離：載入前拒絕；修正後可復原 | `test_an_order_that_would_be_quarantined_is_refused_before_any_load` |
| 訂單在 `after-the-read` 遭遇獨立 SQL 更新（中斷的 run 寫入的，或更早載入的）：Part A 以 `lock_timeout=150ms` 驗證拋出 `LockNotAvailable` (`55P03`)；Part B 以雙執行緒確認在 `pg_locks` 等待，直到提交後才更新且不被覆蓋回原金額 | `test_a_concurrent_sql_update_after_the_read_is_serialized_by_the_guarded_transaction`（2 項） |
| 訂單在判斷前（`before-the-cli` 或 `before-the-read`）被獨立 SQL 交易改為金額 1（時鐘不動、來源 envelope 不變）：載入前拒絕，投影、兩個時鐘、raw、原 run、核准都不變；還原後可復原 | `test_a_stored_order_changed_right_before_the_read_is_refused_before_any_load`（4 項） |
| 併發 `store.apply_batch` canonical writer 在 `after-the-read` 等待 canonical advisory lock（`pg_locks` `locktype='advisory'`），於本輪提交後才寫入 | `test_a_concurrent_canonical_writer_after_the_read_waits_for_the_guarded_transaction` |
| 判定期間缺列遭遇同鍵併發 SQL 新增（`committed-after-for-share` 與 `uncommitted-before-for-share`）：在 raw load 前拒絕（無 `JUDGED`、無 `loads`），保留另一交易提交的資料與雙時鐘，無 lineage／authority／raw／核准，原 run 未結清；移除外部列後可正常復原 | `test_a_concurrent_sql_insert_of_a_missing_order_during_judgment_is_refused_before_any_load`（2 項） |
| 正常新訂單在 `after-the-read` 遭遇同鍵併發 SQL 新增：以 `lock_timeout=150ms` 驗證拋出 `LockNotAvailable` (`55P03`)，證明唯一鍵寫鎖橫跨 raw load 至提交 | `test_a_concurrent_sql_insert_after_the_read_is_serialized_by_the_guarded_transaction` |
| 判斷後 `raw_loader.load` 失敗：開啟中的 canonical transaction 完整回復（含新插入的訂單與 lineage），僅留一筆未載入資料的 `FAILED` run | `test_a_raw_load_failure_after_judgment_rolls_back_the_pending_projection` |
| 復原的時間估計為單次投影 | `test_a_recovery_that_pauses_between_two_proof_days_continues` |
| 計數後新增訂單，使當天超過單批上限：載入前拒絕 | `test_a_day_that_outgrows_one_batch_after_the_count_is_refused_before_any_load` |
| 訂單被刪除、訂單內容改變（中斷的 run 寫入的，或更早載入的）、有隔離紀錄、來源 checksum 無法重現：全部不結清，時間不變；內容恢復後可復原 | `test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled`（5 項） |
| 正式計畫 58 步的復原都符合 CLI 上限 | `test_every_reviewed_step_plans_a_recovery_the_cli_accepts_or_refuses` |

舊版有兩項測試預期步驟 58 被切斷兩次時拒絕，已由上表取代：`test_a_proof_day_killed_twice_is_refused_before_any_write`、`test_a_proof_day_that_failed_reconciliation_is_only_recoverable_once`。

拒絕後留下的紀錄有兩種，都沒有核准紀錄，既有訂單的時間也不變：

- 會改變既有訂單，或有訂單會被隔離：多一筆沒有載入資料的 `FAILED` 紀錄。
- 訂單被刪除、中斷的 run 已有隔離紀錄、checksum 不符：要重讀後才由結清規則拒絕，所以多一筆成功的重讀紀錄。

## 5. 重跑方式

不需要 Docker 或任何連線設定。在乾淨的暫存目錄執行，不要在工具分支或文件分支上混入另一邊的程式：

```bash
git fetch origin dev fix/seed-dev-orders-reread-daily-recovery-261227
git worktree add --detach --no-checkout /tmp/day-recovery-check 116f4115c5b19b30efc781661bea12978dd33703 && cd /tmp/day-recovery-check
git sparse-checkout init --no-cone
git sparse-checkout set '/*' '!**/tests/sources' '!**/tests/sources/**' '!**/test_listing_production_asset.py*' '!**/*\\*' '!**/*\\*/**'
git checkout --detach 116f4115c5b19b30efc781661bea12978dd33703
git diff --stat 2a4a388bb41fd2c2cdaa8020bb5bb7bcb0addb1b HEAD   # 只有兩個檔案
git checkout 2d6dc66845bc7284ddd4d590bf2fd4bab32a902c -- apps modules shared packages pipelines services models product_ops solver \
  infra/vendor pyproject.toml uv.lock tests/conftest.py tests/integration/test_order_run_settlement.py \
  docs/evidence/runtime/ODP-DEV-ORDER-RUN-SETTLEMENT-261223 \
  ':(exclude,glob)**/tests/sources/**' ':(exclude,glob)**/test_listing_production_asset.py*'   # 受保護內容不取出
UV_PYTHON=3.12 uv sync --frozen
OPERATION=offline python3 .github/scripts/seed_dev_orders_reread_driver.py
env -u INTAKE_TEST_DATABASE_URL .venv/bin/python -m pytest -rs \
  tests/integration/test_seed_dev_orders_reread.py tests/integration/test_order_run_settlement.py
# 反例：同一份測試，換回第四版的 driver（預期 3 項中 2 項判定期間併發新增測試失敗）
git show f15ab2b4f200de1f3658e02ea6e7f58119954b5a:.github/scripts/seed_dev_orders_reread_driver.py > .github/scripts/seed_dev_orders_reread_driver.py
env -u INTAKE_TEST_DATABASE_URL .venv/bin/python -m pytest -rs tests/integration/test_seed_dev_orders_reread.py \
  -k "concurrent_sql_insert"
git checkout HEAD -- .github/scripts/seed_dev_orders_reread_driver.py
# 更早的反例：第三版的 driver（預期 8 項中 3 項併發測試失敗）
git show d2e77272c071e036352828c17267137dad10d82a:.github/scripts/seed_dev_orders_reread_driver.py > .github/scripts/seed_dev_orders_reread_driver.py
env -u INTAKE_TEST_DATABASE_URL .venv/bin/python -m pytest -rs tests/integration/test_seed_dev_orders_reread.py \
  -k "concurrent_sql_update_after_the_read or stored_order_changed_right_before_the_read or concurrent_canonical_writer_after_the_read or raw_load_failure_after_judgment"
git checkout HEAD -- .github/scripts/seed_dev_orders_reread_driver.py
# 更早的反例：第二版的 driver（預期 11 項失敗，其中 10 項顯示 order_clocks_changed 1 筆）
git show 56a871f2133eb7b93b24ec77fe1afab87ba0253c:.github/scripts/seed_dev_orders_reread_driver.py > .github/scripts/seed_dev_orders_reread_driver.py
env -u INTAKE_TEST_DATABASE_URL .venv/bin/python -m pytest -rs tests/integration/test_seed_dev_orders_reread.py \
  -k "unchanged_source or quarantined_is"
git checkout HEAD -- .github/scripts/seed_dev_orders_reread_driver.py
# 更早的反例與規劃比對：修正前的 driver
git show 2a4a388bb41fd2c2cdaa8020bb5bb7bcb0addb1b:.github/scripts/seed_dev_orders_reread_driver.py > /tmp/old_driver.py
# 第 8 節的比對內容先存成 /tmp/compare_plans.py
PYTHONPATH=. .venv/bin/python /tmp/compare_plans.py \
  /tmp/old_driver.py .github/scripts/seed_dev_orders_reread_driver.py
cp /tmp/old_driver.py .github/scripts/seed_dev_orders_reread_driver.py
env -u INTAKE_TEST_DATABASE_URL .venv/bin/python -m pytest -rs tests/integration/test_seed_dev_orders_reread.py \
  -k "proof_day or every_reviewed"
```

本次執行於上述 `--no-checkout` + sparse-checkout 建立的乾淨暫存 worktree 完成，並核對 `**/tests/sources*` 與 `**/test_listing_production_asset.py*` 數量為 0。

**送審收據的組成**：卡片宣告的兩個驗證指令需要工具分支的檔案，單獨在本文件提交上無法執行。所以送審前再用 `task_verification.py` 在上述暫存目錄執行同樣的指令，其 git HEAD 指向本文件提交，工作目錄疊加工具提交的檔案；pytest 以 `PYTEST_ADDOPTS="-n 4"` 平行執行，選取的測試不變。因此送審收據綁定的 SHA 是文件提交，實際受測的工具是第 1 節的提交。

## 6. 接回第 5 節

1. **獨立審查**：同一位審查者核對工具提交與本文件 PR 的提交。
2. **Ops 開立並合併工具 PR**。合併只觸發離線檢查，不連線。開立前再讀回一次遠端 SHA：

   ```bash
   gh pr create --repo alfloop-dev/odayplus --draft --base seed-dev-data-backfill \
     --head fix/seed-dev-orders-reread-daily-recovery-261227 \
     --title "ODP-DEV-ORDER-DAY-RECOVERY-261227: settle a proof day with one reread" \
     --body "SIMULATED data only. Step 58: a day cut off several times is settled by one reread of that day. Merging only runs the offline check. Evidence: docs/evidence/runtime/ODP-DEV-ORDER-DAY-RECOVERY-261227 on dev."
   ```
3. **步驟 23 至 57 不必等這次合併**，兩版的行為相同。依 Actions 紀錄，步驟 1 至 22 已完成，下一步是 23。
4. **步驟 58** 建議在新版合併後執行。目前已合併的 `a3a30d6013` 在同一天被切斷兩次時會停住；只切斷一次時可以復原，但沒有投影前的判定：既有訂單若會改變，會先改變時間，之後才停止。
5. 每次 `reread` 都要有適用的核准。復原也是核准結清，理由要涵蓋列出的每一筆 run。

## 7. 限制

- 投影前的判定與單一受保護交易只用於步驟 58 的**復原**。步驟 1 至 57 與沒有中斷的步驟 58 沿用原行為（每筆訂單各自提交）：既有訂單若會改變，要到寫入後才由第 6 節差異發現並停止。
- 步驟 58 的復原會在單一營業日的範圍內開啟一個 canonical transaction，從來源讀完起持有該日的 scope／canonical advisory lock、既有 `core.transactions` 列的 `FOR SHARE` 列鎖、新插入 `core.transactions(transaction_id)` 鍵的唯一鍵寫鎖，以及 `transaction_authority` 列鎖，橫跨 raw load 至提交為止；若判斷拒絕或 raw load 失敗則立即回復並釋放鎖。交易受既有的 `lock_timeout=60s` 與 `statement_timeout=600s` 限制。
- 既有訂單若與來源的投影不同，工具只會拒絕，不會修正。要先查明原因；哪一邊才正確不由工具決定。
- 內容無法重現時仍然無法復原，這項核對沒有放寬。
- 多天復原若停在兩天之間，`PAUSED` 印出的仍是原本整串 run id。直接照填會在寫入前被拒絕，並印出剩下的正確內容。這是既有行為，本卡沒有改。
- 未在本機驗證：真正的 Mongo、Cloud SQL、GitHub 的取消與排隊，以及 dev 的實際內容。

## 8. 新舊版規劃比對

一次性檢查，不屬於工具，也沒有加入工具分支。只在記憶體中呼叫兩版的 `writes_for`，不連線。

<details><summary><code>compare_plans.py</code></summary>

```python
"""Old vs new driver: same rereads or refusal for steps 1-57; step 58 one day read once. SIMULATED."""
import importlib.util, itertools, os, sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
old_path, new_path = sys.argv[1:3]
def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path); m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m; spec.loader.exec_module(m); return m
old, new = load("old_driver", old_path), load("new_driver", new_path)
S = ("RUNNING", "FAILED", "RECONCILIATION_FAILED"); started = datetime(2026, 12, 24, tzinfo=UTC)
for n in old.APPROVAL_INPUTS: os.environ[n] = "2026-01-01T00:00:00+00:00"
def row(status, key, w): return dict(status=status, partition_key=key, window_start=w[0], window_end=w[1], started_at=started, needs_approval=True)
def outcome(m, step, runs, settled, cut):
    os.environ["RECOVER_RUN_ID"] = ",".join(cut)
    state = m.State(runs=runs, settled=frozenset(settled), proven=frozenset(), originals={}, clocks={}, approvals={})
    try: return [(w.start, w.end, w.partition_days, w.settle, w.targets) for w in m.writes_for(step, state)]
    except m.Refused as e: return str(e)
count, differ, last = 0, [], Counter()
plans = list(zip(old.load_plan(), new.load_plan(), strict=True))
for a, b in plans:
    assert repr(a) == repr(b)
    windows = new.windows_of(b)
    choice = [windows[0], windows[-1]] if b.number == 58 else windows
    for n in (0, 1, 2, 3):
        for combo in itertools.combinations_with_replacement(list(itertools.product(S, choice, (False, True))), n):
            for original_settled in ((False, True) if b.kind == "approved_settlement" else (False,)):
                runs = {r: row("FAILED", "x", (b.start, b.end)) for r in b.settles} if b.kind == "approved_settlement" else {}
                settled = set(runs) if original_settled else set()
                cut = []
                for i, (s, w, done) in enumerate(combo):
                    runs[f"cut{i}"] = row(s, "x", w); settled |= {f"cut{i}"} if done else set()
                    cut.append(f"cut{i}")
                if b.number == 58:  # a day with nothing unsettled is not pending
                    pending = {runs[c]["window_start"] for c in cut if c not in settled}
                    cut = [c for c in cut if runs[c]["window_start"] in pending]
                x, y = outcome(old, a, runs, settled, cut), outcome(new, b, runs, settled, cut)
                count += 1
                if b.number != 58:
                    if x != y: differ.append((b.number, combo, x, y))
                elif cut:
                    assert not isinstance(y, str), y
                    assert all((e - s).days == 1 and (s, e) in windows for s, e, *_ in y)
                    assert sorted(r for w in y for r in w[3]) == sorted(cut) and len({w[0] for w in y}) == len(y) == len(pending)
                    last["old refused" if isinstance(x, str) else "old same" if x == y else "old other"] += 1
                else: assert x == y
print(f"compared {count} plans; steps 1-57 different: {len(differ)}; step 58: {dict(last)}")
sys.exit(bool(differ))
```

</details>

## 9. 完整本機輸出

各程序的收據（取自 JUnit；`final` 用 `-n 4` 平行執行）：

```text
v5-full exit=0 start=2026-12-27T06:13:34Z end=2026-12-27T06:29:11Z tests=139 failures=0 skipped=0
v4-counterexample exit=1 start=2026-12-27T06:11:00Z end=2026-12-27T06:13:00Z tests=3 failures=2 skipped=0
v4-full (f15ab2b4f2) exit=0 start=2026-12-27T04:07:37Z end=2026-12-27T04:37:59Z tests=136 failures=0 skipped=0
v3-counterexample exit=1 start=2026-12-27T04:02:37Z end=2026-12-27T04:07:26Z tests=8 failures=3 skipped=0
v3-final (d2e77272c0) exit=0 start=2026-12-27T02:10:18Z end=2026-12-27T02:35:50Z tests=128 failures=0 skipped=0
before-loaded-earlier (56a871f213) exit=1 start=2026-12-27T02:05:19Z end=2026-12-27T02:07:25Z tests=6 failures=6 skipped=0
before-cut-off-run (56a871f213) exit=1 start=2026-12-27T02:13:32Z end=2026-12-27T02:15:15Z tests=5 failures=5 skipped=0
```

<details><summary>反例，第四版 driver <code>f15ab2b4f2</code>：3 項新增同鍵併發新增測試（2 失敗、1 通過）</summary>

```text
FAILED test_seed_dev_orders_reread.py::test_a_concurrent_sql_insert_of_a_missing_order_during_judgment_is_refused_before_any_load[committed-after-for-share] -- assert (0 == 1) after JUDGED, raw load, overwrite, approval, and settlement (order_clocks_changed: 0)
FAILED test_seed_dev_orders_reread.py::test_a_concurrent_sql_insert_of_a_missing_order_during_judgment_is_refused_before_any_load[uncommitted-before-for-share] -- assert (0 == 1) after JUDGED, raw load, overwrite, approval, and settlement (order_clocks_changed: 0)
PASSED test_seed_dev_orders_reread.py::test_a_concurrent_sql_insert_after_the_read_is_serialized_by_the_guarded_transaction
```

</details>

<details><summary>反例，第三版 driver <code>d2e77272c0</code>（第四版送審時執行，本次未重跑）：8 項併發與回復測試（3 失敗、5 通過）</summary>

```text
PASSED test_seed_dev_orders_reread.py::test_a_stored_order_changed_right_before_the_read_is_refused_before_any_load[loaded-earlier-before-the-cli]
PASSED test_seed_dev_orders_reread.py::test_a_stored_order_changed_right_before_the_read_is_refused_before_any_load[loaded-earlier-before-the-read]
PASSED test_seed_dev_orders_reread.py::test_a_stored_order_changed_right_before_the_read_is_refused_before_any_load[projected-by-a-cut-off-run-before-the-cli]
PASSED test_seed_dev_orders_reread.py::test_a_stored_order_changed_right_before_the_read_is_refused_before_any_load[projected-by-a-cut-off-run-before-the-read]
PASSED test_seed_dev_orders_reread.py::test_a_raw_load_failure_after_judgment_rolls_back_the_pending_projection
FAILED test_seed_dev_orders_reread.py::test_a_concurrent_sql_update_after_the_read_is_serialized_by_the_guarded_transaction[loaded-earlier] -- DID NOT RAISE LockNotAvailable
FAILED test_seed_dev_orders_reread.py::test_a_concurrent_sql_update_after_the_read_is_serialized_by_the_guarded_transaction[projected-by-a-cut-off-run] -- DID NOT RAISE LockNotAvailable
FAILED test_seed_dev_orders_reread.py::test_a_concurrent_canonical_writer_after_the_read_waits_for_the_guarded_transaction -- new_unsettled_runs: 1, targets_still_unsettled: 2, order_clocks_changed: 1
```

</details>

<details><summary>第五版 <code>116f4115c5</code>：139 項（新增 3 項同鍵併發新增測試，其餘 136 項清單與第四版相同且全部通過）</summary>

```text
PASSED test_seed_dev_orders_reread.py::test_a_concurrent_sql_insert_after_the_read_is_serialized_by_the_guarded_transaction
PASSED test_seed_dev_orders_reread.py::test_a_concurrent_sql_insert_of_a_missing_order_during_judgment_is_refused_before_any_load[committed-after-for-share]
PASSED test_seed_dev_orders_reread.py::test_a_concurrent_sql_insert_of_a_missing_order_during_judgment_is_refused_before_any_load[uncommitted-before-for-share]
```

</details>

<details><summary>第四版 <code>f15ab2b4f2</code>（第四版送審時執行）：136 項</summary>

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
PASSED test_seed_dev_orders_reread.py::test_a_concurrent_canonical_writer_after_the_read_waits_for_the_guarded_transaction
PASSED test_seed_dev_orders_reread.py::test_a_concurrent_sql_update_after_the_read_is_serialized_by_the_guarded_transaction[loaded-earlier]
PASSED test_seed_dev_orders_reread.py::test_a_concurrent_sql_update_after_the_read_is_serialized_by_the_guarded_transaction[projected-by-a-cut-off-run]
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
PASSED test_seed_dev_orders_reread.py::test_a_day_that_outgrows_one_batch_after_the_count_is_refused_before_any_load
PASSED test_seed_dev_orders_reread.py::test_a_failed_step_stops_the_plan_and_can_be_resumed[cancelled]
PASSED test_seed_dev_orders_reread.py::test_a_failed_step_stops_the_plan_and_can_be_resumed[error]
PASSED test_seed_dev_orders_reread.py::test_a_killed_reread_needs_an_approved_recovery[approved]
PASSED test_seed_dev_orders_reread.py::test_a_killed_reread_needs_an_approved_recovery[plain]
PASSED test_seed_dev_orders_reread.py::test_a_plain_step_killed_twice_can_be_recovered
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[FAILED+FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[FAILED+RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[FAILED+RUNNING]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RECONCILIATION_FAILED+FAILED+RUNNING+RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RECONCILIATION_FAILED+FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RECONCILIATION_FAILED+RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RECONCILIATION_FAILED+RUNNING]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RUNNING+FAILED+RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RUNNING+FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RUNNING+RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RUNNING+RUNNING]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_recovery_that_is_cut_off_itself_can_be_recovered[FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_recovery_that_is_cut_off_itself_can_be_recovered[RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_recovery_that_is_cut_off_itself_can_be_recovered[RUNNING]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled[changed-earlier-order]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled[changed]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled[deleted]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled[not-reproduced]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled[quarantined]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_with_a_recent_running_reread_waits
PASSED test_seed_dev_orders_reread.py::test_a_raw_load_failure_after_judgment_rolls_back_the_pending_projection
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
PASSED test_seed_dev_orders_reread.py::test_a_recovery_that_pauses_between_two_proof_days_continues
PASSED test_seed_dev_orders_reread.py::test_a_recovery_that_pauses_halfway_continues_with_the_same_recover_run_id
PASSED test_seed_dev_orders_reread.py::test_a_rejected_backfill_call_still_reports_section_6
PASSED test_seed_dev_orders_reread.py::test_a_settled_proof_day_that_is_cut_off_again_lists_every_run_again[FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_settled_proof_day_that_is_cut_off_again_lists_every_run_again[RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_settled_proof_day_that_is_cut_off_again_lists_every_run_again[RUNNING]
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
PASSED test_seed_dev_orders_reread.py::test_a_stored_order_changed_right_before_the_read_is_refused_before_any_load[loaded-earlier-before-the-cli]
PASSED test_seed_dev_orders_reread.py::test_a_stored_order_changed_right_before_the_read_is_refused_before_any_load[loaded-earlier-before-the-read]
PASSED test_seed_dev_orders_reread.py::test_a_stored_order_changed_right_before_the_read_is_refused_before_any_load[projected-by-a-cut-off-run-before-the-cli]
PASSED test_seed_dev_orders_reread.py::test_a_stored_order_changed_right_before_the_read_is_refused_before_any_load[projected-by-a-cut-off-run-before-the-read]
PASSED test_seed_dev_orders_reread.py::test_a_whole_month_recovery_killed_itself_can_be_recovered[longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_whole_month_recovery_killed_itself_can_be_recovered[own-window]
PASSED test_seed_dev_orders_reread.py::test_a_whole_month_recovery_yields_between_its_rereads_and_continues
PASSED test_seed_dev_orders_reread.py::test_a_whole_month_step_that_failed_empty_is_just_run_again
PASSED test_seed_dev_orders_reread.py::test_an_order_that_changes_after_the_checks_is_refused_before_any_load[loaded-earlier-before-the-cli]
PASSED test_seed_dev_orders_reread.py::test_an_order_that_changes_after_the_checks_is_refused_before_any_load[loaded-earlier-before-the-read]
PASSED test_seed_dev_orders_reread.py::test_an_order_that_changes_after_the_checks_is_refused_before_any_load[projected-by-a-cut-off-run-before-the-cli]
PASSED test_seed_dev_orders_reread.py::test_an_order_that_changes_after_the_checks_is_refused_before_any_load[projected-by-a-cut-off-run-before-the-read]
PASSED test_seed_dev_orders_reread.py::test_an_order_that_changes_after_the_read_does_not_reach_the_pipeline
PASSED test_seed_dev_orders_reread.py::test_an_order_that_would_be_quarantined_is_refused_before_any_load
PASSED test_seed_dev_orders_reread.py::test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load[loaded-earlier-amount]
PASSED test_seed_dev_orders_reread.py::test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load[loaded-earlier-no-authority]
PASSED test_seed_dev_orders_reread.py::test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load[loaded-earlier-status]
PASSED test_seed_dev_orders_reread.py::test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load[loaded-earlier-trade-authority]
PASSED test_seed_dev_orders_reread.py::test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load[loaded-earlier-transaction-authority]
PASSED test_seed_dev_orders_reread.py::test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load[projected-by-a-cut-off-run-amount]
PASSED test_seed_dev_orders_reread.py::test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load[projected-by-a-cut-off-run-no-authority]
PASSED test_seed_dev_orders_reread.py::test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load[projected-by-a-cut-off-run-status]
PASSED test_seed_dev_orders_reread.py::test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load[projected-by-a-cut-off-run-trade-authority]
PASSED test_seed_dev_orders_reread.py::test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load[projected-by-a-cut-off-run-transaction-authority]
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
PASSED test_seed_dev_orders_reread.py::test_two_proof_days_cut_off_twice_take_one_reread_each
PASSED test_seed_dev_orders_reread.py::test_writes_are_refused_before_any_access_without_explicit_approval[gate]
PASSED test_seed_dev_orders_reread.py::test_writes_are_refused_before_any_access_without_explicit_approval[reread]
PASSED test_seed_dev_orders_reread.py::test_writes_are_refused_before_any_access_without_explicit_approval[restore]
```

</details>

<details><summary>反例，第二版 driver <code>56a871f213</code>（第三版送審時執行，本次未重跑）：11 項</summary>

```text
FAILED test_seed_dev_orders_reread.py::test_an_order_that_would_be_quarantined_is_refused_before_any_load
FAILED test_seed_dev_orders_reread.py::test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load[loaded-earlier-amount]
FAILED test_seed_dev_orders_reread.py::test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load[loaded-earlier-no-authority]
FAILED test_seed_dev_orders_reread.py::test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load[loaded-earlier-status]
FAILED test_seed_dev_orders_reread.py::test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load[loaded-earlier-trade-authority]
FAILED test_seed_dev_orders_reread.py::test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load[loaded-earlier-transaction-authority]
FAILED test_seed_dev_orders_reread.py::test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load[projected-by-a-cut-off-run-amount]
FAILED test_seed_dev_orders_reread.py::test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load[projected-by-a-cut-off-run-no-authority]
FAILED test_seed_dev_orders_reread.py::test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load[projected-by-a-cut-off-run-status]
FAILED test_seed_dev_orders_reread.py::test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load[projected-by-a-cut-off-run-trade-authority]
FAILED test_seed_dev_orders_reread.py::test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load[projected-by-a-cut-off-run-transaction-authority]
```

`unchanged_source` 的 10 項第 6 節差異相同，run 與訂單 id 每次執行都不同：

```text
"targets_still_unsettled": 0, "order_clocks_changed": 1, "approvals_changed": 0
```

</details>

<details><summary>反例，第一版 driver <code>7d8177d9ce</code>（第二版送審時執行，本次未重跑）：6 項</summary>

```text
FAILED test_seed_dev_orders_reread.py::test_a_day_that_outgrows_one_batch_after_the_count_is_refused_before_any_load
FAILED test_seed_dev_orders_reread.py::test_an_order_that_changes_after_the_checks_is_refused_before_any_load[loaded-earlier-before-the-cli]
FAILED test_seed_dev_orders_reread.py::test_an_order_that_changes_after_the_checks_is_refused_before_any_load[loaded-earlier-before-the-read]
FAILED test_seed_dev_orders_reread.py::test_an_order_that_changes_after_the_checks_is_refused_before_any_load[projected-by-a-cut-off-run-before-the-cli]
FAILED test_seed_dev_orders_reread.py::test_an_order_that_changes_after_the_checks_is_refused_before_any_load[projected-by-a-cut-off-run-before-the-read]
FAILED test_seed_dev_orders_reread.py::test_an_order_that_changes_after_the_read_does_not_reach_the_pipeline
```

其中第 2 至 5 項（訂單在工具檢查之後改變的四項）的第 6 節差異相同，run 與訂單 id 每次執行都不同；第 1 項是單批上限，第 6 項是讀完之後才改變，都不屬於這個缺陷：

```text
"new_unsettled_runs": 1, "targets_still_unsettled": 3, "original_runs_changed": 0, "order_clocks_changed": 1, "approvals_changed": 0
```

</details>

<details><summary>更早的反例，修正前的 driver <code>2a4a388bb4</code>（2026-12-26 執行，本次未重跑）：26 項</summary>

```text
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[FAILED+FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[FAILED+RECONCILIATION_FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[FAILED+RUNNING]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RECONCILIATION_FAILED+FAILED+RUNNING+RECONCILIATION_FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RECONCILIATION_FAILED+FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RECONCILIATION_FAILED+RECONCILIATION_FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RECONCILIATION_FAILED+RUNNING]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RUNNING+FAILED+RECONCILIATION_FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RUNNING+FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RUNNING+RECONCILIATION_FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RUNNING+RUNNING]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_recovery_that_is_cut_off_itself_can_be_recovered[FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_recovery_that_is_cut_off_itself_can_be_recovered[RECONCILIATION_FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_recovery_that_is_cut_off_itself_can_be_recovered[RUNNING]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled[changed-earlier-order]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled[changed]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled[deleted]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled[not-reproduced]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled[quarantined]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_with_a_recent_running_reread_waits
FAILED test_seed_dev_orders_reread.py::test_a_recovery_that_pauses_between_two_proof_days_continues
FAILED test_seed_dev_orders_reread.py::test_a_settled_proof_day_that_is_cut_off_again_lists_every_run_again[FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_settled_proof_day_that_is_cut_off_again_lists_every_run_again[RECONCILIATION_FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_settled_proof_day_that_is_cut_off_again_lists_every_run_again[RUNNING]
FAILED test_seed_dev_orders_reread.py::test_every_reviewed_step_plans_a_recovery_the_cli_accepts_or_refuses
FAILED test_seed_dev_orders_reread.py::test_two_proof_days_cut_off_twice_take_one_reread_each
```

</details>
