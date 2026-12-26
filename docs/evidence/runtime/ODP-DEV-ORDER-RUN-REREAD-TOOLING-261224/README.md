# dev 舊訂單 run 的來源還原與分批重讀工具：證據

> 資料標示：**SIMULATED**。
> 狀態：**只交付程式與手冊**。未連線 dev 資料庫或 Mongo，未觸發任何 workflow，未寫入 dev。dev 尚未修復。

操作方式、停止方法與每日餵送安排在手冊：[ODP-DEV-ORDER-RUN-SETTLEMENT-261223](../ODP-DEV-ORDER-RUN-SETTLEMENT-261223/README.md) 第 4 至 8 節。

## 1. 交付內容

| 項目 | 位置 |
|---|---|
| 工具（workflow、driver、測試，共 3 個新檔） | 分支 `fix/seed-dev-orders-reread-tooling-261224`，base 為 `seed-dev-data-backfill` 的 `9a726855a2` |
| **須審查的確切 head** | `4ec4ee360f6b8495b7b0895d02a28da5ff1b4ec7`（前一版 `68185e6655` 已被退審，見第 6 節） |
| 草稿 PR 說明 | [pr-description.md](pr-description.md) |

工具分支**已推送**：2026-12-24T18:39:28Z 以 `git ls-remote` 讀回的 SHA 等於上表的 head。推送沒有啟動任何 Actions（該分支的 run 是 0）。PR 尚未開立，由協調者另開草稿 PR。[local-verification.md](local-verification.md) 是前一版 `68185e6655` 在推送前的紀錄，內容未更動。

工具分支不修改任何既有檔案。兩個工具做成同一個 workflow 的 `restore` 與 `reread`，共用核准檢查、互斥檢查與第 6 節核對。

協調者開草稿 PR：

```bash
sed '1,/^---$/d' docs/evidence/runtime/ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224/pr-description.md | gh pr create --repo alfloop-dev/odayplus --draft --base seed-dev-data-backfill \
  --head fix/seed-dev-orders-reread-tooling-261224 \
  --title "ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224: restore and reread tooling for dev orders runs" \
  --body-file -
```

## 2. 開工時重新核對

| 項目 | 結果 |
|---|---|
| #2058 | 已於 2026-12-23 併入 `dev`（`329e9c1558`） |
| #2067 | 已於 2026-12-24 併入 `seed-dev-data-backfill`；首跑 51474367526 成功，使用 `dev` 的 `f0c16f8241`，寫入 36 筆，未續用舊 checkpoint |
| 舊格式 run | 最後一筆是 `2026-12-22__2026-12-23`，步驟 57 已涵蓋。未結清 92 筆仍是由 Actions 紀錄推算 |
| 145 筆為何消失 | `seed-dev-sitescore-tenant` 會刪除 2026-03-10 起、產生器不再產生的 SITESCORE 訂單（48317366724 刪了 37,180 筆），日期相符。再執行會再刪一次，已寫入手冊 |

## 3. 合併為何不寫入 dev

- 合併只觸發 `offline-check`：無 dev environment、無密鑰、不連線。測試確認沒有其他 seed-dev workflow 的 push 路徑包含這 3 個檔案。
- 寫入需要另一次手動觸發，加上與步驟範圍相符的確認字串，以及五項核准資訊。
- 註冊方式：GitHub 文件（`events-that-trigger-workflows`、`workflow_dispatch`）說明，執行過一次後可用 API 或 CLI 對任何分支觸發。本 repo 已有先例，見手冊第 5 節。
- concurrency：GitHub 文件說明同組只保留一個等待中的 run，較新的會取消較舊的。因此寫入 job 只有一個，並在組外先檢查；檢查未過時不使用該組名稱。

## 4. 本機驗證

環境：第 1 節的 head 加上 `dev` `95fca5528a` 的程式，組法與 workflow 相同。

**自動測試**，使用隔離 PostgreSQL、真正的 CLI／store／view 與記憶體版 Mongo（2026-12-24T18:34:36Z 至 18:44:10Z，分 3 個程序並行，全部 exit 0，案例數與收集清單相符）：

| 測試檔 | 通過 | 失敗 | 錯誤 | 略過 |
|---|---:|---:|---:|---:|
| `test_seed_dev_orders_reread.py` | 25 | 0 | 0 | 0 |
| `test_order_run_settlement.py` | 6 | 0 | 0 | 0 |

離線檢查 `OPERATION=offline` 也通過：58 個步驟、145 筆訂單。

| 要求 | 測試（`tests/integration/test_seed_dev_orders_reread.py`） |
|---|---|
| 還原：正常、重複執行 | `test_restore_inserts_exactly_the_deleted_orders_once` |
| 還原：名單不符、雜湊不符、其他商家、來源內容不同 | `test_restore_writes_nothing_when_any_precondition_differs` |
| 重讀：依序、續跑、略過已完成、台北營業日 | `test_plan_runs_in_order_resumes_and_skips_completed_steps` |
| 中途失敗或取消即停止，可續跑，不洩漏密鑰 | `test_a_failed_step_stops_the_plan_and_can_be_resumed` |
| 被切斷的重讀需核准復原 | `test_a_killed_reread_needs_an_approved_recovery`、`test_a_cancelled_reread_that_projected_new_orders_needs_recovery` |
| 復原本身又被切斷、復原中途讓出、一般步驟被切斷兩次 | `test_a_recovery_that_is_killed_itself_can_be_recovered`（2 項）、`test_a_recovery_that_pauses_halfway_continues_without_recover_run_id`、`test_a_plain_step_killed_twice_can_be_recovered` |
| 31 天視窗（步驟 33）與單日證明無法復原時，寫入前拒絕 | `test_a_killed_31_day_settlement_is_refused_before_any_write`、`test_a_proof_day_killed_twice_is_refused_before_any_write` |
| 正式計畫 58 步逐步規劃復原：CLI 都接受，或明確拒絕 | `test_every_reviewed_step_plans_a_recovery_the_cli_accepts_or_refuses` |
| CLI 以 `SystemExit` 結束時仍輸出第 6 節核對 | `test_a_rejected_backfill_call_still_reports_section_6` |
| 核准資訊缺漏在任何連線前拒絕 | `test_writes_are_refused_before_any_access_without_explicit_approval` |
| 第 6 節有差異即失敗 | `test_any_section_6_difference_fails_the_step` |
| 其他載入、停止標籤、時間上限、每日餵送讓出 | `test_gate_refuses_while_any_other_order_job_is_active`、`test_other_jobs_the_stop_tag_and_the_time_budget_hold_steps_back` |
| 合併不觸發寫入 | `test_merging_registers_the_workflow_without_reaching_dev` |

**實際元件演練**（一次性，未加入分支）：MongoDB 7.0.26 replica set、PostgreSQL 16.9、真正的 dlt，使用正式計畫與 145 筆清單。訂單為自行產生的 5,738 筆。只替換了資料庫埠號與 GitHub API。

| 操作 | 結果 |
|---|---|
| `check` | 列出 145 筆缺少，與清單相符，無寫入 |
| `reread 1-21` | 21 步依序完成 |
| 未還原就執行步驟 22 | 拒絕：須先還原 |
| `restore`；再執行一次 | 以 Mongo transaction 還原 145 筆並讀回；第二次無寫入 |
| `reread 22`（5,738 筆） | 核准結清成功，重讀 208 秒 |
| 步驟 23 執行中送出 SIGINT | 7.3 秒後結束，run 記為 `FAILED`，沒有停在 `RUNNING` |
| 續跑步驟 23 | 成功 |

- 這次演練**沒有**在目前的 head 重做。最後兩列在 `68185e6655` 執行，其餘在更早的 commit；之後的修改由自動測試涵蓋。
- 所有 driver 輸出都沒有本機測試用的密碼與 token。
- GitHub 取消 job 約 10 秒後強制終止，7.3 秒接近這個時限。本機當時負載很高；若來不及記錄，依手冊的 `recover_run_id` 處理。

**計畫逐步檢查**：以 `dev-orders-runs.json` 的 315 筆 run 重播 57 步，用工具的比對規則檢查每一步。各步對象都消失，沒有新的未結清 run，92 筆降為 0。這只驗證 run 層級，不含訂單內容。

重跑測試：

```bash
git worktree add --detach /tmp/reread-check 4ec4ee360f6b8495b7b0895d02a28da5ff1b4ec7 && cd /tmp/reread-check
git checkout origin/dev -- apps modules shared packages pipelines services models product_ops solver infra/vendor pyproject.toml uv.lock \
  tests/conftest.py tests/integration/test_order_run_settlement.py docs/evidence/runtime/ODP-DEV-ORDER-RUN-SETTLEMENT-261223
UV_PYTHON=3.12 uv sync --frozen
.venv/bin/python -m pytest tests/integration/test_seed_dev_orders_reread.py
```

`seed-dev-data-backfill` 的 PR 不會執行 CI，所以這組測試沒有 GitHub 結果。

## 5. 無法在本機驗證

- GitHub 上的行為：push 登記後的手動觸發、concurrency 排隊與讓出、取消訊號送達 driver、job 時限。
- Atlas 帳號是否允許 transaction。不允許時 `restore` 會失敗，且不寫入。
- Cloud SQL Proxy 與 GCP 憑證能否維持整個 job。已知最長的 seed job 為 4 小時 37 分，所以工具以 270 分鐘為限。
- dev 的實際內容：145 筆名單、4,190 筆 lineage、5 筆 run 能否重現、view 是否已安裝、dev 資料庫負載。

## 6. 退審修正

Antigravity2 於 2026-12-24T18:20:23Z 退回 `68185e6655`。修正提交為 `4ec4ee360f`，只改 driver 與測試，workflow 未改。

| 退審項目 | 修正 |
|---|---|
| 步驟 33 復原時要求 32 天視窗，CLI 只收 31 天，但工具仍提示設定 `RECOVER_RUN_ID` | 寫入前明確拒絕，不再提示。手冊第 5 節停止方法第 4 點與第 8 節寫明這個限制 |
| 復原寫入本身被切斷後，偵測不到也無法再復原 | 會辨識加長視窗的 run，每次復原一筆，該步驟自己的對象排最後 |
| `parser.error` 引發的 `SystemExit` 會跳過寫後核對 | 一併攔截，照常輸出第 6 節並以失敗結束 |

修正時另外發現並處理三個同類問題：

- 復原的兩次重讀之間若讓出給每日餵送，續跑會被自己先前復原的 run 擋住。
- 一般步驟在同一視窗被切斷兩次會卡住；現在用加長視窗復原。
- 對帳失敗但沒有寫入 lineage 的重讀，以前不會被辨識為需要核准。

反向確認：把 driver 換回 `68185e6655`，相關的 7 項測試全部失敗；其中逐步規劃那一項是因為舊版沒有它呼叫的函式，其餘 6 項是行為不符。

**仍未解決**：步驟 33 被切斷後，在 `dev` 的 CLI 修改之前沒有復原方法。這超出本卡範圍，需另開卡。
