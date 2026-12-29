# 步驟 58：同一營業日多次中斷的單日復原

> 資料標示：**SIMULATED**。所有測試資料都是合成資料，不是實際事故。
> 狀態：**只有離線驗證**。新版工具未合併、未在 GitHub 或 dev 執行；本卡沒有連線 dev、沒有寫入，也沒有觸發任何 workflow。
> 實際寫入仍須由蔡尚志或 Ops 另行核准，本文件不構成核准。

接回 `ODP-PRODUCTION-MODEL-REGISTRY-001`，接續已結案的 `DEV-FIX-35F18D56DDCF5DD4`（#2148、#2170）。操作方式見[操作手冊](../ODP-DEV-ORDER-RUN-SETTLEMENT-261223/README.md)第 5 節停止方法第 5、6 點。

## 1. 交付內容

| 項目 | 值 |
|---|---|
| 工具提交 | `887515ea969e40ca783013206d67f0d584d56f78`（第七版；第一版 `7d8177d9ced7131169ce3873398eaa8bdbe9b113`、第二版 `56a871f2133eb7b93b24ec77fe1afab87ba0253c`、第三版 `d2e77272c071e036352828c17267137dad10d82a`、第四版 `f15ab2b4f200de1f3658e02ea6e7f58119954b5a`、第五版 `116f4115c5b19b30efc781661bea12978dd33703` 與第六版 `448d9e2cd8771cae7c01e960864c12343757c9fd` 經獨審退回，見第 2 節） |
| 工具分支 | `fix/seed-dev-orders-reread-daily-recovery-261227`；2026-12-29T06:41:40Z 讀回的遠端 SHA 相同 |
| 工具基準 | `seed-dev-data-backfill` 的 `2a4a388bb41fd2c2cdaa8020bb5bb7bcb0addb1b`（#2170 的合併提交）。該分支最新遠端為每日餵送的 `78fa167d143d55c507f7711c69c483ee0aa27e5c`，與本次兩檔無關 |
| 工具差異 | 只有 `.github/scripts/seed_dev_orders_reread_driver.py` 與 `tests/integration/test_seed_dev_orders_reread.py` |
| 測試疊加的 `dev` 程式 | 第七版全套與第六版反例疊加正式 `origin/dev` `9ab491138016adf2f9955367b776864dbd9f28bb`；本文件分支已同步併入 `origin/dev` `68d7134da1fe19ac276bfa779bb952782c6ebe5d`（前次為 `979e616bbd47196a157265a62df476d5f14972f2`）。上述三者與 `d00527660d7ad229597396ea8b34fb2b12fb578a` 相比，PR #2211（`ODP-ORDER-CANONICAL-INSERT-RESULT-261227`，合併為 `aefb03a7db9f33cea007ed48283d32db4a1fbdd9`）相關檔案（`apps/data_platform/store.py`、`product_ops/modeling/sql/model_ready_views.sql`、`tests/integration/test_order_run_settlement.py`）完全相同，零差異 |
| 工具 PR | 未開立，由 Ops 依原流程另開；`seed-dev-data-backfill` 的 PR 不會跑 CI |

本文件 PR 只有文件，不含工具程式。兩個分支不互相合併。

## 2. 問題與修正

同一天的重讀被切斷兩次後，舊版要求一個兩天的視窗，而步驟 58 只准讀一天，所以照填 `RECOVER_RUN_ID` 也一律拒絕。

結清規則其實不需要兩天：同一天的一次完整重讀，可以同次結清它列出的全部 run，前提是該視窗所有需要核准的 run 都有列出。因此：

- **`settling_writes`**：步驟 58 對每個需要復原的日子只規劃一次單日重讀，列出那一天所有中斷的 run，包括先前已結清的。步驟 1 至 57 的規則沒有改。
- **對齊 `model_ready_views.sql` 的空失敗與隔離判準**（`EMPTY_FAILURE_SQL`、`RUN_COLUMNS`）：`recoverable_order_runs` 只允許 `status = 'FAILED'`、`processed_count = 0`、`valid_loaded = 0`、`quarantined_count = 0`、`finished_at IS NOT NULL`、`started_at <= finished_at`，且無 `canonical_lineage` 與 `quarantined_records` 的空失敗免核准。`RUN_COLUMNS` 改用 `IS NOT TRUE`，避免 `finished_at` 為 `NULL` 時因三值邏輯誤判為不需核准；凡僅有隔離紀錄／計數的 `FAILED` run 一律視為 `needs_approval`。
- **判定實際要投影的那一次讀取，並共用單一 canonical transaction、基準身分／時鐘核對與既有 store 新增結果**（`judged_read`、`_PendingProjection`、`guarded_apply_batch`）：步驟 58（`daily_proof`）的所有讀取（含一般與復原）皆進入 `judged_read(connect, write, state.clocks)`。backfill CLI 自己的那次讀取先讀到結尾，在單一 canonical transaction 內先重檢當天窗口內所有 run（排除本 run），若有未列於 `write.settle` 且不符合 `EMPTY_FAILURE_SQL` 的 run（包含來源讀畢後才出現隔離的空 `FAILED` run），立即拒絕且不載入任何 raw；非空批次再以 `store.py` 現有的 `apply_batch` 投影一次。投影前於既有 `_guard_deleted` 取得 Level 1（scope）與 Level 2（canonical target）advisory lock 之後，立即對 `core.transactions` 執行 `SELECT ctid::text, observation_time, ingested_at ... FOR SHARE` 取鎖，並於呼叫 `store._upsert_transaction(...)` 之前先對照 `state.clocks`（正規化 `str(tx_id).lower()`，並於每個分割提交後更新 `new_clocks`）進行完整的 2×2 核對：
  - **基準有、目前 `FOR SHARE` 查無列**（基準訂單在判定前遭刪除）：立即拋出 `Refused`（`baseline stored order ... is missing before projection, nothing loaded`）回復整筆交易，不重新插入、不載入 raw、不寫核准或結清；
  - **基準有、目前 `FOR SHARE` 有列但 `(observation_time, ingested_at)` 不符基準**：立即拋出 `Refused`（`baseline stored order ... clock changed before projection, nothing loaded`）回復整筆交易；
  - **基準無、目前 `FOR SHARE` 卻已有列**（在 `FOR SHARE` 前遭遇同鍵併發新增並提交）：立即拋出 `Refused`（`concurrent insert of stored order ..., nothing loaded`）回復整筆交易，不呼叫 `upsert`；
  - **基準無、目前 `FOR SHARE` 亦查無列**：才呼叫 PR #2211（`ODP-ORDER-CANONICAL-INSERT-RESULT-261227`）的 `store._upsert_transaction(...) -> bool`，不複製 `INSERT INTO core.transactions`：
    - 回傳 `False`（同鍵併發搶寫）或非布林單例（如 `None`，表示 `dev` 程式尚未包含 PR #2211），立即拋出 `Refused` 回復整筆交易並保留對方列、金額、雙時鐘、權屬與血緣；
    - 回傳 `True` 時才將 `tx_id` 記錄至 `new_rows`，維持唯一鍵寫鎖橫跨 raw load 至提交。
  - **基準有、目前 `FOR SHARE` 有列且雙時鐘一致**：記錄至 `before_rows`，維持 `FOR SHARE` 列鎖橫跨 `upsert` 與 raw load，若寫入後出現：
    - 既有訂單的 `(ctid, observation_time, ingested_at)` 有任何變動（涵蓋兩個時鐘前進與同微秒列更新）；
    - 有訂單會被隔離（這樣的重讀無法結清，還會擋住同一天之後的復原）；
    - 有效投影筆數不等於讀取筆數；
    - 筆數超過單批上限；
    則立即回復整筆交易。
- 判定通過後，該交易與所有列鎖、advisory lock 及新增鍵的唯一鍵寫鎖保持開啟，橫跨 `raw_loader.load`，直到 pipeline 最後一次呼叫 `guarded_apply_batch` 核對批次信封（`source_snapshot_id`、`content_sha256`、`run_id`）完全相符才提交；若批次不符或 raw load 失敗，整筆待提交交易立即回復。兩個 hook 都限定在擁有交易的原執行緒，以免影響其他併發 canonical writer 走真實 `store.apply_batch` 與鎖定。
- 只用於步驟 58（`daily_proof`）。每筆訂單只投影一次，因此時間估計維持單次投影計算。

**第一版的缺陷（獨審退回）**：第一版在呼叫 CLI 前另外掃描一次來源，之後 CLI 再讀一次。訂單若在兩次讀取之間改變，比對會通過，pipeline 仍投影新內容並改變訂單時間，最後才拒絕結清。第二版起移除那次額外掃描，兩次讀取之間的空檔不存在了。

**第二版的缺陷（獨審退回）**：第二版只比對來源快照 ID。快照相同時，`store.py` 仍會在三種情況下更新既有訂單與兩個時間：既有投影的欄位不同、權威來源是 `transaction` 或 `trade`、沒有權威紀錄。第二版都會放行；實測中訂單時間改變，**而且核准已經寫入**，之後才由第 6 節差異發現。第三版起改以 store 自己的投影結果為準，不另維護規則。

**第三版的缺陷（獨審退回）**：第三版 `d2e77272c0` 的預演交易必定回復，在 `raw_loader.load` 與 pipeline 正式投影之前就釋放了所有鎖。獨審反例在 `after-the-read` 以獨立交易把既有訂單金額改為 1（時鐘不動、來源 envelope 不變）：第三版仍印出 `JUDGED`，正式投影把金額改回、兩個時鐘都移動，且寫入兩筆核准並結清兩筆原 run，最後才由第 6 節拒絕。第四版改由單一受保護的 canonical transaction 持有鎖橫跨判斷、raw load 與提交，徹底消除該競爭空檔。

**第四版的缺陷（獨審退回）**：第四版 `f15ab2b4f2` 對尚不存在的 `transaction_id` 執行 `SELECT ... FOR SHARE` 時不會取得鎖，也不將該鍵加入 `before_rows`。若獨立 SQL 交易在查無該列之後（或於 `FOR SHARE` 之前未提交並於寫入期間提交）新增相同 UUID，`store.py` 第 1418–1430 行的首次 `INSERT ... DO NOTHING` 會略過，後續第 1504–1545 行的 `ON CONFLICT DO UPDATE` 會覆蓋新列與 `observation_time`、`ingested_at`；由於 `before_rows` 與第 6 節基準都沒有該列，第四版會繼續 raw load 並結清。第五版在 `locking_upsert` 對缺列先以 `INSERT ... ON CONFLICT (transaction_id) DO NOTHING RETURNING transaction_id` 原子占位，競爭時在 raw load 前直接拋出 `Refused` 回復整筆交易並保留對方列與雙時鐘；正常新訂單則持有唯一鍵寫鎖橫跨 raw load 至提交。

**第五版的缺陷（獨審退回）**：第五版 `116f4115c5` 有三項缺口：(1) driver 第 865–895 行複製了 `store.py` 的整段 `INSERT INTO core.transactions` 與 13 欄映射，未沿用共用介面；(2) `RUN_COLUMNS` 只檢查 `status = 'FAILED' AND processed_count = 0 AND NOT EXISTS (canonical_lineage)`，漏掉 `valid_loaded = 0`、`quarantined_count = 0`、`finished_at IS NOT NULL`、`started_at <= finished_at` 與 `NOT EXISTS (quarantined_records)`，使僅有隔離紀錄／計數的空 `FAILED` 在原來源訂單金額已變時仍進入載入；(3) 一般步驟 58 未進入 `judged_read`，且復原未在來源讀畢後重檢窗口 run，使來源讀畢後才出現隔離的 4 例仍印出 `JUDGED` 並載入。第六版 `448d9e2cd8` 全數修正：移除重複 SQL 並改用 PR #2211 `store._upsert_transaction(...) -> bool`（缺結果時 fail-closed 回復）、新增對齊 `model_ready_views.sql` 的 `EMPTY_FAILURE_SQL` 與 `IS NOT TRUE`、所有步驟 58 讀取皆於 `project_and_lock` 內在 raw load 前重檢窗口 run。

**第六版的缺陷（獨審退回，Pi P1）**：第六版 `448d9e2cd8` 的 `reread()` 在第 1066 行讀取 `state.clocks`，但在第 1097 行呼叫 `judged_read(connect, write)` 時未傳入基準。`locking_upsert`（第 900–919 行）在 `SELECT ... FOR SHARE` 查無列時直接接受 `store._upsert_transaction(...) -> True` 並加入 `new_rows`，且只核對 `before_rows`（第 928–940 行）。因此在 `before-the-cli` 或 `before-the-read` 若有獨立 SQL 交易刪除基準訂單的 `transaction_authority` 與 `core.transactions`（保留來源／raw／lineage），第六版仍印出 `JUDGED`、執行 raw load、重新插入原 UUID 並重設雙時鐘、寫入核准並結清原 run，直到第 6 節才報 `order_clocks_changed=1`（基準訂單雙時鐘遭外部修改但未改金額／狀態／權屬時亦會放行）；若基準不存在的新訂單在 `FOR SHARE` 前遭同鍵併發新增，第六版也會先呼叫 `upsert` 才由 `after_rows != before_rows` 發現。第七版 `887515ea96` 將 `state.clocks` 傳入 `judged_read`，在呼叫 `store._upsert_transaction` 之前完成上述 2×2 基準身分與雙時鐘核對，並於每個分割提交後更新 `known_clocks`。

拒絕時 CLI 已登記這次 run，因此會多一筆 `FAILED`、沒有載入任何資料的紀錄。它不需要核准，原因排除後，用同一串 `RECOVER_RUN_ID` 重跑就會一併結清。

核准欄位、`RUNNING` 滿 24 小時、`store.py`、結清 view、workflow、計畫與訂單清單都沒有改。

## 3. 結果

執行於 2026-12-27 至 2026-12-29，各程序的收據見第 9 節。Python 3.12；每個案例各用一個獨立的臨時 PostgreSQL 資料庫（`pgserver`）、記憶體版替代 Mongo，以及真正的 backfill CLI、store 與 view。

| 執行 | 測試檔 | 收集 | 通過 | 失敗 | 略過 |
|---|---|---:|---:|---:|---:|
| **第七版 `887515ea96` + 正式 `origin/dev` `9ab4911380`（含 #2211 `aefb03a7db`）**，全部測試 | `test_seed_dev_orders_reread.py` | 157 | 157 | 0 | 0 |
| 同上 | `test_order_run_settlement.py` | 15 | 15 | 0 | 0 |
| **反例：第六版 driver `448d9e2cd8`**，新增基準刪除／雙時鐘／`FOR SHARE` 前併發新增 10 例 | `test_seed_dev_orders_reread.py` | 10 | 0 | 10 | 0 |
| 第六版 `448d9e2cd8` + 正式 `origin/dev` `d00527660d`（含 #2211 `aefb03a7db`），全部測試 | 兩檔合計 | 162 | 162 | 0 | 0 |
| 第六版 `448d9e2cd8` + PR #2211 候選 `0301ce7375`（合併前），全部測試 | 兩檔合計 | 162 | 162 | 0 | 0 |
| **相容性檢查：pre-#2211 `origin/dev` `f8d24e0a92` `store.py`** | `test_seed_dev_orders_reread.py` | 1 | 1 | 0 | 0 |
| **反例：第五版 driver `116f4115c5`**，新增隔離判準／邊界／靜態檢查 | `test_seed_dev_orders_reread.py` | 13 | 2 | 11 | 0 |
| **反例：`116f4115c5` + 僅補前置 `RUN_COLUMNS`**，來源讀畢後隔離 4 例 | `test_seed_dev_orders_reread.py` | 4 | 0 | 4 | 0 |
| **更早反例：第四版 driver `f15ab2b4f2`**，同鍵併發新增測試（第五版送審時執行） | `test_seed_dev_orders_reread.py` | 3 | 1 | 2 | 0 |

- 第六版反例（exit 1，10 項全敗，2026-12-29T06:08:13Z–06:18:56Z，390.95s）：4 項基準刪除（`projected-by-a-cut-off-run`、`loaded-earlier` × `before-the-cli`、`before-the-read`）與 4 項基準雙時鐘異動均印出 `JUDGED step 4 recovery` 並進入 `ODP_BACKFILL_RECEIPT`；2 項 `FOR SHARE` 前同鍵併發新增未先拒絕為 `concurrent insert`，而是呼叫 `upsert` 後才以 `this read would change 1 stored orders, nothing loaded`（`order_clocks_changed: 0`）拒絕。第七版 10 項全數通過（單獨驗證 599.95s 與全套 172/172 皆 exit 0）。
- **既有正式驗證收據稽核（綁定舊文件提交 `98675f23670aa54bd310bed1c17a70e8cea9239b`，禁止移用至新文件提交）**：`0ebbb89a79041ef6`（`env OPERATION=offline python3 .github/scripts/seed_dev_orders_reread_driver.py`，exit 0，0.619s，`RESULT: OK (offline; 58 steps, 145 listed orders)`）與 `d7b1fd3287dfd766`（`env -u INTAKE_TEST_DATABASE_URL .venv/bin/python -m pytest -rs tests/integration/test_seed_dev_orders_reread.py tests/integration/test_order_run_settlement.py`，exit 0，2603.933s，`172 passed in 2479.46s`）。本輪同步 `origin/dev` `68d7134da1fe` 與更新兩份 README 後產生的新文件提交 SHA，另依正式入口 `task_verification.py run` 補跑並綁定新收據。
- 離線檢查 `OPERATION=offline` 通過：58 個步驟、145 筆訂單，exit 0（2026-12-29T05:54:58Z–05:55:00Z 於第七版 + `origin/dev` `9ab4911380` 疊加目錄執行）。
- `ruff check` 兩個工具檔通過（`All checks passed!`）。

- 第五版反例（exit 1，13 項中 11 失敗、2 通過）：4 項規劃前僅有隔離的 `FAILED`、4 項來源讀畢後才出現隔離的 `FAILED`、2 項空失敗邊界（`valid_loaded=1` 與 `finished_at IS NULL`）與 1 項重複 `INSERT INTO core.transactions` 靜態檢查皆如預期失敗；2 項 `listed_run_quarantined_after_source_read` 因既有 `cut` 已帶 lineage、當時已進入 `judged_read` 而通過。
- `116f4115c5` + 僅補前置 `RUN_COLUMNS` 反例（exit 1，4 項全敗）：4 項來源讀畢後才出現隔離的空 `FAILED` 仍通過前置檢查並印出 `JUDGED` 或直接開始載入。第六版以 `project_and_lock` 讀畢後重檢窗口 run 擋下，全部通過。
- pre-#2211 `origin/dev` `f8d24e0a9214f45ead7804f15b75fef52acf5240` `store.py` 相容性檢查（exit 0，1/1 通過）：未回傳布林單例（`None`）時在 raw load 前 fail-closed 回復且不留任何列。
- 第四版反例中有 2 項判定期間同鍵併發新增測試失敗（`committed-after-for-share` 與 `uncommitted-before-for-share`），兩者都出現 `assert (0 == 1)`：第四版印出 `JUDGED step 4 recovery`、執行 raw load、覆蓋外部 SQL 新增的列與雙時鐘，寫入兩筆核准並完成結清，第 6 節 `order_clocks_changed` 為 `0`；第 3 項 `after-the-read` 通過（因無判定前競態時 `upsert` 已先寫入新列）。第五版 3 項全部通過，證明缺列併發新增在 raw load 前拒絕且正常新訂單持有唯一鍵寫鎖橫跨 raw load 至提交。
- 第三版的反例（8 項併發與回復測試中 3 項失敗）於第四版送審時執行，本次沒有重跑，清單見第 9 節；相同的情況已包含在上表第五版的全部測試中，全部通過。
- 第二版的反例（11 項，針對快照相同但既有投影／權威不同或新訂單隔離）於第三版送審時執行，本次沒有重跑，清單見第 9 節；相同的情況已包含在上表第五版的全部測試中，全部通過。
- 第一版的反例（6 項）於第二版送審時執行，本次沒有重跑，清單見第 9 節；相同的情況已包含在上表第五版的全部測試中，全部通過。
- 更早的反例（修正前的 driver `2a4a388bb4`，步驟 58 相關的 26 項全部失敗，訊息為 `takes a 2-day window and this step allows 1`）於 2026-12-26 執行，本次沒有重跑；清單見第 9 節。
- 離線檢查 `OPERATION=offline` 通過：58 個步驟、145 筆訂單，exit 0（2026-12-27T16:10Z 於正式 `origin/dev` `d00527660d` 疊加目錄重跑）。
- `ruff check` 兩個工具檔通過（同上重跑）。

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
| 規劃前即為 `processed_count=0`、無 lineage、僅有隔離紀錄／計數的 `FAILED`（原來源訂單金額已變；明列與漏列）：載入前拒絕，raw、雙時鐘、核准、原 run 不變 | `test_quarantined_only_failed_run_before_planning_refuses_before_any_load`（4 項） |
| 來源讀畢後才出現隔離紀錄／計數的初始空 `FAILED`（一般單獨漏列 + 訂單金額已變、與其他中斷 run 併列時漏列；另測明列且原訂單金額已變）：載入前拒絕，raw、雙時鐘、核准、原 run 不變 | `test_quarantined_only_failed_run_appearing_after_source_read_refuses_before_any_load`（4 項）、`test_listed_run_quarantined_after_source_read_with_changed_order_refuses_before_any_load`（2 項） |
| `EMPTY_FAILURE_SQL` 邊界（`valid_loaded=1`、`finished_at IS NULL`）與 `model_ready_views.sql` 一致：漏列即在寫入前拒絕 | `test_empty_failed_run_boundary_matches_settlement_view`（2 項） |
| 未提交同鍵搶寫對方回滾後可正常完成復原；不同鍵併發新增不衝突且保留對方列與雙時鐘 | `test_an_uncommitted_concurrent_insert_that_rolls_back_allows_recovery`、`test_a_concurrent_insert_of_a_different_order_during_judgment_succeeds` |
| 共用 `store._upsert_transaction` 缺結果或回傳非布林單例（`None`/`1`/`"yes"`）：fail-closed 拒絕且在 raw load 前回復 | `test_a_missing_upsert_insert_result_refuses_and_rolls_back_before_any_load`（3 項） |
| 靜態守衛：driver 不得複製 `INSERT INTO core.transactions` | `test_driver_does_not_duplicate_transaction_insert_sql` |
| 基準訂單於 `before-the-cli`／`before-the-read` 被刪除（`transaction_authority` + `core.transactions`，保留來源／raw／lineage；中斷 run 投影的訂單與更早載入的訂單各測 2 時點，且新訂單排在前面）：在呼叫 `store._upsert_transaction` 與 raw load 前拒絕（無 `JUDGED`、無重建、新訂單回復、雙時鐘/原 run/核准不變、`order_clocks_changed=1`）；還原列後可復原 | `test_a_baseline_order_deleted_before_projection_is_refused_before_any_load`（4 項） |
| 基準訂單雙時鐘於 `before-the-cli`／`before-the-read` 被修改（未改金額／狀態／權屬；兩來源 × 兩時點）：在 `store._upsert_transaction` 與 raw load 前拒絕（無 `JUDGED`、無載入、原 run 未結清）；還原雙時鐘後可復原 | `test_a_baseline_order_clock_changed_before_projection_is_refused_before_any_load`（4 項） |
| 基準不存在的新訂單於 `before-the-cli`／`before-the-read`（`FOR SHARE` 之前）遭獨立 SQL 交易併發新增：立即以 `concurrent insert` 在呼叫 `upsert` 與 raw load 前拒絕，保留外部列與雙時鐘，無 lineage／authority／raw／新核准；移除外部列後可正常復原 | `test_a_concurrent_sql_insert_before_for_share_is_refused_before_any_load`（2 項） |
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
git fetch origin dev 68d7134da1fe19ac276bfa779bb952782c6ebe5d 9ab491138016adf2f9955367b776864dbd9f28bb 979e616bbd47196a157265a62df476d5f14972f2 fix/seed-dev-orders-reread-daily-recovery-261227
git worktree add --detach --no-checkout /tmp/day-recovery-check 887515ea969e40ca783013206d67f0d584d56f78 && cd /tmp/day-recovery-check
git sparse-checkout init --no-cone
git sparse-checkout set '/*' '!**/tests/sources' '!**/tests/sources/**' '!**/test_listing_production_asset.py*' '!**/*\\*' '!**/*\\*/**'
git checkout --detach 887515ea969e40ca783013206d67f0d584d56f78
git diff --stat 2a4a388bb41fd2c2cdaa8020bb5bb7bcb0addb1b HEAD   # 只有兩個檔案
git checkout 68d7134da1fe19ac276bfa779bb952782c6ebe5d -- apps modules shared packages pipelines services models product_ops solver \
  infra/vendor pyproject.toml uv.lock tests/conftest.py tests/integration/test_order_run_settlement.py \
  docs/evidence/runtime/ODP-DEV-ORDER-RUN-SETTLEMENT-261223 \
  ':(exclude,glob)**/tests/sources/**' ':(exclude,glob)**/test_listing_production_asset.py*'   # 受保護內容不取出；68d7134da1fe 為目前同步的 origin/dev（store.py、model_ready_views.sql 與 test_order_run_settlement.py 同 9ab4911380 / d00527660d / 979e616bbd）
UV_PYTHON=3.12 uv sync --frozen
OPERATION=offline python3 .github/scripts/seed_dev_orders_reread_driver.py
env -u INTAKE_TEST_DATABASE_URL .venv/bin/python -m pytest -rs \
  tests/integration/test_seed_dev_orders_reread.py tests/integration/test_order_run_settlement.py
# 反例：同一份測試，換回第六版的 driver（預期 10 項全敗）
git show 448d9e2cd8771cae7c01e960864c12343757c9fd:.github/scripts/seed_dev_orders_reread_driver.py > .github/scripts/seed_dev_orders_reread_driver.py
env -u INTAKE_TEST_DATABASE_URL .venv/bin/python -m pytest -rs tests/integration/test_seed_dev_orders_reread.py \
  -k "baseline_order_deleted_before_projection or baseline_order_clock_changed_before_projection or concurrent_sql_insert_before_for_share"
git checkout HEAD -- .github/scripts/seed_dev_orders_reread_driver.py
# 反例：同一份測試，換回第五版的 driver（預期 13 項中 11 項失敗）
git show 116f4115c5b19b30efc781661bea12978dd33703:.github/scripts/seed_dev_orders_reread_driver.py > .github/scripts/seed_dev_orders_reread_driver.py
env -u INTAKE_TEST_DATABASE_URL .venv/bin/python -m pytest -rs tests/integration/test_seed_dev_orders_reread.py \
  -k "quarantined_only_failed_run or listed_run_quarantined_after_source_read or empty_failed_run_boundary or driver_does_not_duplicate"
git checkout HEAD -- .github/scripts/seed_dev_orders_reread_driver.py
# 更早的反例：第四版的 driver（預期 3 項中 2 項判定期間併發新增測試失敗）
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

1. **PR #2211 已合併、第七版工具已對正式 `dev` 基準複驗**：PR #2211 的 `0301ce737571c0cfedce6a58dc40e6db69d67863` 已合併為 `aefb03a7db9f33cea007ed48283d32db4a1fbdd9`，包含於 `origin/dev` `d00527660d`、`9ab4911380`、`979e616bbd` 與目前同步的 `68d7134da1fe19ac276bfa779bb952782c6ebe5d`（`apps/data_platform/store.py`、`product_ops/modeling/sql/model_ready_views.sql` 與 `tests/integration/test_order_run_settlement.py` 完全相同，零差異）。第七版工具提交 `887515ea969e40ca783013206d67f0d584d56f78`（遠端 SHA 相同）疊加 `9ab4911380` 後，offline、全部 172 項整合測試與 `ruff` 都通過，第六版反例 10/10 如預期失敗（第 3、9 節）。本輪以新文件提交 SHA 對 `68d7134da1fe` + `887515ea96` 補齊正式 `task_verification.py` 收據後，交獨立審查者 Pi 檢驗兩份提交（工具 `887515ea96` 與本文件 PR #2195 的新 head）。
2. **Ops 開立並合併工具 PR**。合併只觸發離線檢查，不連線。開立前再讀回一次遠端 SHA：

   ```bash
   gh pr create --repo alfloop-dev/odayplus --draft --base seed-dev-data-backfill \
     --head fix/seed-dev-orders-reread-daily-recovery-261227 \
     --title "ODP-DEV-ORDER-DAY-RECOVERY-261227: settle a proof day with one reread" \
     --body "SIMULATED data only. Step 58: a day cut off several times is settled by one reread of that day. Uses PR #2211 store._upsert_transaction() bool result and verifies baseline identity/clocks before projection. Merging only runs the offline check. Evidence: docs/evidence/runtime/ODP-DEV-ORDER-DAY-RECOVERY-261227 on dev."
   ```
3. **實際執行進度（依 PR #2261 `2d6d9a8c095a279baf363aeac678b9c601d1996f` 的 `execution-receipts.md` 與 `run-receipts.json`，截至 2026-12-27T23:23Z 當時）**：步驟 1 至 57 已完成，歷史里程碑與後續批次如下：
   - 步驟 25–32：[52075386737](https://github.com/alfloop-dev/odayplus/actions/runs/52075386737)（gate `161019485710`，run `161021767671`，2026-12-27T07:39:05Z–09:52:35Z）完成，未結清 68→60。
   - 步驟 33：[52149214353](https://github.com/alfloop-dev/odayplus/actions/runs/52149214353) attempt 1（job `161256211264`，2026-12-27T18:02:51Z–18:37:27Z），1,363 筆，`9903ec60` 已結清，未結清 60→59。
   - 步驟 34–52：[52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359) attempt 1（job `161272940447`，2026-12-27T18:45:05Z–21:43:34Z），19 步／5,915 筆，未結清 59→40（**批次偏離**：合併原預告 34–42 與 43–52，未記同意者與理由）。
   - 步驟 53：[52176440821](https://github.com/alfloop-dev/odayplus/actions/runs/52176440821) attempt 1（job `161343809724`，2026-12-27T21:48:51Z–21:59:59Z），335 筆，`a6a6ee0e` 已結清，未結清 40→39。
   - 步驟 54：[52178005892](https://github.com/alfloop-dev/odayplus/actions/runs/52178005892) attempt 1（job `161348754726`，2026-12-27T22:02:09Z–22:10:38Z），293 筆，`4d1e4c36` 已結清，未結清 39→38。
   - 步驟 55–57：[52179488284](https://github.com/alfloop-dev/odayplus/actions/runs/52179488284) attempt 1（job `161353473242`，2026-12-27T22:14:04Z–23:19:04Z），3 步／2,216 筆，未結清 38→37→12→0。上述 25 步的 SECTION6 diff 五項全為 0。
   - 最終唯讀 `check`：[52187437923](https://github.com/alfloop-dev/odayplus/actions/runs/52187437923) attempt 1（job `161379303196`，2026-12-27T23:22:38Z–23:23:46Z），回報 `RESULT: OK (read-only; source orders complete)`、`complete: 1-57`、`next_step=58`、**未結清 0 筆**、145 筆來源訂單 `missing=0`／`different_content=0`、`order_clocks` 34,451 筆雜湊維持 `f7830e0b7eb09e5f38973ab53579382cc3d7c12968fc2c14849f584378d94984`、5 筆核准結清均在且未撤回，`unsettled_not_in_plan=[]`、`planned_but_not_recorded=[]`。
   - **限制與未驗收項**：**禁止重送既有步驟 1 至 57**。以上為 **2026-12-27T23:23Z 當時**的唯讀讀回，之後的每日餵送尚未再以 `check` 讀回，不代表資料庫即時狀態。另卡 `ODP-DEV-ORDER-RUN-EXECUTION-261227`（#2261）所載的批次偏離（步驟 34–52 合併）、停止標籤（`seed-dev-orders-reread-stop` 不存在且無重建證據）及操作者證據仍未驗收。步驟 58 尚未執行；執行前須待 Ops 合入已獨審的工具 `887515ea96` 至 `seed-dev-data-backfill`、先執行唯讀 `check` 確認現況，並取得另行核准的原授權。本卡不執行任何訂單寫入。
4. **步驟 58** 須在新版工具由 Ops 合併後執行（`dev` 已含 PR #2211）。目前已合併的 `a3a30d6013` 在同一天被切斷兩次時會停住；只切斷一次時可以復原，但沒有投影前的判定：既有訂單若會改變，會先改變時間，之後才停止。新版工具若搭配未含 PR #2211 的 `dev` 程式，會在寫入新訂單時因缺少回傳結果而 fail-closed 回復。
5. **PR #2195 基底前進與 CI**：本輪已將最新 `origin/dev` `68d7134da1fe19ac276bfa779bb952782c6ebe5d` 無衝突併入 `task/ODP-DEV-ORDER-DAY-RECOVERY-261227`，新 head 會重跑 CI 並綁定全新的 `task_verification.py` 正式驗證收據（不移用 `98675f23670aa54bd310bed1c17a70e8cea9239b` 的 `0ebbb89a79041ef6` 與 `d7b1fd3287dfd766`）。
6. 每次 `reread` 都要有適用的核准。復原也是核准結清，理由要涵蓋列出的每一筆 run。

## 7. 限制

- 投影前的判定與單一受保護交易用於所有步驟 58（`daily_proof`，含一般與復原）。步驟 1 至 57 沿用原行為（每筆訂單各自提交）：既有訂單若會改變，要到寫入後才由第 6 節差異發現並停止。
- **依賴 PR #2211**：新版工具 `887515ea96` 需要 `dev` 程式包含 `ODP-ORDER-CANONICAL-INSERT-RESULT-261227`（`store._upsert_transaction(...) -> bool`）；`origin/dev` 自 `aefb03a7db` 起已包含。若載入較舊 `dev` 程式（回傳 `None`），寫入新訂單時會在 raw load 前 fail-closed 回復並拒絕。
- **新版工具尚未由 Ops 合併**：在 `seed-dev-data-backfill` 合併前，實際可執行的仍是 `a3a30d6013`，步驟 58 受操作手冊第 5 節停止方法第 5 點限制。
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
# 歷史正式驗證收據（綁定舊文件提交 98675f23670aa54bd310bed1c17a70e8cea9239b，不移用至新 head）：
receipt-0ebbb89a79041ef6 (head=98675f23670a, offline) exit=0 start=2026-12-29T06:44:04Z end=2026-12-29T06:44:05Z duration=0.619s RESULT: OK (offline; 58 steps, 145 listed orders)
receipt-d7b1fd3287dfd766 (head=98675f23670a, pytest both files) exit=0 start=2026-12-29T06:44:05Z end=2026-12-29T07:27:29Z duration=2603.933s 172 passed in 2479.46s
v7-dev-9ab4911380-full (887515ea96 + origin/dev 9ab4911380 incl. #2211 aefb03a7db) exit=0 start=2026-12-29T06:19:07Z end=2026-12-29T06:41:04Z tests=172 failures=0 skipped=0 (test_seed_dev_orders_reread=157, test_order_run_settlement=15; -n 4 --dist worksteal; 1195.92s)
v7-dev-9ab4911380-targeted-new10 exit=0 start=2026-12-29T05:55:00Z end=2026-12-29T06:08:00Z tests=10 failures=0 skipped=0 (599.95s)
v7-dev-9ab4911380-offline exit=0 start=2026-12-29T05:54:58Z end=2026-12-29T05:55:00Z RESULT: OK (offline; 58 steps, 145 listed orders)
v7-ruff exit=0 All checks passed!
v6-counterexample (448d9e2cd8) exit=1 start=2026-12-29T06:08:13Z end=2026-12-29T06:18:56Z tests=10 failures=10 skipped=0 (390.95s)
v6-dev-d00527660d-full (448d9e2cd8 + origin/dev d00527660d incl. #2211 aefb03a7db) exit=0 start=2026-12-27T16:10:18Z end=2026-12-27T16:23:40Z tests=162 failures=0 skipped=0 (test_seed_dev_orders_reread=147, test_order_run_settlement=15; -n 4)
v6-dev-d00527660d-offline exit=0 RESULT: OK (offline; 58 steps, 145 listed orders)
v6-pr2211-full (448d9e2cd8 + #2211 0301ce7375) exit=0 start=2026-12-27T08:41:26Z end=2026-12-27T08:47:52Z tests=162 failures=0 skipped=0 (test_seed_dev_orders_reread=147, test_order_run_settlement=15)
v6-pre2211-compat (448d9e2cd8 + f8d24e0a92 store.py) exit=0 start=2026-12-27T08:47:57Z end=2026-12-27T08:48:20Z tests=1 failures=0 skipped=0
v5-precheck-only-counterexample (116f4115 + RUN_COLUMNS-only) exit=1 start=2026-12-27T08:37:43Z end=2026-12-27T08:41:22Z tests=4 failures=4 skipped=0
v5-counterexample (116f4115c5) exit=1 start=2026-12-27T08:35:16Z end=2026-12-27T08:37:37Z tests=13 failures=11 skipped=0
v5-full (116f4115c5) exit=0 start=2026-12-27T06:13:34Z end=2026-12-27T06:29:11Z tests=139 failures=0 skipped=0
v4-counterexample exit=1 start=2026-12-27T06:11:00Z end=2026-12-27T06:13:00Z tests=3 failures=2 skipped=0
v4-full (f15ab2b4f2) exit=0 start=2026-12-27T04:07:37Z end=2026-12-27T04:37:59Z tests=136 failures=0 skipped=0
v3-counterexample exit=1 start=2026-12-27T04:02:37Z end=2026-12-27T04:07:26Z tests=8 failures=3 skipped=0
v3-final (d2e77272c0) exit=0 start=2026-12-27T02:10:18Z end=2026-12-27T02:35:50Z tests=128 failures=0 skipped=0
before-loaded-earlier (56a871f213) exit=1 start=2026-12-27T02:05:19Z end=2026-12-27T02:07:25Z tests=6 failures=6 skipped=0
before-cut-off-run (56a871f213) exit=1 start=2026-12-27T02:13:32Z end=2026-12-27T02:15:15Z tests=5 failures=5 skipped=0
```

<details><summary>反例，第六版 driver <code>448d9e2cd8</code>：10 項新增測試（10 失敗）</summary>

```text
FAILED test_seed_dev_orders_reread.py::test_a_baseline_order_deleted_before_projection_is_refused_before_any_load[loaded-earlier-before-the-cli] -- printed JUDGED step 4 recovery and entered ODP_BACKFILL_RECEIPT
FAILED test_seed_dev_orders_reread.py::test_a_baseline_order_deleted_before_projection_is_refused_before_any_load[loaded-earlier-before-the-read] -- printed JUDGED step 4 recovery and entered ODP_BACKFILL_RECEIPT
FAILED test_seed_dev_orders_reread.py::test_a_baseline_order_deleted_before_projection_is_refused_before_any_load[projected-by-a-cut-off-run-before-the-cli] -- printed JUDGED step 4 recovery and entered ODP_BACKFILL_RECEIPT
FAILED test_seed_dev_orders_reread.py::test_a_baseline_order_deleted_before_projection_is_refused_before_any_load[projected-by-a-cut-off-run-before-the-read] -- printed JUDGED step 4 recovery and entered ODP_BACKFILL_RECEIPT
FAILED test_seed_dev_orders_reread.py::test_a_baseline_order_clock_changed_before_projection_is_refused_before_any_load[loaded-earlier-before-the-cli] -- printed JUDGED step 4 recovery and entered ODP_BACKFILL_RECEIPT
FAILED test_seed_dev_orders_reread.py::test_a_baseline_order_clock_changed_before_projection_is_refused_before_any_load[loaded-earlier-before-the-read] -- printed JUDGED step 4 recovery and entered ODP_BACKFILL_RECEIPT
FAILED test_seed_dev_orders_reread.py::test_a_baseline_order_clock_changed_before_projection_is_refused_before_any_load[projected-by-a-cut-off-run-before-the-cli] -- printed JUDGED step 4 recovery and entered ODP_BACKFILL_RECEIPT
FAILED test_seed_dev_orders_reread.py::test_a_baseline_order_clock_changed_before_projection_is_refused_before_any_load[projected-by-a-cut-off-run-before-the-read] -- printed JUDGED step 4 recovery and entered ODP_BACKFILL_RECEIPT
FAILED test_seed_dev_orders_reread.py::test_a_concurrent_sql_insert_before_for_share_is_refused_before_any_load[before-the-cli] -- called upsert and failed with "this read would change 1 stored orders, nothing loaded" (order_clocks_changed: 0) instead of refusing as concurrent insert
FAILED test_seed_dev_orders_reread.py::test_a_concurrent_sql_insert_before_for_share_is_refused_before_any_load[before-the-read] -- called upsert and failed with "this read would change 1 stored orders, nothing loaded" (order_clocks_changed: 0) instead of refusing as concurrent insert
```

</details>

<details><summary>第七版 <code>887515ea96</code> + <code>origin/dev</code> <code>9ab4911380</code>：新增 10 項（其餘 162 項與第六版相同且全部通過；共 172/172 通過）</summary>

```text
PASSED test_seed_dev_orders_reread.py::test_a_baseline_order_deleted_before_projection_is_refused_before_any_load[projected-by-a-cut-off-run-before-the-cli]
PASSED test_seed_dev_orders_reread.py::test_a_baseline_order_deleted_before_projection_is_refused_before_any_load[projected-by-a-cut-off-run-before-the-read]
PASSED test_seed_dev_orders_reread.py::test_a_baseline_order_deleted_before_projection_is_refused_before_any_load[loaded-earlier-before-the-cli]
PASSED test_seed_dev_orders_reread.py::test_a_baseline_order_deleted_before_projection_is_refused_before_any_load[loaded-earlier-before-the-read]
PASSED test_seed_dev_orders_reread.py::test_a_baseline_order_clock_changed_before_projection_is_refused_before_any_load[projected-by-a-cut-off-run-before-the-cli]
PASSED test_seed_dev_orders_reread.py::test_a_baseline_order_clock_changed_before_projection_is_refused_before_any_load[projected-by-a-cut-off-run-before-the-read]
PASSED test_seed_dev_orders_reread.py::test_a_baseline_order_clock_changed_before_projection_is_refused_before_any_load[loaded-earlier-before-the-cli]
PASSED test_seed_dev_orders_reread.py::test_a_baseline_order_clock_changed_before_projection_is_refused_before_any_load[loaded-earlier-before-the-read]
PASSED test_seed_dev_orders_reread.py::test_a_concurrent_sql_insert_before_for_share_is_refused_before_any_load[before-the-cli]
PASSED test_seed_dev_orders_reread.py::test_a_concurrent_sql_insert_before_for_share_is_refused_before_any_load[before-the-read]
```

</details>

<details><summary>反例，第五版 driver <code>116f4115c5</code>：13 項新增測試（11 失敗、2 通過）</summary>

```text
FAILED test_seed_dev_orders_reread.py::test_quarantined_only_failed_run_before_planning_refuses_before_any_load[quarantined-record-omitted]
FAILED test_seed_dev_orders_reread.py::test_quarantined_only_failed_run_before_planning_refuses_before_any_load[quarantined-record-listed]
FAILED test_seed_dev_orders_reread.py::test_quarantined_only_failed_run_before_planning_refuses_before_any_load[quarantined-count-omitted]
FAILED test_seed_dev_orders_reread.py::test_quarantined_only_failed_run_before_planning_refuses_before_any_load[quarantined-count-listed]
FAILED test_seed_dev_orders_reread.py::test_quarantined_only_failed_run_appearing_after_source_read_refuses_before_any_load[quarantined-record-plain-omitted-changed-order]
FAILED test_seed_dev_orders_reread.py::test_quarantined_only_failed_run_appearing_after_source_read_refuses_before_any_load[quarantined-record-recovery-omitted-alongside-cutoff]
FAILED test_seed_dev_orders_reread.py::test_quarantined_only_failed_run_appearing_after_source_read_refuses_before_any_load[quarantined-count-plain-omitted-changed-order]
FAILED test_seed_dev_orders_reread.py::test_quarantined_only_failed_run_appearing_after_source_read_refuses_before_any_load[quarantined-count-recovery-omitted-alongside-cutoff]
FAILED test_seed_dev_orders_reread.py::test_empty_failed_run_boundary_matches_settlement_view[valid-loaded-nonzero]
FAILED test_seed_dev_orders_reread.py::test_empty_failed_run_boundary_matches_settlement_view[finished-at-null]
FAILED test_seed_dev_orders_reread.py::test_driver_does_not_duplicate_transaction_insert_sql
PASSED test_seed_dev_orders_reread.py::test_listed_run_quarantined_after_source_read_with_changed_order_refuses_before_any_load[quarantined-record]
PASSED test_seed_dev_orders_reread.py::test_listed_run_quarantined_after_source_read_with_changed_order_refuses_before_any_load[quarantined-count]
```

</details>

<details><summary>反例，<code>116f4115c5</code> + 僅補前置 <code>RUN_COLUMNS</code>：4 項來源讀畢後隔離測試（4 失敗）</summary>

```text
FAILED test_seed_dev_orders_reread.py::test_quarantined_only_failed_run_appearing_after_source_read_refuses_before_any_load[quarantined-record-plain-omitted-changed-order]
FAILED test_seed_dev_orders_reread.py::test_quarantined_only_failed_run_appearing_after_source_read_refuses_before_any_load[quarantined-record-recovery-omitted-alongside-cutoff]
FAILED test_seed_dev_orders_reread.py::test_quarantined_only_failed_run_appearing_after_source_read_refuses_before_any_load[quarantined-count-plain-omitted-changed-order]
FAILED test_seed_dev_orders_reread.py::test_quarantined_only_failed_run_appearing_after_source_read_refuses_before_any_load[quarantined-count-recovery-omitted-alongside-cutoff]
```

</details>

<details><summary>第六版 <code>448d9e2cd8</code> + PR #2211 <code>0301ce7375</code>：新增 23 項（其餘 139 項與第五版相同且全部通過；共 162/162 通過）</summary>

```text
PASSED test_seed_dev_orders_reread.py::test_quarantined_only_failed_run_before_planning_refuses_before_any_load[quarantined-record-omitted]
PASSED test_seed_dev_orders_reread.py::test_quarantined_only_failed_run_before_planning_refuses_before_any_load[quarantined-record-listed]
PASSED test_seed_dev_orders_reread.py::test_quarantined_only_failed_run_before_planning_refuses_before_any_load[quarantined-count-omitted]
PASSED test_seed_dev_orders_reread.py::test_quarantined_only_failed_run_before_planning_refuses_before_any_load[quarantined-count-listed]
PASSED test_seed_dev_orders_reread.py::test_quarantined_only_failed_run_appearing_after_source_read_refuses_before_any_load[quarantined-record-plain-omitted-changed-order]
PASSED test_seed_dev_orders_reread.py::test_quarantined_only_failed_run_appearing_after_source_read_refuses_before_any_load[quarantined-record-recovery-omitted-alongside-cutoff]
PASSED test_seed_dev_orders_reread.py::test_quarantined_only_failed_run_appearing_after_source_read_refuses_before_any_load[quarantined-count-plain-omitted-changed-order]
PASSED test_seed_dev_orders_reread.py::test_quarantined_only_failed_run_appearing_after_source_read_refuses_before_any_load[quarantined-count-recovery-omitted-alongside-cutoff]
PASSED test_seed_dev_orders_reread.py::test_listed_run_quarantined_after_source_read_with_changed_order_refuses_before_any_load[quarantined-record]
PASSED test_seed_dev_orders_reread.py::test_listed_run_quarantined_after_source_read_with_changed_order_refuses_before_any_load[quarantined-count]
PASSED test_seed_dev_orders_reread.py::test_empty_failed_run_boundary_matches_settlement_view[valid-loaded-nonzero]
PASSED test_seed_dev_orders_reread.py::test_empty_failed_run_boundary_matches_settlement_view[finished-at-null]
PASSED test_seed_dev_orders_reread.py::test_an_uncommitted_concurrent_insert_that_rolls_back_allows_recovery
PASSED test_seed_dev_orders_reread.py::test_a_concurrent_insert_of_a_different_order_during_judgment_succeeds
PASSED test_seed_dev_orders_reread.py::test_a_missing_upsert_insert_result_refuses_and_rolls_back_before_any_load[None]
PASSED test_seed_dev_orders_reread.py::test_a_missing_upsert_insert_result_refuses_and_rolls_back_before_any_load[1]
PASSED test_seed_dev_orders_reread.py::test_a_missing_upsert_insert_result_refuses_and_rolls_back_before_any_load[yes]
PASSED test_seed_dev_orders_reread.py::test_driver_does_not_duplicate_transaction_insert_sql
PASSED test_order_run_settlement.py::test_upsert_transaction_distinguishes_first_insert_replay_update_and_authority_precedence
PASSED test_order_run_settlement.py::test_two_connection_concurrent_insert_of_missing_id_returns_false_and_rolls_back[committed-after-for-share]
PASSED test_order_run_settlement.py::test_two_connection_concurrent_insert_of_missing_id_returns_false_and_rolls_back[uncommitted-before-for-share]
PASSED test_order_run_settlement.py::test_two_connection_uncommitted_racer_rollback_allows_first_insert
PASSED test_order_run_settlement.py::test_two_connection_different_id_normal_same_id_insert_and_caller_rollback
```

</details>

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
