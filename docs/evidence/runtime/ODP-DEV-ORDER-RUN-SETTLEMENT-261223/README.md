# dev 訂單 run 結清：證據與操作手冊

> 資料標示：**SIMULATED**。dev 的訂單全部是合成資料。
> 狀態（依 PR #2261 `2d6d9a8c095a279baf363aeac678b9c601d1996f` 所附 `execution-receipts.md` 與 `run-receipts.json`，截至 [check 52187437923](https://github.com/alfloop-dev/odayplus/actions/runs/52187437923) attempt 1／job `161379303196`，**2026-12-27T23:23Z 當時**）：145 筆來源訂單無缺漏（`missing=0`）或內容差異（`different_content=0`），**步驟 1 至 57 已完成**、`next_step=58`、**未結清 0 筆**（5 筆核准結清 run 均已結清且未撤回，`order_clocks` 34,451 筆雜湊維持 `f7830e0b…94984`）。**禁止重送既有步驟 1 至 57**；步驟 58 尚未執行。此為 2026-12-27T23:23Z 當時的唯讀讀回，之後的每日餵送尚未再以 `check` 讀回，不代表資料庫即時狀態；另卡 `ODP-DEV-ORDER-RUN-EXECUTION-261227`（#2261 `2d6d9a8c095a`）所載的批次偏離（步驟 34–52 合併為一批）、停止標籤（目前不存在且無重建證據）及操作者證據仍未驗收。**dev 尚未修復**：步驟 58 完成並讀回合格筆數之前，不得宣稱 dev 已修復或模型可訓練。
> 每次實際寫入仍須由蔡尚志或 Ops 另行核准；本手冊與已完成的步驟都不構成後續步驟的核准。

## 1. 結論

- 任何一筆未結清的 orders run 都會讓 `forecast_store_days` 的 `orders_scope` 為假，因此 Forecast 合格數為 0。這條規則沒有放寬。
- 乾淨的舊格式 run 用現有規則重讀就能結清。另外 **5** 筆需要核准結清，比開卡時多 1 筆：`d665b471` 也需要。它失敗前已寫入 4,190 筆 lineage，現有「空失敗」規則永遠不會接受它。
- 前置阻擋已解除：`d665b471` 寫入的訂單中有 145 筆曾從模擬來源刪除，已於 2026-12-26 還原並讀回（第 4 節），該 run 已在步驟 22 結清。
- 每日餵送已由 #2067 改用 dev 版程式（2026-12-24 併入 `seed-dev-data-backfill`，首跑 Actions 51474367526 成功）。從 2026-12-23 這天起不再新增舊格式 run，步驟 57 的迄日不必延後。
- 第 4、5 節的執行工具是 `seed-dev-orders-reread` workflow。**目前可執行的版本**是 `a3a30d601335d9b1b9820e7f217e4304cd52c16e`，已由 #2170 於 2026-12-26T04:00:12Z 併入 `seed-dev-data-backfill`（`2a4a388bb4`）。本機測試結果見 [local-verification.md](../ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224/local-verification.md)；該檔與同目錄文件寫的「PR 尚未開立」是當時狀態。
- **新版工具尚未合併**：`887515ea969e40ca783013206d67f0d584d56f78`（分支 `fix/seed-dev-orders-reread-daily-recovery-261227`）讓步驟 58 同一營業日被切斷多次也能復原，對齊 `model_ready_views.sql` 空失敗與隔離判準（含來源讀畢後重檢），在呼叫 `store._upsert_transaction(...)` 之前核對 `state.clocks` 基準身分與雙時鐘，並改用 PR #2211（`ODP-ORDER-CANONICAL-INSERT-RESULT-261227`，已合併為 `aefb03a7db9f33cea007ed48283d32db4a1fbdd9`，包含於 `origin/dev` `9ab4911380`／`979e616bbd`／`68d7134da1`；`store.py`、`model_ready_views.sql` 與 `test_order_run_settlement.py` 三者完全相同）的 `store._upsert_transaction(...) -> bool` 移除重複 `INSERT`。PR 由 Ops 開立；合併前，步驟 58 仍受第 5 節停止方法第 5 點的限制。證據見 [ODP-DEV-ORDER-DAY-RECOVERY-261227](../ODP-DEV-ORDER-DAY-RECOVERY-261227/README.md)。
- 步驟 1 至 57 的重讀被切斷後，工具都用同一套流程復原（第 5 節停止方法第 4 點），包括先前無法復原的步驟 53、22、24，以及有多筆中斷的步驟。仍無法復原的情況見同節第 5 點。工具需要含 #2109（`1ac2940012`）的 `dev` 程式；載入的程式不支援時，工具在連線前就失敗。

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
3. RECONCILIATION_FAILED 還要能重現原 run 自己記錄的來源 checksum。view 每次讀取都會重新比對，任一邊改變即失效。
4. 核准人、紀錄人、理由、佐證、核准時間都必填，核准人與紀錄人不得相同。
5. 紀錄寫入 `model_ready.order_run_settlement_approvals`。是否結清仍只由 `model_ready.order_run_settlements` 判定；它不接受時整筆紀錄回滾。

原 run 與既有 lineage 不會被改寫。任何核對失敗都回傳 `SETTLEMENT_REFUSED`、exit 1；乾淨的重讀本身仍會留下紀錄。
系統只能檢查核准人與紀錄人的名字不同，不能驗證身分，所以 `--settlement-evidence` 要指向可查的核准紀錄。

## 4. 前置：還原 `d665b471` 的 145 筆來源訂單

**已於 2026-12-26 完成，不要重做**（第 5 節執行進度）。以下保留當時的步驟與依據。

清單在 `d665-orders-missing-from-source.json`，`createdAt` 全在 2026-03-10。這是用產生器重播推得，數字與 log 完全吻合，但**執行前要先用唯讀查詢確認**：

```sql
SELECT l.source_id, r.content_sha256
FROM data_plane.canonical_lineage l
JOIN fongniao_raw.raw_orders r ON r.source_snapshot_id::text = l.source_snapshot_id::text
WHERE l.run_id = 'd665b471-3585-43d1-bf11-b40ffe5d6292' ORDER BY 1;   -- 預期 4,190 列
```

拿 `source_id` 與模擬 Mongo 的 `orders._id` 比對，列出缺少者。工具（第 5 節）會自動做這個比對：

- `check`：只讀，列出缺少的訂單並與清單比對，也核對其餘 4,045 筆的內容。
- `restore`：lineage 筆數、缺少名單、商家或任何一筆 `content_sha256` 不符，就整批不寫。只用 `raw_orders.source_document` 還原，以單一 Mongo transaction 插入，不覆寫，寫後讀回。已還原過再執行，不會寫入。

**還原後不要再執行 `seed-dev-sitescore-tenant`。** 它會刪除 2026-03-10 起、產生器不再產生的 SITESCORE 訂單；Actions 48317366724 就這樣刪了 37,180 筆，與這 145 筆的日期（都是 2026-03-10）相符。再跑一次會再刪掉同一批。

不建議把「來源已刪除」當成結清理由，那等於放寬內容核對。若 Ops 不同意還原，需另行決定規則。

## 5. 執行順序

**A. 停止新增問題**：已完成（#2067）。

**B. 安裝本版 view**（合約版本 `2026-12-23.1`）：已安裝。2026-12-26T04:01Z 的 `check`（[51893933843](https://github.com/alfloop-dev/odayplus/actions/runs/51893933843)）因找不到核准表而拒絕，05:50Z 的 `check`（[51905280266](https://github.com/alfloop-dev/odayplus/actions/runs/51905280266)）已能讀取。重新安裝時走既有部署流程，或 `python -m product_ops.modeling.install_views install`。

**執行進度**（步驟 1 至 22 取自各次 Actions log；步驟 23 至 57 與最終 `check` 取自 PR #2261 `2d6d9a8c095a279baf363aeac678b9c601d1996f` 所附 `execution-receipts.md` 與 `run-receipts.json`，截至 [check 52187437923](https://github.com/alfloop-dev/odayplus/actions/runs/52187437923) attempt 1，2026-12-27T23:23Z 當時；資料為 SIMULATED）。**`restore` 與步驟 1 至 57 禁止重做**；2026-12-27T23:23Z 當時 `next_step=58`、未結清 0 筆，之後的每日餵送尚未再以 `check` 讀回，另卡 `ODP-DEV-ORDER-RUN-EXECUTION-261227` 的批次偏離、停止標籤與操作者證據仍未驗收：

| 操作 | Actions | 結果 | 之後未結清 |
|---|---|---|---:|
| `check` | [51905280266](https://github.com/alfloop-dev/odayplus/actions/runs/51905280266) | 缺 145 筆，與清單相符；`next_step` 1 | 92 |
| `restore` | [51905651652](https://github.com/alfloop-dev/odayplus/actions/runs/51905651652) | 還原 145 筆並讀回 | 92 |
| `reread` 1–12 | [51905996034](https://github.com/alfloop-dev/odayplus/actions/runs/51905996034) | 完成 | 80 |
| `reread` 13–20 | [51931888879](https://github.com/alfloop-dev/odayplus/actions/runs/51931888879) | 完成 | 72 |
| `reread` 21 | [51956941966](https://github.com/alfloop-dev/odayplus/actions/runs/51956941966) | 完成 | 71 |
| `reread` 22 | [51973589226](https://github.com/alfloop-dev/odayplus/actions/runs/51973589226) | 完成，`d665b471` 已結清 | 70 |
| `check` | [52007763083](https://github.com/alfloop-dev/odayplus/actions/runs/52007763083) | 步驟 1 至 22 完成；`next_step` 23；來源缺 0 筆、內容不同 0 筆 | 70 |
| `check` | [52045087101](https://github.com/alfloop-dev/odayplus/actions/runs/52045087101) | 2026-12-27T02:37Z 確認 1–22 完成、`next_step` 23、`order_clocks` 34,451 筆雜湊 `f7830e0b…94984`、來源缺 0 筆 | 70 |
| `reread` 23 | [52046734122](https://github.com/alfloop-dev/odayplus/actions/runs/52046734122) | 2026-12-27T04:22Z 完成（SECTION6 diff 五項全零、`order_clocks` 雜湊不變） | 69 |
| `check` | [52059073485](https://github.com/alfloop-dev/odayplus/actions/runs/52059073485) | 2026-12-27T04:58Z 確認 1–23 完成、`next_step` 24、來源缺 0 筆 | 69 |
| `reread` 24 | [52065075871](https://github.com/alfloop-dev/odayplus/actions/runs/52065075871) | 2026-12-27T07:01Z 完成（job `160986883604`），`80c261e1` 已結清，SECTION6 diff 五項全零、`order_clocks` 雜湊不變 | 68 |
| `reread` 25–32 | [52075386737](https://github.com/alfloop-dev/odayplus/actions/runs/52075386737) | 2026-12-27T07:30:42Z 派出；gate `161019485710` 07:37:37Z 成功，run `161021767671` 07:39:05Z 開始、09:52:35Z 成功；`RESULT: OK (steps 25-32 complete)`，八步 SECTION6 diff 五項全零、`order_clocks` 34,451 筆雜湊 `f7830e0b…94984` 不變，未結清依序 67、66、64、64、63、62、61、60 | 60 |
| `reread` 33 | [52149214353](https://github.com/alfloop-dev/odayplus/actions/runs/52149214353) | attempt 1，job `161256211264`，2026-12-27T18:02:51Z–18:37:27Z；1,363 筆，`9903ec60` 已結清，SECTION6 diff 五項全零 | 59 |
| `reread` 34–52 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359) | attempt 1，job `161272940447`，2026-12-27T18:45:05Z–21:43:34Z；19 步、5,915 筆，SECTION6 diff 五項全零（**批次偏離**：合併原預告 34–42 與 43–52，未記同意者與理由，另卡未驗收） | 40 |
| `reread` 53 | [52176440821](https://github.com/alfloop-dev/odayplus/actions/runs/52176440821) | attempt 1，job `161343809724`，2026-12-27T21:48:51Z–21:59:59Z；335 筆，`a6a6ee0e` 已結清，SECTION6 diff 五項全零 | 39 |
| `reread` 54 | [52178005892](https://github.com/alfloop-dev/odayplus/actions/runs/52178005892) | attempt 1，job `161348754726`，2026-12-27T22:02:09Z–22:10:38Z；293 筆，`4d1e4c36` 已結清，SECTION6 diff 五項全零 | 38 |
| `reread` 55–57 | [52179488284](https://github.com/alfloop-dev/odayplus/actions/runs/52179488284) | attempt 1，job `161353473242`，2026-12-27T22:14:04Z–23:19:04Z；3 步、2,216 筆，未結清依序 37、12、0，SECTION6 diff 五項全零 | 0 |
| `check` | [52187437923](https://github.com/alfloop-dev/odayplus/actions/runs/52187437923) | attempt 1，job `161379303196`，2026-12-27T23:22:38Z–23:23:46Z；**1–57 完成、`next_step=58`、未結清 0**、145 筆來源訂單 `missing=0`／`different_content=0`、`order_clocks` 34,451 筆雜湊 `f7830e0b…94984` 不變、5 筆核准結清皆未撤回（**禁止重送 1–57**） | 0 |

**執行工具**（C、D 與第 4 節共用）。以下指令使用 `seed-dev-data-backfill` 上已合併的版本，已實際手動觸發成功。合併工具只會觸發離線檢查：沒有 dev environment、沒有密鑰、不連線。設計依據見 [pr-description.md](../ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224/pr-description.md)。

```bash
run() { gh workflow run seed-dev-orders-reread.yml --repo alfloop-dev/odayplus --ref seed-dev-data-backfill "$@"; }
run -f operation=check                    # 只讀：缺少的訂單、計畫進度、第 6 節

approval=(-f settlement_approved_by='<核准人>' -f settlement_approved_at='<含時區的 ISO 時間>'
  -f settlement_reason='<理由>' -f settlement_evidence='<https 核准紀錄>' -f settlement_recorded_by='<操作人>')
run -f operation=restore -f confirm='WRITE-DEV-SIMULATED-ORDERS restore' "${approval[@]}"
run -f operation=reread -f from_step=1 -f to_step=12 \
  -f confirm='WRITE-DEV-SIMULATED-ORDERS reread 1-12' "${approval[@]}"
```

- 順序：`check` → `restore` → `reread`。步驟 58 是 D 的每日證明。
- 確認字串必須完全相符：`restore` 用 `WRITE-DEV-SIMULATED-ORDERS restore`；`reread` 用 `WRITE-DEV-SIMULATED-ORDERS reread <起>-<迄>`，起迄要與 `from_step`、`to_step` 相同，單一步驟寫成 `22-22`。
- 五項核准資訊由執行者在觸發時逐項輸入，缺一就在連線資料庫或 Mongo 前失敗。工具不帶預設值，也不取觸發者。核准時間必須含時區且不得在未來，佐證必須是 https 網址，紀錄人不得與核准人相同。`check` 只讀，不需要這些輸入。**repo 是公開的**，輸入值與 log 任何人都看得到，不要填個資、內部網址或其他敏感內容。
- 核准結清的步驟（22、24、33、53、54）建議各自單獨觸發，讓理由對應到該 run。
- 續跑：從結果列印的 `next_step` 開始。已完成的步驟自動略過；前面有未完成的步驟就拒絕，不能跳號。
- 批次大小：workflow 固定設定 `ODP_DATA_BATCH_SIZE=20000`，不必輸入。每步開始前先數來源筆數，超過 20,000 就拒絕，確保一步只用一個來源批次。
- 每次觸發只有一個寫入 job（GitHub 時限 340 分鐘）。預估會讓 job 超過 270 分鐘的步驟不會開始，結果顯示 `PAUSED next_step=N`，不算失敗。以每筆 1.8 秒估算可分為 1–12、13–20、21、22、23–26、27–42、43–57、58，合計約 27 小時；以 1.3 秒估算約 20 小時（都含每步 3 分鐘的額外時間）。

**每日餵送的安排**。工具與每日餵送、gapfill 使用同一個 concurrency group，GitHub 不會讓它們同時執行。同組只保留一個等待中的 run，較新的會取消較舊的，所以：

- 每次觸發先在組外檢查。每日餵送、gapfill、其他訂單載入、Forecast 盤點或另一個重讀只要還沒結束，就拒絕，不進入該組。
- 重讀期間到點的每日餵送（02:15Z，台北 10:15）會等待。工具在目前步驟結束後讓出，餵送接著執行；最久等一個步驟，步驟 22 約 2–3 小時。
- 建議在每日餵送完成後（約 10:30）開始。工具執行期間不要手動觸發 gapfill 或每日餵送，這會擠掉等待中的餵送。萬一漏跑，次日會補（最多 7 天）。

**dev 資料庫負載**。實例是 `oday-dev-sql`，repo 紀錄為 1 vCPU、3.75 GB。

- 重讀是單一連線逐筆處理，每筆 1.3–1.8 秒，原卡在本機演練時約 0.04 秒，時間幾乎都在網路往返，資料庫負擔低。
- 依原卡說明，2026-12-21 的網頁逾時由盤點造成；Actions 顯示當天的 `seed-dev-forecast-train` 50699418744 約 20 分鐘後被取消。工具不查 Forecast view，並拒絕與該 workflow 同時執行。
- 工具的所有連線都設定：等鎖 60 秒、單一查詢 10 分鐘即停止，並關閉平行查詢。結清 view 每個步驟只多查一次。
- 步驟 1 至 57：每筆訂單各自提交，沒有長時間 transaction；原卡在本機以 5,738 筆演練步驟 22 時，同時持有的 advisory lock 最多 2 個。
- 步驟 58（新版 `887515ea969e40ca783013206d67f0d584d56f78` 由 Ops 合併後適用；`dev` 已含 PR #2211）：每個營業日共用單一 canonical transaction（dev 的每日證明 71 天約 2,500 筆、平均每天約 35 筆，仍受單批上限 20,000 筆限制），從來源讀完起先重檢窗口 run，再持有該日的 scope／canonical advisory lock、既有 `core.transactions` 列的 `FOR SHARE` 列鎖、新插入 `core.transactions(transaction_id)` 鍵的唯一鍵寫鎖與 `transaction_authority` 列鎖，並在呼叫 `store._upsert_transaction(...)` 之前核對 `state.clocks` 基準身分與雙時鐘，橫跨 raw load 至提交為止；若窗口出現未列且需核准的 run、基準訂單缺列或雙時鐘異動、任一既有訂單會變動、缺列遭遇同鍵併發新增、`store._upsert_transaction` 未回傳布林新增結果，或有訂單會被隔離，就在 raw load 前立即回復。該交易仍受上述 `lock_timeout=60s` 與 `statement_timeout=600s` 限制。
- 步驟 22 最久，約 2–3 小時。以上是推估，dev 的實際負載未量測；第一次執行時請觀察 dev 網頁，變慢就依下列方法停止。

**停止方法**：

1. 正常停止：建立標籤，工具在目前步驟結束後停止。恢復前刪除標籤。

   ```bash
   gh api repos/alfloop-dev/odayplus/git/refs -f ref=refs/tags/seed-dev-orders-reread-stop -f sha="$(git rev-parse origin/dev)"
   gh api -X DELETE repos/alfloop-dev/odayplus/git/refs/tags/seed-dev-orders-reread-stop
   ```
2. 立即停止：`gh run cancel <run id>`。工具會把該 run 記為 `FAILED`。沒有寫入新訂單時，從同一步驟續跑即可；否則依第 3、4 點復原。
3. 若中斷的重讀已寫入新訂單、對帳失敗，或 runner 直接消失使該 run 停在 `RUNNING`，它會擋住同一視窗。續跑時工具會拒絕，並印出 `set RECOVER_RUN_ID to <內容>`。
   - 以該步驟單獨觸發，把印出的內容**整串照填**（多個 run id 以逗號分隔）。漏列、多列或重複都會在寫入前拒絕，並再印一次正確內容。`RUNNING` 需滿 24 小時。
   - 這也是一次核准結清：列出的每筆 run 都會各有核准紀錄，步驟 22、24、33、53、54 還包含原 run。核准理由要涵蓋全部。
   - 復原前先執行 `check`，看 `SECTION6 now unsettled` 列出的 id 與狀態，並對照第 5 點。

   ```bash
   run -f operation=reread -f from_step=53 -f to_step=53 -f recover_run_id='<工具印出的整串內容>' \
     -f confirm='WRITE-DEV-SIMULATED-ORDERS reread 53-53' "${approval[@]}"
   ```
4. **復原會做哪些重讀**。步驟 1 至 57 共用同一套規則（步驟 58 見第 6 點），工具依中斷重讀的狀態決定；「加長視窗」是原視窗多 1 天：

   | 中斷的重讀 | 核准結清步驟（22、24、33、53、54） | 一般重讀步驟 |
   |---|---|---|
   | 只有一筆 `RUNNING` 或 `FAILED` | 加長視窗，再原視窗 | 原視窗 |
   | 有兩筆以上，都是 `RUNNING` 或 `FAILED` | 加長視窗，再原視窗 | 加長視窗 |
   | 只有 `RECONCILIATION_FAILED`（一筆或多筆） | 原視窗 | 原視窗 |
   | 兩類都有 | 加長視窗，再原視窗 | 加長視窗，再原視窗 |

   - 加長視窗結清 `RUNNING` 與 `FAILED` 的重讀；原視窗同列原 run 與該視窗所有中斷的重讀。前一段已結清的也要再列一次，因為每筆核准只對當次重讀有效，所以同一筆 run 可能有兩筆核准紀錄。
   - `RECONCILIATION_FAILED` 只能由**與它自己完全相同的視窗**結清。多出的那天若先前已載入（步驟 22、24、33、53、54 依紀錄都是），內容就不符。若中斷的是加長視窗那一段，就用加長視窗重讀它。
   - 步驟 33 的加長視窗是 2026-05-01 → 06-02（32 天），原視窗是 05-01 → 06-01（31 天）。其他步驟的加長視窗都在 31 天內。
   - 兩段各自計算時間，之間會檢查停止標籤、每日餵送與 270 分鐘上限。停在兩段之間時顯示 `PAUSED next_step=N`，並印出要填的 `RECOVER_RUN_ID`；用它再觸發，已完成的一段不會重做。步驟 22 每段約 2–3 小時，兩段放不進同一次觸發，預期會停一次。
   - 復原又被切斷時，不帶 `recover_run_id` 再觸發一次，工具會印出包含新 run 的完整內容，照填即可。
   - 失敗且沒有寫入任何訂單時不需要復原，直接重跑該步驟。
   - **復原結果若是 `SETTLEMENT_REFUSED`，立即停止，不要重試。** 重試不會改變結果，每次還會多一筆成功的重讀紀錄。
5. **以下情況無法用工具復原**。遇到時請停止，不要重試，也不要手動改資料庫；後續步驟會被擋住，Forecast 合格數維持 0，需另開卡處理。
   - **步驟 58，只限目前已合併的 `a3a30d6013`**：同一個營業日的重讀被切斷兩次。工具會在寫入前拒絕，並顯示 `RECOVER_RUN_ID cannot recover it`；只切斷一次仍可復原，但該版不會先判定既有訂單是否會改變，建議等新版再復原。遇到時停止，等 Ops 合併新版 `887515ea96`（`dev` 已含 PR #2211）後依第 6 點復原，不要改用工具以外的指令。
   - **步驟 58，新版**：來源讀畢後，若窗口內出現未列且需核准的 run（含僅有隔離紀錄／計數的空 `FAILED`）、這次重讀會改變任何既有訂單、缺列遭遇同鍵併發新增、`store._upsert_transaction` 未回傳布林新增結果，或有訂單會被隔離，工具在載入任何一筆之前就回復並拒絕，訂單時間與核准都不變，只多一筆沒有載入資料的 `FAILED` 紀錄。請停止並查明原因，不要手動改資料庫；原因排除後，才能重跑。
   - **內容無法重現**：中斷之後，來源訂單被刪除或改寫，或該 run 有被隔離的紀錄。結清規則會拒絕，工具顯示 `SETTLEMENT_REFUSED`；這是必要的核對，沒有放寬。
6. **步驟 58 的復原**（新版 `887515ea96` 由 Ops 合併後適用；`dev` 已含 PR #2211）。每日證明不加長視窗：不論同一天被切斷幾次、各是哪種狀態，都只重讀那一天一次。工具先把這次讀取讀到結尾，在單一受保護的 canonical transaction 中重檢當天窗口 run（對齊 `model_ready_views.sql` 空失敗判準），再鎖定並核對 `state.clocks` 基準身分與雙時鐘後才投影該日一次；若窗口出現未列需核准 run、基準訂單缺列或雙時鐘異動、會改變任何既有訂單、缺列遭遇同鍵併發新增（含 `FOR SHARE` 前併發新增，及 `store._upsert_transaction(...) -> bool` 判定）、缺少可信新增結果，或有訂單會被隔離，就在 raw load 前立即回復並拒絕，否則維持鎖定橫跨 raw load 至提交，並同次結清列出的全部 run；任何一筆不符，整批都不結清。
   - 先執行 `check`，再以 `from_step=58`、`to_step=58` 觸發，把工具印出的 `RECOVER_RUN_ID` 整串照填。核准理由要涵蓋列出的每一筆。
   - 先前已結清的那一天若再被切斷，要連同先前的 run 一起列出，因為每筆核准只對當次重讀有效。
   - 有多天需要復原時，一次列出所有天的 run，每天各重讀一次。若停在兩天之間，`PAUSED` 訊息印出的仍是原本整串；直接照填會在寫入前被拒絕，並印出剩下那幾天的正確內容，改填該內容即可。
   - 結果是 `PAUSED next_step=58 (recovered; ...)` 時，清空 `recover_run_id` 再觸發一次，補完其餘各天。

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

- 切換每日餵送時沒有新增舊格式 run（最後一筆是 `2026-12-22__2026-12-23`），步驟 57 不必延後。工具固定使用這份計畫的雜湊；計畫若有任何修改，要重新審查並更新工具。
- 環境變數沿用每日餵送 driver 的 `ODP_DATA_*`，另外**必須**設 `ODP_DATA_BATCH_SIZE=20000`。步驟 22 約 5,700 筆，超過預設批次 5,000，跨批次時 Mongo cursor 會再次逾時。

工具實際執行的命令如下，供查核；不要在工具之外另外執行。一般重讀（以步驟 1 為例；`--partition-days` 等於整段天數）：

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

**D. 補每日證明**（工具的步驟 58；約 2,500 筆、71 個視窗，約 1.5 小時）。長視窗不能證明單日，2026-10-14 之後仍需逐日重讀：

```bash
uv run --frozen python -m product_ops.data_platform.backfill --kind orders --no-resume \
  --start 2026-10-13T16:00:00Z --end 2026-12-23T16:00:00Z --partition-days 1 --max-partitions 71
```

這裡必須用台北營業日。UTC 單日視窗會與舊每日 run 同標籤，兩者一起維持未結清，反而新增阻擋（已有測試）。

不建議現在補 2024-09-15 至 2026-03-09 的逐日證明：會多 541 筆 run，而結清 view 的成本隨 run 數快速上升。

## 6. 寫入前後核對

工具在每次寫入前後自動輸出前四項並比對；出現新的未結清 run、該步對象仍未結清、5 筆原 run 有變、既有訂單時間有變，或核准紀錄不符，就失敗並停止。第五項的 Forecast 合格數不會自動查，因為 view 太慢。手動核對用：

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

- **2026-12-27T23:23Z 當時已完成步驟 1 至 57**（依 PR #2261 `2d6d9a8c095a279baf363aeac678b9c601d1996f` 與 [check 52187437923](https://github.com/alfloop-dev/odayplus/actions/runs/52187437923) attempt 1／job `161379303196`：`complete=1-57`、`next_step=58`、未結清 0 筆、145 筆來源訂單 `missing=0`／`different_content=0`、5 筆核准結清 run 皆已在 dev 重現並結清且未撤回；**禁止重送 1 至 57**）。步驟 58 尚未執行；2026-12-27T23:23Z 之後的每日餵送尚未再以 `check` 讀回，不代表資料庫即時狀態；Forecast 合格筆數未讀回。另卡 `ODP-DEV-ORDER-RUN-EXECUTION-261227`（#2261）所列的批次偏離（步驟 34–52 合併）、停止標籤（不存在且無重建證據）及操作者證據仍未驗收。
- 新版工具 `887515ea969e40ca783013206d67f0d584d56f78` 只有離線驗證（已對含 PR #2211 的正式 `origin/dev` `9ab4911380`／`68d7134da1` 疊加實測，`store.py`、`model_ready_views.sql` 與 `test_order_run_settlement.py` 兩者完全相同；172/172 通過，第六版反例 10/10 失敗），**尚未由 Ops 合併**，也未在 GitHub 或 dev 執行。合併前步驟 58 的限制不變，見 [ODP-DEV-ORDER-DAY-RECOVERY-261227](../ODP-DEV-ORDER-DAY-RECOVERY-261227/README.md)。
- 中斷後的復原只在隔離 PostgreSQL 以模擬資料驗證過：步驟 22、24、33、53、54 同形的案例與一般重讀步驟，三種中斷狀態都能結清到 0 筆；新版另外驗證了步驟 58。**dev 上沒有執行過復原。**
- 仍無法用工具復原的情況見第 5 節停止方法第 5 點：步驟 58 同一營業日被切斷兩次（新版合併後解除），以及內容無法重現。
- 已在 dev 實際跑過：手動觸發、以 Mongo transaction 還原，以及約 4 小時 3 分的單次 job（步驟 1 至 12）。尚未實測：concurrency 排隊與讓出、取消訊號、接近 270 分鐘上限的 job，以及 dev 資料庫負載。原始清單見 [local-verification.md](../ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224/local-verification.md) 第 5 節。
- **每日餵送中斷後，隔日會跳過那一天並顯示成功（#2067 未處理）。** 它以「資料庫最新訂單日」決定從哪天開始。若在寫入訂單後、run 完成前中斷，下一次會認為那天已完成，跳過並顯示成功。訂單是逐筆提交的，所以那天**可能只有部分訂單**；那筆 run 也會一直停在 `RUNNING` 或 `FAILED`，Forecast 合格數再度變 0。餵送失敗或取消後，請執行 `check`，看 `unsettled_not_in_plan`。處理方式是核准後重讀那一天，會同時補齊訂單並結清 run（`RUNNING` 需滿 24 小時），使用該日的 UTC 視窗：

  ```bash
  uv run --frozen python -m product_ops.data_platform.backfill --kind orders --no-resume \
    --start <該日>T00:00:00Z --end <次日>T00:00:00Z --partition-days 1 --max-partitions 1 \
    --settle-run <run id> <其餘 --settlement-* 參數同步驟 53>
  ```
- **以下四個舊 workflow 不得執行**。它們仍用舊程式，會再產生未結清的 run：
  1. `seed-dev-orders-gapfill`
  2. `seed-dev-orders-history-chunks`
  3. `seed-dev-orders`
  4. `seed-dev-data`

  前三個的檔案也不得修改，因為合併到 `seed-dev-data-backfill` 就會觸發執行。後三個不在每日餵送的 concurrency group 內，會與餵送重疊。
- 另外，第 4 節還原後也不得再執行 `seed-dev-sitescore-tenant`：它會再刪除剛還原的 145 筆。修改 `synthetic_source.py` 或 history-chunks 的 driver 也會觸發它。
- 2026-12-20 的 diagnose 在查 view 約 20 分鐘後被取消。dev 規模下的 Forecast view 時間未量測。結清 view 本身的本機量測見下表。
- 不使用 PR #1847。

查詢成本（本機 PostgreSQL 16.9，秒）。第一版 `dc25b8de8e` 在缺少統計資訊時會選到很慢的計畫；現在核准與一般 run 分成兩支，SiteScore／HeatZone 只在遇到未成功的 run 時才查結清 view：

| 量測 | 修改前 `a163a0799d` | 第一版 `dc25b8de8e` | 本版 |
|---|---:|---:|---:|
| 結清 view，dev 清單加計畫共 372 筆 run、無統計資訊，首次查詢 | 3.3 | 32.6 | 2.5 |
| 同上，`ANALYZE` 後 | 2.4 | 2.6 | 2.5 |
| geo view 4 個最慢測試，關閉 autovacuum 與 JIT | 82.7 | 479.4 | 105.8 |

最後一列本版多出的時間來自新增的第 8 項情境；拿掉它後，該測試為 31.3 秒，修改前為 30.9 秒。沒有核准紀錄時，本版 view 與修改前逐列相同。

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
