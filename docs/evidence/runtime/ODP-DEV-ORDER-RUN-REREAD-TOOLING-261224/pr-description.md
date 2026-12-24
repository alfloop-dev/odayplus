# 草稿 PR 說明：dev 舊訂單 run 的還原與重讀工具

> 資料標示：**SIMULATED**。這是草稿文字，PR **尚未開立**，由 Supervisor 開立；工具分支已於 2026-12-24 推送，尚未合併。dev 尚未寫入，也尚未修復。
>
> - base：`seed-dev-data-backfill`
> - head：`fix/seed-dev-orders-reread-long-window-recovery-261224`，提交 `0b5efea821495d768531fd99d7827ddb1274bb2a`（接續並取代 `fix/seed-dev-orders-reread-tooling-261224` 的 `4ec4ee360f`）
> - 標題：`DEV-FIX-12E2AFB1B00D44E3: restore and reread tooling for dev orders runs`
> - 開 PR 前：再讀回一次遠端 SHA，確認仍等於上述提交。以下為 PR 內文。

---

**合併不會寫入 dev。** 合併只執行 `offline-check`，核對計畫與訂單清單的雜湊。資料全部為 SIMULATED。

## 新增

- `.github/workflows/seed-dev-orders-reread.yml`
- `.github/scripts/seed_dev_orders_reread_driver.py`
- `tests/integration/test_seed_dev_orders_reread.py`

不修改任何既有檔案。

## 用途

- `check`：只讀，列出缺少的訂單、計畫進度與各項核對。
- `restore`：還原 `d665b471` 寫入後從來源刪除的 145 筆模擬訂單。名單、商家或任一筆雜湊不符，整批不寫。
- `reread`：依已審查的 57 步計畫重讀與核准結清，再補每日證明（步驟 58）。任何一步失敗就停止，可續跑。
- 步驟 33 的重讀被切斷後可復原：先用 32 天視窗結清中斷的重讀，再用原本的 31 天視窗同列結清原 run 與中斷的重讀。中斷的重讀是 `RECONCILIATION_FAILED` 時只做第二段。需要含 #2109（`1ac2940012`）的 `dev` 程式，不支援時在連線前失敗。

重讀與結清只呼叫 `dev` 既有的 `product_ops.data_platform.backfill`；是否結清只讀 `model_ready.order_run_settlements`。

## 為何合併不會寫入 dev

- push 只會執行 `offline-check`。這個 job 沒有 dev environment、沒有密鑰、不登入 GCP，也不連線資料庫或 Mongo。
- `gate` 與 `run` 只在從 `seed-dev-data-backfill` 手動觸發時執行。
- 其他由 push 觸發的 seed-dev workflow，路徑都不包含這 3 個檔案，所以不會被連帶觸發。
- 寫入必須另外手動觸發，並輸入與範圍相符的確認字串及五項核准資訊。缺一就在連線前失敗。
- 前三點由 `test_merging_registers_the_workflow_without_reaching_dev` 檢查，核准資訊由 `test_writes_are_refused_before_any_access_without_explicit_approval` 檢查。

## 註冊與手動觸發

`main` 沒有這個 workflow。註冊方式是合併後由 push 執行一次 `offline-check`，再用 CLI 指定分支觸發：

```bash
gh workflow run seed-dev-orders-reread.yml --repo alfloop-dev/odayplus --ref seed-dev-data-backfill -f operation=check
```

**狀態：預期可行，這個 workflow 本身尚未實測。** 查證於 2026-12-24：

| 來源 | 內容 |
|---|---|
| GitHub 文件 [events-that-trigger-workflows](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_dispatch) | 執行過至少一次後，可用 API 或 CLI 對任何分支觸發 |
| GitHub 文件 [manually-run-a-workflow](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/manually-run-a-workflow) | 寫明 workflow 必須在預設分支，**與上一項不一致** |
| 本 repo 先例 `seed-dev-store-opening` | `main` 同樣沒有它。push 50615001191 後，手動觸發 50615566198 成功 |
| 本 workflow | GitHub API 目前回 404，尚未登記 |

合併後先觸發只讀的 `check` 來確認。若無法觸發就停止並回報，不要改用 push 執行寫入。

## 與每日餵送

與每日餵送共用 `seed-dev-orders-daily` group，不會同時執行。每次觸發只有一個寫入 job，並先在組外確認沒有其他載入，避免擠掉等待中的餵送。餵送到點時，工具在目前步驟後讓出。

## 測試與限制

- 33 項工具測試與 10 項結清回歸在本機通過，0 失敗、0 略過。逐項輸出與修正前對照見 `dev` 分支的 `docs/evidence/runtime/ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224/local-verification.md`。
- **以下中斷無法用工具復原**（既有限制，本次未改）。遇到時停止，不要重試，見操作手冊第 5 節停止方法第 5 點：
  - 步驟 53 被切斷。請單獨執行，開始後不要取消。
  - 步驟 22、24、54 的重讀以 `RECONCILIATION_FAILED` 中斷。
  - 一般重讀步驟有兩筆以上中斷，且其中有 `RECONCILIATION_FAILED`。
  - 步驟 58 同一個營業日被切斷兩次。
- base 為 `seed-dev-data-backfill` 的 PR 不會執行 CI，所以這組測試沒有 GitHub 結果。
- 執行時會取用當下最新的 `dev` 程式。計畫與訂單清單有固定雜湊，`dev` 程式沒有固定版本。
- 尚未在 GitHub runner、Atlas 或 Cloud SQL 執行。

## 合併後

操作手冊在 `dev` 分支：`docs/evidence/runtime/ODP-DEV-ORDER-RUN-SETTLEMENT-261223/README.md` 第 4 至 8 節。寫入需蔡尚志或 Ops 另行核准。要移除工具就 revert 本 PR，同樣不會寫入 dev。

🤖 Generated with [Claude Code](https://claude.com/claude-code)
