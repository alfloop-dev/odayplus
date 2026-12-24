# 訂單重讀工具早期提交之離線獨立審查紀錄

> 資料標示：**SIMULATED**。
> 狀態：**僅新增本審查紀錄文件**。未連線 dev 資料庫或 MongoDB、未寫入 dev、未觸發任何 GitHub workflow、未讀取任何秘密、未推送或合併任何工具分支。**dev 尚未修復**。
>
> - 本卡：`DEV-FIX-F1F9C278D63631D0`（共用問題：`orders-reread-tool-independent-review`）
> - 審查執行者（Owner）：`Antigravity2`
> - 複核者（Reviewer）：`Claude`（僅複核早期範圍 `9a726855..4ec4ee360f` 之審查紀錄；`Claude` 為 `0b5efea821` 作者，不得替自己的提交背書）
> - 原卡：`DEV-FIX-12E2AFB1B00D44E3`（保留原交付 PR #2112 與外部驗收；本卡未修改原卡及其候選）
> - 接回位置：`ODP-PRODUCTION-MODEL-REGISTRY-001` 與工具 PR（`base: seed-dev-data-backfill`）
> - 參考手冊：PR #2112（`5c23c08ffdcdbf2dd2b9a95d4a0dca462311ad4c`，已併入 `origin/dev` `2fcda441918973decc735dc10afc2b58f09e8f00`）之 `docs/evidence/runtime/ODP-DEV-ORDER-RUN-SETTLEMENT-261223/README.md` 第 4 至 8 節
> - 疊加基準：`1ac2940012129b63860e75887887815a1c7e539d`（含 PR #2109；與本卡查核時之 `origin/dev` `2fcda441918973decc735dc10afc2b58f09e8f00` 相比，`apps/data_platform`、`product_ops/data_platform` 及兩份固定雜湊清單零差異）

---

## 1. 遠端 SHA 讀回、受審範圍、逐筆提交與作者核對

### 1.1 遠端讀回（`git ls-remote origin`，查核時間 `2026-12-24T23:00:59Z`）

| 遠端分支 | 讀回完整 SHA | 備註 |
|---|---|---|
| `refs/heads/fix/seed-dev-orders-reread-tooling-261224` | `4ec4ee360f6b8495b7b0895d02a28da5ff1b4ec7` | 與 Task Brief 記載一致 |
| `refs/heads/fix/seed-dev-orders-reread-long-window-recovery-261224` | `0b5efea821495d768531fd99d7827ddb1274bb2a` | 與 Task Brief 記載一致 |
| `refs/heads/seed-dev-data-backfill` | `e1870e563a909ce010833d2a31e13945385e46a6` | 較 `9a726855a2` 多 1 筆每日 tick 提交；工具尚未併入 |
| `refs/heads/dev` | `2fcda441918973decc735dc10afc2b58f09e8f00` | 含 PR #2112（`5c23c08ffd`）與 PR #2109（`1ac2940012`） |

固定雜湊清單在 `origin/dev`（`2fcda44191`）重算結果與工具 `PINNED` 常數完全一致：

- `reread-plan.json`：`d189ed9c7fcb8311d1881ebe39d3bc9e751067692b16e60415d2e07a391a2001`
- `d665-orders-missing-from-source.json`：`c4f37e88ff5aa8943533b06e6f0904ee64c9568077089c003c297f41e2c7565f`

### 1.2 既有獨立審查紀錄查核（Task Brief 第 1 點）

查核 `PANTHEON_STATUS_ROOT`（`/home/lupin/odayplus`）之 `ai-task-archive/tasks/ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224*.json`、`ai-activity-log.jsonl` 與 GitHub PR #2070：

| 區段 | 既有紀錄 | 來源位置 |
|---|---|---|
| `9a726855..68185e6655` | `Antigravity2` 於 `2026-12-24T18:20:23Z` **退審** `68185e6655`（指出步驟 33 31 天+1=32 天上限缺陷、復原再被切斷與 `SystemExit` 略過第 6 節核對）；另 `ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224-DEV-2`（PR #2096）記錄 `68185e6655` 的 17+6 本機重跑 | `ai-task-archive/tasks/ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224.json`、`ai-activity-log.jsonl`、`ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224-DEV-2.json` |
| `68185e6655..4ec4ee360f` | `Antigravity2` 於 `2026-12-24T19:00:56Z` `pre_review`、`2026-12-24T19:07:34Z` **review_approved** `4ec4ee360f`（連同 PR #2070 `68c3e2f029`） | 同上（PR #2070 本體無 GitHub `reviews` 物件，裁決在 canonical status/archive） |
| `4ec4ee360f..0b5efea821` | `Claude2` 於 `2026-12-24T22:05:08Z` 退審（文件）、`22:23:16Z` `pre_review`、`22:39:24Z` **review_approved**（工具 `0b5efea821` + PR #2112 `5c23c08ffd`） | `ai-activity-log.jsonl`（任務 `DEV-FIX-12E2AFB1B00D44E3`） |

**為何未提前停止而補齊本紀錄**：先前的早期審查裁決僅存於本機 canonical status／archive，**沒有**入庫至 repo 的可重現文件，也未完整逐筆核對每顆工具提交的作者／尾註、未逐行稽核 workflow 與 24 份既有 workflow 的 push 路徑、未附審查者自寫反例證據，且尚未在 `0b5efea821` 疊加 `1ac2940012` 上驗證早期行為未遭破壞。因此依本卡要求完成完整離線獨審並留下本文件。

### 1.3 逐筆提交、分段與作者／尾註核對

| 分段 | 完整 SHA | Parent(s) | Git Author / Committer | `LLM-Agent` / `Co-Authored-By` | `Reviewer` 尾註 | 異動檔案 | 摘要 | 既有審查紀錄 |
|---|---|---|---|---|---|---|---|---|
| 基準（不含於工具變更） | `9a726855a2ba37b002da5624adbdb96c82f169b1` | `c4d92ac7ef` `5b7d6dd42d` | Shangchih Tsai (蔡尚志) `<bjoe734@gmail.com>` / GitHub `<noreply@github.com>` | 無（PR #2067 merge） | 無 | — | Merge PR #2067（`seed-dev-orders-daily` 改用 `dev` 程式） | PR #2067 已併入 `seed-dev-data-backfill` |
| A：`9a726855..68185e6655` | `4207a7290f0f197491a4420df4871dcbc779e591` | `9a726855a2` | Codex `<codex@pantheon.local>` | `Claude2` / `Claude Opus 5.6` | `Antigravity2` | `seed_dev_orders_reread.yml`、`seed_dev_orders_reread_driver.py`、`test_seed_dev_orders_reread.py`（+1587） | 初始新增 workflow、driver、測試 | 含於 `68185e6655` 退審紀錄；本次獨立補審 |
| A：`9a726855..68185e6655` | `4ab19a1ea51f4f1705ba3f44b4ce52eeb0bde32d` | `4207a7290f` | Codex `<codex@pantheon.local>` | `Claude2` / `Claude Opus 5.6` | `Antigravity2` | `driver.py`、`test.py`（+8） | 寫入連線前印出核准紀錄（`APPROVAL`） | 同上 |
| A：`9a726855..68185e6655` | `d603ec0178fefb7f3958127b589a2c2662d09880` | `4ab19a1ea5` | Codex `<codex@pantheon.local>` | `Claude2` / `Claude Opus 5.6` | `Antigravity2` | `driver.py`、`test.py`（+5/-13） | 移除過嚴列數上限，改以單一 Mongo 批次 20,000 為界 | 同上 |
| A 結束點 | `68185e665500f73c285f94aa2be16678f0302359` | `d603ec0178` | Codex `<codex@pantheon.local>` | `Claude2` / `Claude Opus 5.6` | `Antigravity2` | `workflow.yml`、`driver.py`、`test.py`（+33/-6） | 提前拒絕已被中斷重讀擋住的普通重試 | 2026-12-24T18:20:23Z `Antigravity2` 退審；PR #2096 重跑 |
| B：`68185e6655..4ec4ee360f` | `4ec4ee360f6b8495b7b0895d02a28da5ff1b4ec7` | `68185e6655` | Codex `<codex@pantheon.local>` | `Claude2` / `Claude Opus 5.6` | `Antigravity2` | `driver.py`、`test.py`（+333/-53） | 拒絕無法復原之 31 天／單日雙切斷、辨識加長視窗復原、攔截 `SystemExit` 輸出第 6 節 | 2026-12-24T19:07:34Z `Antigravity2` 核准（非 repo 文件） |
| C：`4ec4ee360f..0b5efea821` | `0b5efea821495d768531fd99d7827ddb1274bb2a` | `4ec4ee360f` | Codex `<codex@pantheon.local>` | `Claude` / `Claude Opus 5.6` | `Claude2` | `driver.py`、`test.py`（+370/-71） | 支援步驟 33 以 32 天＋31 天兩段復原（`RECONCILIATION_FAILED` 只做 31 天），需含 `1ac2940012` 之 `dev` 程式 | 2026-12-24T22:39:24Z `Claude2` 獨審核准；本卡只確認未破壞早期行為 |

`9a726855a2..0b5efea821` 全範圍差異僅新增 3 個檔案（合計 +2,193 行，未修改任何既有檔案）：

- `.github/workflows/seed-dev-orders-reread.yml`（211 行）
- `.github/scripts/seed_dev_orders_reread_driver.py`（966 行）
- `tests/integration/test_seed_dev_orders_reread.py`（1,016 行）

### 1.4 利益衝突核對

- **`Antigravity2`** 不是上表任何一筆提交的 Git Author、Committer、`LLM-Agent` 或 `Co-Authored-By`（僅出現於前 5 筆提交的 `Reviewer:` 尾註）。因此具備獨立審查資格。
- **`Claude`** 是 `0b5efea821` 的 `LLM-Agent` 作者；本次 PR 送交 `Claude` 時，`Claude` **僅得複核 `9a726855..4ec4ee360f` 的審查紀錄**，不得替 `0b5efea821` 背書。

---

## 2. 隔離 PostgreSQL 實跑驗證（`0b5efea821` 疊加 `dev` `1ac2940012`）

### 2.1 重現指令

依 `docs/evidence/runtime/ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224/local-verification.md` 第 2 節在分離工作樹執行（結束後已 `git worktree remove --force` 移除）：

```bash
REVIEW_WT="/tmp/reread-indep-review-dev-fix-f1f9"
git worktree add --detach "$REVIEW_WT" 0b5efea821495d768531fd99d7827ddb1274bb2a
cd "$REVIEW_WT"
git checkout 1ac2940012129b63860e75887887815a1c7e539d -- \
  apps modules shared packages pipelines services models product_ops solver \
  infra/vendor pyproject.toml uv.lock tests/conftest.py \
  tests/integration/test_order_run_settlement.py \
  docs/evidence/runtime/ODP-DEV-ORDER-RUN-SETTLEMENT-261223
UV_PYTHON=3.12 uv sync --frozen
env -u INTAKE_TEST_DATABASE_URL .venv/bin/python -m pytest -rs -v \
  tests/integration/test_seed_dev_orders_reread.py \
  tests/integration/test_order_run_settlement.py
OPERATION=offline python3 .github/scripts/seed_dev_orders_reread_driver.py
```

### 2.2 實跑結果

- 執行時段：`2026-12-24T23:01:46Z` 至 `2026-12-24T23:12:10Z`
- 環境：Linux、CPython `3.12.14`、`pytest 9.1.1`、隔離臨時 PostgreSQL（`pgserver 0.1.4`）、記憶體版 Mongo 替代物件、真實 `product_ops.data_platform.backfill` CLI／store／view

| 驗證項目 | 收集 | 通過 | 失敗 | 略過 | Exit Code | 耗時 / 輸出 |
|---|---:|---:|---:|---:|---:|---|
| `tests/integration/test_seed_dev_orders_reread.py` | 33 | **33** | 0 | **0** | 0（同批次） | 33 passed（占收集 76%） |
| `tests/integration/test_order_run_settlement.py` | 10 | **10** | 0 | **0** | 0（同批次） | 10 passed（達 100%） |
| **合計** | **43** | **43** | **0** | **0** | **0** | `43 passed in 559.08s (0:09:19)` |
| `OPERATION=offline` 離線檢查 | — | **通過** | 0 | 0 | **0** | `RESULT: OK (offline; 58 steps, 145 listed orders)` |

**早期行為回歸確認**：`4ec4ee360f..0b5efea821` 僅修改 `whole_month`（步驟 33）分支、`RECOVER_RUN_ID` 逗號分隔解析、`require_settlement_support()` 與 `verify()` 的 `approved` 檢查（原 `None` 改為 `()`，使失敗時若仍寫入未預期核准會被拒絕，比早期更嚴格）。上述 43 項測試與第 3 節自寫反例確認最終版 `0b5efea821` **未破壞** `9a726855..4ec4ee360f` 的任何早期保護行為。

---

## 3. 審查者自寫反例驗證

審查者於 scratch 目錄另行撰寫獨立腳本 `counterexamples_review.py`（未修改 repo 任何檔案），在同一 `0b5efea821 + 1ac2940012` 分離工作樹與隔離 `pgserver` PostgreSQL 實跑。

- 執行結果：**`24 passed, 0 failed`（exit code 0，耗時 47s）**

| 類別 | 自寫反例案例 | 實測行為 / 拒絕訊息 | 結果 |
|---|---|---|---|
| 1. 補回訂單原子性（整批不寫入） | 1 筆 `raw_orders.content_sha256` 被竄改 | `Refused: ... does not reproduce its recorded content_sha256; nothing written`；Mongo 集合不變 | PASS |
| 1. 補回訂單原子性 | 缺少筆數少於核准清單（1 筆 vs 預期 2 筆） | `Refused: the missing orders are not the reviewed list: 1 missing, unlisted [], listed but present [...]`；無寫入 | PASS |
| 1. 補回訂單原子性 | 有未列於清單的訂單遺失（3 筆 vs 預期 2 筆） | `Refused: the missing orders are not the reviewed list: 3 missing, unlisted [...], listed but present []`；無寫入 | PASS |
| 1. 補回訂單原子性 | `raw_orders.source_document.merchant._id` 為其他商家 | `Refused: ... does not belong to the simulated merchant ODP-DEMO-SITESCORE-001`；無寫入 | PASS |
| 1. 補回訂單原子性 | `insert_many` 寫入第 1 筆後拋出 `RuntimeError` | transaction 回滾，0 筆留存 | PASS |
| 2. 核准欄位（寫入與連線前拒絕） | 5 個 `SETTLEMENT_*` 逐一留空、自我核准（`RECORDED_BY == APPROVED_BY`）、無時區時間、未來時間、`http://` 佐證網址、錯誤 `CONFIRM` — 分別對 `restore`、`reread`、`gate` 測試 | **30/30** 回傳 `exit 1` 與預期拒絕訊息，且 `_configure`/`_connect`/`_source`/`_github` 呼叫次數皆為 **0** | PASS |
| 3. 清單雜湊不符 | `reread-plan.json` 末尾加 1 位元組 | `offline`、`gate`、`reread` 全回 `exit 1`（`reread-plan.json is not the reviewed version`），連線呼叫數皆為 **0** | PASS |
| 3. 清單雜湊不符 | `d665-orders-missing-from-source.json` 末尾加 1 位元組 | `offline` 與 `missing_orders()` 及 `restore()` 皆拒絕（`d665-orders-missing-from-source.json is not the reviewed version`），Mongo 0 寫入 | PASS |
| 4. 並行保護 | `seed-dev-orders-daily.yml`、`seed-dev-orders-history-chunks.yml`、`seed-dev-sitescore-tenant.yml`、`seed-dev-orders-reread.yml` 處於 `in_progress`/`queued` | `gate("restore")` 與 `gate("reread")` 全拒（`other jobs are active`） | PASS |
| 4. 並行保護 | PostgreSQL 存在啟動未滿 24 小時之 `RUNNING` orders run | `restore()` 與 `reread()` 全拒（`orders runs started in the last 24 hours are still RUNNING`） | PASS |
| 4. 並行保護 | 執行期間 `seed-dev-forecast-train.yml`（ungrouped）啟動 | `reread()` 在開始下一步驟前拒絕，0 新 run | PASS |
| 4. 並行保護 | 執行期間 `seed-dev-orders-daily.yml`（grouped）處於 `queued` | `reread()` 安全讓出：`RESULT: PAUSED next_step=1 (the daily feed is waiting for this job: ...)`（exit 0，0 新 run） | PASS |
| 5. 停止標籤 | GitHub API 回傳 `refs/tags/seed-dev-orders-reread-stop` | `gate()` 拒絕（`the stop tag seed-dev-orders-reread-stop is set`）；`reread()` 安全暫停（`RESULT: PAUSED next_step=1`，0 新 run） | PASS |
| 6. 續跑與不可跳步 | 步驟 1 未完成時直接指定 `FROM_STEP=2` | `exit 1`（`earlier steps are not complete, start at step 1`） | PASS |
| 6. 續跑與不可跳步 | 步驟 1 完成、步驟 2 因缺訂單失敗；還原後重跑 `1-2` | 輸出 `SKIP step 1`，僅為步驟 2 新增 1 筆 run，回傳 `RESULT: OK (steps 1-2 complete)` | PASS |
| 7. 第 6 節寫入前後核對 | `differences()` 分別變造 `order_clocks`、`original_runs`、多出 1 筆未預期 `approvals`、新增未結清 run、目標仍未結清 | 5 項差異維度皆正確檢出 | PASS |
| 7. 第 6 節寫入前後核對 | 模擬 `backfill.main` 回傳 `exit 0` 但暗中新增一筆 `RECONCILIATION_FAILED` run | `reread()` 輸出 `SECTION6 diff step 1` 並以 `step 1 failed; no later step was started` 停止，**未啟動步驟 2** | PASS |
| 8. 密鑰遮蔽 | `stdout`、`stderr` 與未攔截 `RuntimeError` 同時帶入含特殊字元密碼之 `RAW_DB_URL`（編碼與明碼）、`ODP_DATA_POSTGRES_DSN`、`ODP_DATA_MONGO_URI`、`GITHUB_TOKEN` 與任意 URI | 10 種密鑰／明碼／編碼／URI 變體外洩數為 **0/10** | PASS |

---

## 4. Workflow 逐項核對（`.github/workflows/seed-dev-orders-reread.yml`）

### 4.1 觸發、權限、併發與密鑰逐項稽核

| 檢查項 | Workflow 行號 | 實作內容 | 稽核結果 |
|---|---|---|---|
| `on.push` 觸發 | L12-L17 | 僅限 `branches: [seed-dev-data-backfill]` 且 `paths` 僅含 `.github/workflows/seed-dev-orders-reread.yml` 與 `.github/scripts/seed_dev_orders_reread_driver.py` | 合併僅觸發 `offline-check`，無寫入風險 |
| `on.workflow_dispatch` | L18-L52 | 僅 `operation` 必填（預設 `check` 唯讀）；`from_step`/`to_step`/`confirm`/5 項 `settlement_*`/`recover_run_id` 選填，由 driver 在連線前強制檢核 | 符合要求；`check` 不需核准字串 |
| 頂層 `permissions` | L54-L55 | `contents: read` | 最小權限 |
| `offline-check` job | L58-L71 | `if: github.event_name == 'push'`；無 `environment`、無 `secrets`、無 GCP 登入、無 DB/Mongo 連線，僅拉取 `origin/dev` 計畫檔並跑 `OPERATION=offline` | 確認合併**只**觸發離線檢查且不接觸 dev |
| `gate` job | L75-L115 | `if: github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/seed-dev-data-backfill'`；`permissions: contents: read, actions: read`；在 concurrency group 外執行；無 `environment`、無雲端或 DB 密鑰，僅傳 `github.token` 查 workflow runs 與 stop tag | 避免加入 group 時擠掉排隊中的每日餵送 |
| `run` job 條件與權限 | L117-L132 | `needs: gate`；`environment: dev`；`timeout-minutes: 340`（driver 預算上限 270 分鐘）；`permissions: contents: read, actions: read, id-token: write`（WIF 用） | 最小必要權限；無 `contents: write` 或 `actions: write` |
| `concurrency` | L123-L128 | `group: ${{ needs.gate.result == 'success' && 'seed-dev-orders-daily' \|\| format('seed-dev-orders-reread-skipped-{0}', github.run_id) }}`、`cancel-in-progress: false` | 與 `seed-dev-orders-daily.yml` 的 `group: seed-dev-orders-daily` 完全同名；gate 失敗或 push 時不佔用該組 |
| 密鑰使用 | L153-L157, L202-L208 | GCP 採 WIF（`vars.GCP_WORKLOAD_IDENTITY_PROVIDER`/`GCP_SERVICE_ACCOUNT`）；DB URL 於執行期以 `gcloud secrets versions access` 取得並立即 `echo "::add-mask::${RAW_DB_URL}"`；Mongo URI 僅注入 `run` job 最後一步 `secrets.ODP_DATA_MONGO_URI` | 無硬編碼密鑰；遮蔽層包含 workflow mask 與 driver `_RedactedStream` |
| 取消訊號傳遞 | L210-L211 | 使用 `exec .venv/bin/python ...` 取代 shell 程序 | 確保 SIGINT/SIGTERM 直接送達 driver 的 `_interrupt` 處理函式 |
| 疊加 `dev` 程式 | L145-L151 | 取 `origin/dev` 資料平台目錄，並保留 `HEAD` 的 `synthetic_source.py` 與 `seed_sample_mongo.py` | 與 `seed-dev-orders-daily.yml` 一致；但未鎖定 `dev` SHA（見第 6 節） |

### 4.2 既有 workflow push 路徑隔離驗證

已逐一解析 `origin/seed-dev-data-backfill` 上全部 **24 份** `.github/workflows/*.yml`：

- `ci.yml` 僅監聽 `branches: ['main', 'dev']`。
- 其餘 16 份監聽 `seed-dev-data-backfill` push 的 `seed-dev-*.yml` workflow（含 `seed-dev-orders-daily.yml`、`seed-dev-orders-gapfill.yml`、`seed-dev-orders-history-chunks.yml`、`seed-dev-orders.yml`、`seed-dev-sitescore-tenant.yml`、`seed-dev-documents.yml`、`seed-dev-forecast-*.yml`、`seed-dev-model-probe.yml`、`seed-dev-stage3-actors.yml`、`seed-dev-store-opening.yml`）皆有明確 `paths` 過濾器，且**無任何一份**涵蓋工具新增的 3 個檔案（全部 `hit=[]`）。
- driver 常數中引用的 7 份既有 loader workflow 檔名（`seed-dev-orders-daily.yml`、`seed-dev-orders-gapfill.yml`、`seed-dev-orders-history-chunks.yml`、`seed-dev-orders.yml`、`seed-dev-data.yml`、`seed-dev-sitescore-tenant.yml`、`seed-dev-forecast-train.yml`）均已確認真實存在於 `origin/seed-dev-data-backfill`。

---

## 5. 缺陷與既有邊界清單

**結論：本次離線獨審未發現必須在合併前修正的新阻擋缺陷。** 以下完整列出既有限制（與 PR #2112 手冊第 5、8 節一致）及 2 項非阻擋觀察，供 Supervisor 與 Ops 留存：

| 編號 | 類型 | 檔案與行號 | 描述與最小重現 | 是否必須在合併前修正 |
|---|---|---|---|---|
| L-1 | 既有限制（已載入手冊） | `seed_dev_orders_reread_driver.py:670-690, 758-774` | 步驟 53（非 `whole_month`、原 run 為 `RECONCILIATION_FAILED`）被切斷後，工具以 `end+1` 天視窗復原，多出 10-23 已載入訂單導致 `SETTLEMENT_REFUSED`（`reproduces 10 of the 9 records`）。最小重現：在隔離 PG 建立與步驟 53 同形之 `RECONCILIATION_FAILED` run 且次日訂單已存在，中斷重讀後依提示帶 `RECOVER_RUN_ID` 重試 | **否**（已在 PR #2112 手冊 §5 #5 與 §8 明列為既有限制與操作須知：單獨執行且勿取消；若要解除限制須另開卡修改工具） |
| L-2 | 既有限制（已載入手冊） | `seed_dev_orders_reread_driver.py:670-690` | 步驟 22、24、54 的重讀若以 `RECONCILIATION_FAILED` 中斷，或一般重讀步驟同時有 2 筆以上中斷且含 `RECONCILIATION_FAILED`，同樣因 `end+1` 天視窗多算次日已載入訂單而 `SETTLEMENT_REFUSED`。最小重現見 `local-verification.md` §5 探測表（`reproduces 6 of the 5 records`） | **否**（同上，已於 PR #2112 手冊 §5 #5 與 §8 揭露） |
| L-3 | 既有限制（已載入手冊） | `seed_dev_orders_reread_driver.py:194, 609-616, 683-689` | 步驟 58（`daily_proof`，`max_days=1`）同一營業日被切斷兩次時，工具明確拒絕並停止（`days > step.max_days`） | **否**（安全拒絕、不造成部分寫入；已載入手冊） |
| O-1 | 輕微觀察（非阻擋） | `seed_dev_orders_reread_driver.py:546-566` | `restore()` 在 `gate` 通過後未像 `reread()`（L838-L843）那樣再次檢查 `active_runs(UNGROUPED_LOADERS)` 與 `stop_requested()`；若操作者在 `gate` 與 `restore` 啟動的短暫窗口內加上 stop tag 或啟動 ungrouped loader，`restore` 仍會嘗試執行（仍受 Mongo transaction 與 `refuse_running_loads` 保護，不影響正確性）。最小重現：於 `restore()` 執行前設 `STOP_TAG` 或在 `dev.active` 填入 `seed-dev-sitescore-tenant.yml`，直接呼叫 `driver.restore(...)` 不會觸發暫停檢查 | **否**（窗口極短且 `restore` 具原子性與寫後核對；可於後續維護單併入） |
| O-2 | 輕微觀察（非阻擋） | `.github/workflows/seed-dev-orders-reread.yml:179-188` | 下載 `cloud-sql-proxy` 未附 SHA-256 校驗；且 30 秒就緒檢查迴圈逾時後不會顯式 `exit 1`（後續 driver 連線 PostgreSQL 會直接失敗，0 寫入）。此寫法與既有 `seed-dev-orders-daily.yml` 相同 | **否**（不產生錯誤寫入，後續可與其他 seed-dev workflow 一併強化） |

---

## 6. 無法在本機驗證的項目（均不得視為通過）

以下項目本次未執行亦無法在本機驗證，**均不得寫成或視為已通過**：

1. **GitHub 非預設分支 workflow 登記與手動觸發**：`main` 無此 workflow，推送至 `seed-dev-data-backfill` 觸發 `offline-check` 後能否以 `gh workflow run --ref seed-dev-data-backfill` 手動觸發尚未實測。
2. **GitHub Actions `concurrency` 排隊／讓出與取消時限**：取消訊號從 GitHub runner 送達 `exec python` 至 driver 完成 `FAILED` 記錄的實際耗時（GitHub 強制終止前約 10 秒），以及 340 分鐘 job 時限與 270 分鐘預算是否相容。
3. **GitHub API 對 7 份既有 workflow 狀態查詢**：本機僅確認檔名存在於分支，未在真實 GitHub API 驗證各 workflow 皆已登記且未回傳 404。
4. **MongoDB Atlas 實際權限與 transaction**：本機為記憶體版替代物件，Atlas 帳號是否允許 multi-document transaction 未知（若不允許，`restore` 會失敗且不寫入）。
5. **Cloud SQL Proxy 與 GCP WIF 長時間憑證維持**：能否連續維持長達數小時的單一 job 尚未實測。
6. **dev 實際資料庫／Mongo 內容與 1 vCPU 負載**：145 筆實際缺少名單、4,190 筆 lineage、`raw_orders.source_document` 可重現性、5 筆待核准 run、結清 view 是否已安裝、以及實際執行時間均未讀回。
7. **執行期浮動的 `origin/dev` 程式**：workflow 每次執行會拉取當下最新 `origin/dev`，計畫與訂單清單有固定 SHA-256，但 `dev` 程式未鎖定 SHA。
8. **完整真實元件演練（MongoDB 7 + dlt）**：本次未在 `0b5efea821` 重跑真實 MongoDB replica set／dlt 端到端演練（既有一次演練係於較早提交進行）。

---

## 7. 審查結論、複核邊界與接回方式

### 7.1 分段結論

| 受審範圍 | 審查者 | 結論 |
|---|---|---|
| `9a726855a2ba37b002da5624adbdb96c82f169b1..68185e665500f73c285f94aa2be16678f0302359` | `Antigravity2`（非作者） | 該版自身之步驟 33 31 天復原上限、復原再被切斷與 `SystemExit` 缺陷已於 `4ec4ee360f` 修正；其餘原子還原、核准檢查、清單雜湊、並行保護、停止標籤、續跑、第 6 節核對與密鑰遮蔽經本次稽核與自寫反例確認無阻擋缺陷 |
| `68185e665500f73c285f94aa2be16678f0302359..4ec4ee360f6b8495b7b0895d02a28da5ff1b4ec7` | `Antigravity2`（非作者） | **通過（離線範圍）**。修正到位且無須在合併前修正之新阻擋缺陷；既有限制 L-1～L-3 已在手冊明列 |
| `4ec4ee360f6b8495b7b0895d02a28da5ff1b4ec7..0b5efea821495d768531fd99d7827ddb1274bb2a` | `Claude2`（既有獨審）；本卡僅做回歸確認 | 已實跑確認 `0b5efea821` 疊加 `1ac2940012` 後 **43/43 通過（0 失敗、0 略過）**、離線檢查通過、自寫 8 類 24 項反例通過，**未破壞早期保護行為** |

### 7.2 給複核者 `Claude` 的邊界提醒

- 本文件 PR 交由 `Claude` 複核。
- 因 `Claude` 為 `0b5efea821` 的作者，`Claude` **僅複核本文件所載早期範圍（`9a726855..4ec4ee360f`）的審查紀錄完整性與一致性**，不得替 `0b5efea821` 本身背書。

### 7.3 合併後接回方式

本文件 PR 合併至 `dev` 後，由協調者／Supervisor 辦理：

1. 在 **`ODP-PRODUCTION-MODEL-REGISTRY-001`** 與 **工具 PR（`base: seed-dev-data-backfill`）** 記錄：本 PR 編號、合併 SHA、受審 SHA（`9a726855..68185e6655..4ec4ee360f..0b5efea821`）、分段結論與第 6 節未驗證項目。
2. 工具是否及何時併入 `seed-dev-data-backfill` 由 Supervisor 另行安排；本卡不推動或合併工具分支。
3. **補回 145 筆訂單、安裝／確認 view、核准結清、57 步重讀與每日證明（步驟 58）仍須蔡尚志或 Ops 另行核准後方可執行**；本紀錄完成不代表 dev 已修復。
