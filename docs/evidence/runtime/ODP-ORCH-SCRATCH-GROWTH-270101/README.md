# ODP-ORCH-SCRATCH-GROWTH-270101：worker 暫存清理與自動清理修正

量測時間為 2027-01-01（UTC）。容量以 GiB 計；Docker 自報的數字為 GB。
v4 接續 `1fbccf5c`（裁定 v7），只在隔離資料上驗證刪除行為；現場只做了唯讀盤點，沒有刪除、移動或改寫任何檔案。**目前的規則以「v4」各節為準**，v3 與 v2 各節留作歷史，其中已被取代的規則會註明。v3 接續 `c8ba59e5`，只在隔離資料上驗證，沒有清理現場、操作 Docker、停止他人程序或改設定。v2（接續 PR `#2322` / `df5f81a4078479c9173cb6725dc0ed9aaeb25af3`）**未**再次清理現場資料、**未**操作 Docker 資源、**未**停止任何程序，也**未**修改 `supervisor_watchdog.py`、`docs/audits/code-boundary-inventory.csv` 或既有的四份 CSV（`inventory-before.csv`、`released.csv`、`kept.csv`、`idle-volumes.csv`）。

## 結果

| | 可用空間 | 使用率 |
|---|---|---|
| 開卡時（卡片記載） | 4.2 | 99% |
| v1 開工 07:21Z | 8.1 | 97% |
| 清 Docker 建置快取後 07:29Z | 22.0 | 91% |
| v1 清理全部完成 08:06Z | 32.3 | 87% |
| v2 唯讀量測 08:52Z（watchdog 指標） | 30.03 | 87.54% |
| v3 唯讀量測 10:39Z（watchdog 指標） | 22.91 | 90.5% |
| v4 唯讀量測 12:37Z（watchdog 指標） | 19.23 | 92.0% |

- `df -h /`（08:52Z 前後唯讀確認）：242G 總量、212G 已用、31G 可用、88%（`df -B1 /`：258,906,374,144 total / 226,640,044,032 used / 32,249,552,896 avail）。
- 建置快取（v1 記錄）：清掉 2 小時以上沒用過的 13.68 GB；v2 未操作 Docker。
- 映像（v1 記錄）：移除 7 個沒有容器使用的舊甘特圖映像，約 3.1；v2 未操作 Docker。
- 暫存（v1 記錄）：釋放 25 份專案副本與 9 個閒置項目，共 9.9，見 `released.csv`；v2 未觸動現場暫存。
- **新程式尚未上線。** 線上派工器仍使用舊版 runtime，合併後由 Ops 切換 runtime 才會生效。**更正：** v2 寫「現場尚未設定、預設停用」不正確。`config.local.json` 已啟用（`enabled: true`、`protected_idle_hours: 720`、12 個排除名稱），切換後會直接使用新規則。

## 自動清理為什麼跟不上

v1 盤點時共 1,568 項、67.5（不重複計算硬連結，所以比 `du` 小），見 `inventory-before.csv`（10 MiB 以上逐項列出；其餘 1,416 項合計 0.57）。

| 保留原因 | 項數 | 佔用 | 內容 |
|---|---|---|---|
| excluded | 471 | 23.7 | worker 工作樹 20.1、Claude 工作階段 2.3、設定排除的 `codex-scratch` 1.4 |
| in_use | 134 | 23.4 | 見下 |
| recent | 591 | 10.3 | 24 小時內有變動 |
| unsaved_git | 336 | 7.2 | 有未提交或未推送內容 |
| mentioned | 30 | 2.7 | 看板或狀態檔提到 |

`in_use` 是舊報告看不出來的主因：

- **12.7：已結束的 run 或 `/tmp` 裡登記的 git 工作樹（28 個）**。
- **5.1：測試遺留的 postgres（20 項）**，只有環境變數帶著 `ORCH_SCRATCH_DIR`。

## v2 修前重現（隔離 `TemporaryDirectory` 證據，未觸動現場）

以未修改的 `df5f81a4` `.orchestrator/scratch_cleanup.py` 執行 `$ORCH_SCRATCH_DIR/repro_df5f81a4.py`，三組退修問題皆重現：

1. **無 Git 副本含 1 個不可證明已保存的檔案（`src/unproven.py`）**：
   - `Sweep.run()` 30h / 80h：`unproven_exists=false`、`copy_exists=false`、`removed=1`、`copies=0`、`bytes=28672`、`kept={}`。
   - `Sweep._guarded()` 30h / 80h：`unproven_exists=false`、`copy_exists=false`、`removed=1`、`copies=0`、`bytes=28672`、`kept={}`。
   - `maintain_worker_scratch()` 子程序（`idle_hours=0, protected_idle_hours=0`）：`rc=0`、`unproven_exists=false`、`copy_exists=false`、`removed=1`、`copies=0`、`kept={}`。
2. **進行中／審查中任務多輪 run、不同代理、狀態變動、查詢失敗**：
   - `in_progress` 2h 與 `review` 2h：`_current_runs` 僅保留每代理最新輪，較舊已完成 run `claude-1` 的副本進入部分釋放（`copies=1`）。
   - `in_progress` 30h 與 `review` 30h：`consider()` 完全不檢查進行中／審查中任務，`claude-1`、`claude-2`、`codex-1` **三份全部整項刪除**（`removed=3`、`copies=0`、`kept={}`）。
   - 掃描中途 `status_file` 由 `done` 轉為 `in_progress`：`consider()` 未重讀，`run_exists=false`、`removed=1`。
   - 缺少 `task_status` 對照表（`None`）但 `worker.task_id="T-1"`：`run_exists=false`、`removed=1`。
   - 子程序 `status_file` 損毀（`{corrupt json`）：`rc=1`、`run_exists=true`、`removed=0`、`errors=["JSONDecodeError: ..."]`。
3. **未保存 Git 內容跨 `protected_idle_hours`（`unpushed`、`modified`、`stashed`、`untracked`）**：
   - 30h：四項均保留（`kept={"unsaved_git": 4}`）。
   - 80h：**四項全部整項刪除**（`removed=4`、`kept={}`，與舊測試 `test_unsaved_git_work_gets_the_longer_period` 錯誤期待一致）。

## v4 修前重現（同一支腳本、正式入口、隔離目錄）

`maintain_worker_scratch` 啟動子程序，同一支腳本分別載入 `1fbccf5c` 與本版。

| 情境 | `1fbccf5c` | 本版 |
|---|---|---|
| 工作樹：刪掉一個 tracked 檔 | 工作樹與登記都刪除 | 保留 |
| 工作樹：tracked 檔改成另一個已推送的內容 | 刪除 | 保留 |
| 工作樹：未追蹤檔，內容已推送過 | 刪除 | 保留 |
| 工作樹：忽略檔，內容已推送過 | 刪除 | 保留 |
| 工作樹：只改執行權限 | 刪除 | 保留 |
| 第二次雜湊途中有程序進入（真實程序與 `/proc`） | 再多刪 1 檔才停 | 0 檔 |
| 第二次雜湊途中原路徑換成未保存的檔案 | 未保存的檔案被刪 | 保留 |
| 只有環境變數提到、名稱含空格的路徑 | 刪除 | 保留 |
| `/tmp` 副本，卡片審查中 | 刪除 | 保留 |
| `/tmp` 副本，查不到所屬執行 | 刪除 | 保留 |
| 最舊的副本比對超過整輪時間，連跑三輪 | 後面的副本三輪都沒輪到 | 第一輪就釋放後面的 |
| 另一個清理持鎖，沒有啟動 | 壓力清理延後 30 分鐘 | 維持到期 |
| 25 個沒有提交的小檔 | 列出 0 個路徑 | 列出 25 個 |
| 正例：可重建副本、乾淨工作樹、整項 | 3 份都釋放 | 3 份都釋放 |

## v4 改了什麼（僅 `.orchestrator/scratch_cleanup.py` 與其測試）

入口不變：`supervisor.run_once` → `maintain_worker_scratch` → `Sweep`。

1. **工作樹要和 HEAD、index 三方一致。** HEAD、index、實際檔案的路徑、模式與內容逐一相同才算已保存。多出的檔案（含忽略檔）、少掉的檔案、暫存區差異、權限差異、中繼資料多出的檔案都保留。派工時自動產生的 sparse 設定檔要和預期內容相同才算已知。唯一允許缺少的是 git 自己排除的受保護路徑，以及本程式前一輪刪掉並有紀錄的檔案。即使提交沒推送，工作樹的差異仍逐項列出。
2. **刪掉的一定是剛比對過的那個檔案。** 每個檔案依序：取得核心的獨占租約（`F_SETLEASE`，有任何程序開啟或映射就拿不到，其他帳號也算）→ 重算雜湊 → 重查任務、占用、提及、掛載、工作樹登記 → 移離原名 → 核對身分、租約和上層目錄 → 刪除。任一步不符就放回原名，放回時不會覆蓋後來出現的檔案。
3. **含空格的路徑。** 命令列與環境以 NUL 為界，逐一對照現有名稱，並處理引號、跳脫字元、網址編碼、多餘斜線和符號連結別名。只記名稱，不記環境內容。
4. **`/tmp` 和 run 暫存同一套歸屬規則。** 名稱帶有唯一的 run id，而且所有檔案都在該輪執行期間產生，才算有歸屬，再看卡片狀態。其餘記 `owner_unknown`，保留並列清單。
5. **卡片 `done` 才釋放，且該卡沒有任何一輪在跑。** v3 對 `blocked`／`todo` 提早釋放的例外已拿掉。
6. **單候選 300 秒，掃描、比對、刪除都算在內。** 超時就保留並換下一項。大型副本用一半時間比對、一半刪除，所以每輪都會變小。整輪時間不夠時，下一輪從沒輪到的開始。
7. **跨輪接續。** 前一輪刪到一半的副本會被記住，不會因為目錄剛被本程式改動就再等 1 小時，也不會因為少了檔案就認不得。工作樹另記刪了哪些檔，期間有人再刪別的檔仍會認出來並保留。被 SIGKILL 中斷的工作樹無法分辨是誰刪的，一律保留。
8. **持鎖沒啟動就不更新 `last_started_at`。** 鎖由派工器取得後直接交給子程序，中間沒有空檔。啟動失敗 5 分鐘後重試。
9. **完整保留清單** `worker-runtime/scratch-cleanup/last-kept.jsonl`，見下節。

### 保留清單格式與對帳

每列一項：`path`、`because`、`files`、`bytes`、`run`、`run_finished_at`、`task`、`task_status`；儲存庫另有 `git`（分支、提交、已改、未追蹤、忽略、未推送、stash 數）。各列不重疊，檔數與位元組加起來等於磁碟上留下的量，測試逐檔核對。報告的 `kept_list` 有各原因小計、總計與清單的 SHA-256。

- 沒有大小下限，也不限筆數；報告裡的前 20 大只是摘要。
- 原因自明的項目（使用中、近期變動、卡片未關閉、設定排除等）有列名稱、原因與歸屬，但例行清理不量大小（`files`、`bytes` 為空，計入 `unmeasured`）。手動執行不加 `--apply` 時全部都量。
- 查不到歸屬的項目每 6 小時量一次，中間沿用並標 `measured_at`。
- `node_modules` 這類快取目錄列為一項，附檔數與大小。

### 限制

- **`/tmp` 目前幾乎不會自動釋放。** 現場 `/tmp` 沒有任何名稱帶 run id，所以全部列入清單，等使用者決定。要恢復自動清理，得在喚醒提示要求暫存名稱帶 run id，那不在本卡可改範圍。`pytest_keep_runs`、`protected_idle_hours` 兩個設定保留相容，已無作用。
- 最後一次占用檢查到刪除之間仍有極短空隙。這時才切換工作目錄進來的程序，最多會看到少一個檔案，而那個檔案的內容在遠端提交內；已開啟或正要開啟的檔案由租約擋下。
- 檔案系統不支援租約時不刪除。本機 ext4 與 tmpfs 已確認支援。

### 現場唯讀盤點（2027-01-01 11:37Z 至 12:38Z）

以本版規則判斷現場，不刪除、不移動、不取租約；刪除步驟以唯讀判斷代替。第一輪看全部項目，改了工作樹的逐項列示後，第二輪重看 run 暫存並補量第一輪沒量到的項目。設定排除的項目最後另外只量大小。這是三個時點合併的結果，不是同一瞬間的快照。

**目前可釋放：1 項，是空目錄（`run/codex-20261231T120931Z-b785ffa2`），0 檔、0 位元組。** 其餘各有保留原因。

| 保留原因 | 說明 | 項數 | 檔數 | GiB |
|---|---|---|---|---|
| `excluded` | 設定或內建排除 | 474 | 1,465,632 | 51.10 |
| `owner_unknown` | `/tmp` 中查不到所屬執行 | 3,360 | 539,560 | 24.47 |
| `open_task` | 所屬卡片未關閉 | 111 | 110,123 | 9.79 |
| `recent` | 近期有變動 | 84 | 144,978 | 5.09 |
| `git_checkout` | 已關閉卡片留下的獨立 clone | 387 | 89,009 | 5.02 |
| `in_use` | 有程序使用 | 8 | 91,495 | 3.09 |
| `active_run` | 該輪或該卡仍在執行 | 3 | 35,735 | 2.68 |
| `unpushed` | 工作樹的提交沒有推送 | 6 | 35,291 | 2.66 |
| `checkout_recent` | 副本近期有變動 | 1 | 48,545 | 1.91 |
| `beside_unsaved` | 內容已推送，但所在項目或工作樹另有未保存內容 | 19 | 29,652 | 1.72 |
| `worktree` | 含已登記的工作樹 | 12 | 5,260 | 0.52 |
| `unproven` | 沒有任何已推送的提交有這份內容 | 5,406 | 6,814 | 0.46 |
| `untracked` | 工作樹多出的檔案 | 2,439 | 2,439 | 0.04 |
| `leftover_database` | 遺留的測試資料庫仍帶著該路徑 | 15 | 117 | 0.03 |
| `modified` | 工作樹內被改過的檔案 | 795 | 795 | 0.03 |
| `external_symlink` | 連到外部的符號連結 | 34 | 34 | 0.00 |
| `protected_body` | 受保護檔名，不開啟 | 1 | 1 | 0.00 |
| 合計 | | 13,155 | 2,605,480 | 108.60 |

位元組合計 116,613,627,904；硬連結各名稱都計，所以大於 `du`，也不能和 v1 的 67.5 直接相比。完整逐項清單共 13,155 列，在本輪暫存 `live-kept-merged.jsonl`（run `claude2-20270101T111150Z-e127ab10`），SHA-256 `3134c21c7cfc69e660fe1fe20c1ac626eab3d634d699718d8b1cf4833143607b`。本卡限定只改本檔，所以沒有另外提交；程式上線後每輪會輸出同格式的清單。

請使用者決定的最大 20 項：

| 項目 | GiB | 原因 | 所屬卡片 | git 狀態 |
|---|---|---|---|---|
| `tmp/dev14r10-ck/old` | 4.37 | `owner_unknown` | 未知 | 含受保護檔名，未查 |
| `tmp/dev14r10-ck/repo` | 4.37 | `owner_unknown` | 未知 | 含受保護檔名，未查 |
| `tmp/odp-step58-codex-review.okUfqyFY` | 1.51 | `owner_unknown` | 未知 | - |
| `tmp/odp-bluegreen-cli.deSYih` | 1.50 | `owner_unknown` | 未知 | 含受保護檔名，未查 |
| `tmp/pytest-of-lupin` | 1.30 | `owner_unknown` | 未知 | - |
| `run/claude-20261227T142421Z-560a0ee3/clone` | 0.73 | `git_checkout` | ODP-STAGING-ADMISSION-P10-20261226-DEV（done） | 含受保護檔名，未查 |
| `tmp/rel-sim.6vdV/r` | 0.71 | `owner_unknown` | 未知 | 未推送 1、已改 0、未追蹤 0、忽略 12、stash 0 |
| `tmp/dpf-crt-full-8b021ce4a7506e1dfbbfcb00555097ea4eac6da6` | 0.49 | `owner_unknown` | 未知 | - |
| `tmp/claude2-dpf-verify-a2731c8` | 0.48 | `owner_unknown` | 未知 | 含受保護檔名，未查 |
| `tmp/intake-full-jLoW/repo` | 0.48 | `owner_unknown` | 未知 | 含受保護檔名，未查 |
| `run/claude-20261230T082439Z-10329ba7/combo` | 0.46 | `git_checkout` | DEV-FIX-4ACE82EA80864F6F（done） | 含受保護檔名，未查 |
| `tmp/dev14-r15/base` | 0.46 | `owner_unknown` | 未知 | 含受保護檔名，未查 |
| `run/claude2-20261230T174100Z-f8b8c535/old` | 0.45 | `git_checkout` | ODP-INTAKE-MIGRATION-CUTOVER-RETIRE-261221-DEV-14（done） | 含受保護檔名，未查 |
| `tmp/dfix42/compose-c3` | 0.45 | `owner_unknown` | 未知 | 未推送 1、已改 0、未追蹤 0、忽略 975、stash 0 |
| `tmp/dev-fix-42bd4f72-compose-c2` | 0.45 | `owner_unknown` | 未知 | 未推送 1、已改 0、未追蹤 0、忽略 571、stash 0 |
| `run/claude2-20261231T032214Z-05876ba7/old` | 0.45 | `git_checkout` | ODP-INTAKE-MIGRATION-CUTOVER-RETIRE-261221-DEV-14（done） | 含受保護檔名，未查 |
| `tmp/b8be-base` | 0.45 | `owner_unknown` | 未知 | - |
| `run/claude2-20261231T032214Z-05876ba7/sweep` | 0.45 | `git_checkout` | ODP-INTAKE-MIGRATION-CUTOVER-RETIRE-261221-DEV-14（done） | 含受保護檔名，未查 |
| `tmp/dev4_old` | 0.45 | `owner_unknown` | 未知 | 未推送 0、已改 3、未追蹤 0、忽略 0、stash 0 |
| `run/claude2-20261231T032214Z-05876ba7/replay` | 0.44 | `git_checkout` | ODP-INTAKE-MIGRATION-CUTOVER-RETIRE-261221-DEV-14（done） | 含受保護檔名，未查 |

## v3 修前重現（正式入口、隔離目錄、真實程序表）

對 `c8ba59e5` 的 `.orchestrator/scratch_cleanup.py` 由 `maintain_worker_scratch` 啟動真正的子程序，六個情境全部重現。新版用同一支腳本重跑，結果如下。

| 情境 | `c8ba59e5` | 本版 |
|---|---|---|
| 只有 `.orchestrator/` 和一個未保存檔案的老舊部分副本（80 小時） | 整項刪除 | 保留 |
| 副本內名為 `__pycache__/notes.pyc` 的未保存文字檔 | 刪除 | 保留，其餘 4 檔釋放 |
| 只有本機標籤可達的提交 | 整個 clone 刪除 | 保留 |
| 進行中的卡，該輪已被執行歷史裁剪，只剩 run status receipt | 4 檔全刪 | 保留 |
| 刪第 1 檔後立刻有程序進入副本（不推進時鐘） | 繼續刪完 4 檔，無 `partial` | 停在第 1 檔，餘 3 檔，`partial`／`in_use` |
| 刪目錄途中收到 SIGTERM | 4 檔已刪，稽核 0 筆 | 1 筆，`files=4`、`partial`／`terminated` |

## v3 改了什麼（第 3、4、6 項的做法已由 v4 加嚴；僅 `.orchestrator/scratch_cleanup.py` 與其測試）

入口不變：`supervisor.run_once` → `maintain_worker_scratch` → `Sweep`。

1. **只刪推送過的提交裡有的內容。** 整項與逐檔現在走同一個刪除函式 `_delete`。每個檔案的 blob 都要在 `refs/remotes/origin/*` 可達的物件內，比不到就保留。版型只決定「逐檔比」或「整項全有才刪」，年齡只決定何時開始看。
   - `.pyc`、`node_modules` 等快取沒有豁免，也保留。
   - 獨立 clone 一律保留。標籤、reflog、stash、設定與 hook 都不在推送過的提交裡。
   - 登記在本 repo 的 run 工作樹，除了每個檔案，還要比 HEAD、reflog、ORIG_HEAD 和 index 內的每個物件。
2. **先認受保護檔名，再做其他事。** 名稱落在保護範圍就不開檔，所在的工作樹也不執行任何 Git 命令。
3. **輪次身分以 run status receipt 為準。** `state.json` 只留 200 輪，更早的會被裁掉，收據還在。收據、`state.json`、看板、封存任何一個缺漏或互相矛盾，都保留（`run_unknown`／`task_unknown`）。
4. **每刪一個檔案或目錄之前都重查全部條件**（`_refusal`）：看板、執行狀態、收據、提及、掛載、工作樹登記、程序表。沒有快取秒數。任何一項不符就停，後面的檔案和空目錄都不動。刪檔前再比一次內容，並確認上層目錄沒有被換成連結。
5. **稽核先寫再刪。** 第一筆變動前先寫 `release-pending.json`（逐檔清單與大小），最後一筆稽核落盤後才移除。SIGTERM、例外、逾時、被占用都會寫 `partial` 與 `stopped` 原因。SIGKILL 由下一次清理照清單核對後補記，標 `recovered`。寫不出清單就不刪。
6. **不確定的列清單。** 報告新增 `undecided`：筆數、總量、最大 20 項與原因。

v3 的殘餘窗口（最後雜湊到刪除之間可能換檔、看不到其他帳號開啟的檔案）已由 v4 第 2 項處理。

### 同一任務多輪副本如何減少（驗收 5）

改在既有入口 `Sweep.release_checkouts` 的輪次收尾判斷。每輪目錄由 `adapters/base.py:149` 依 run id 建立，各輪不共用；任務工作樹由 `worker_workspace.py` 管理，與暫存分開。兩處都沒有修改。

| 卡片狀態 | 各輪暫存 |
|---|---|
| 不是 `done`（進行中、審查中、審查通過、`blocked`、`todo`、不明） | 每一輪都完整保留 |
| `done`，但該卡還有一輪在跑 | 每一輪都完整保留 |
| `done`，且沒有任何一輪在跑 | 輪次結束 1 小時後釋放副本，每輪自己的紀錄檔留著 |

隔離執行兩輪 Claude、一輪 Codex，各留 2 份副本（每份實際約 455 MiB，以此換算）：卡片 `done` 之前 6 份、約 2.7 GiB；`done` 後 0 份。副本大到一輪刪不完時分輪接續，不擋其他副本。

**這一項的限制：** 卡片關閉之前不會變少。要從源頭少產生，得改喚醒提示或 `worker_workspace.py`，讓審查沿用工作樹；那兩處不在本卡可改範圍，後者目前由 FIRST-PUSH-DEV-4 持有。

### 大型副本耗時（v3 量測）

`git archive` 一份本專案（5,897 檔、455 MiB），`state.json` 與看板做成與現場同大小，主機負載 11 至 13：

| | 空的程序表 | 真實程序表（723 個程序） |
|---|---|---|
| 逐檔比對 | 7.0 秒 | 7.0 秒 |
| 刪除 | 10.2 秒刪完 5,897 檔與 1,307 個目錄 | 50.8 秒刪 233 檔（368 MiB，81%），測試設定的時限到，標 `partial` |
| 條件重查 | 7,205 次 | 234 次 |
| 完整解析 `state.json`／看板／收據 | 各 1 次 | 各 1 次 |

- 檔案沒變就不重新解析，所以解析次數跟檔案數無關。
- 時間幾乎都花在讀程序表，每次約 0.1 至 0.2 秒。這一步不能省。
- 因此先刪最大的檔案：前 50 檔占 68%，前 800 檔占 90%。
- 每份副本每次最多用 300 秒，剩下的由之後的清理接著做。

v4 以同樣大小的登記工作樹（5,899 檔）重測，主機負載約 12：空的程序表、每輪 12 秒時限，第三輪起釋放 417、35、4 MiB，共 5 輪刪完並移除登記，前兩輪時間用在比對；真實程序表、每輪 15 秒時限，第二輪刪 26 檔、289 MiB。正式時限是 300 秒。

### 代價

- 以前閒置 24 小時就刪的零碎暫存（紀錄檔、測試資料庫、pytest 目錄、乾淨的 clone），現在內容不在提交裡就保留。12/26 到 12/31 舊規則每天整項刪除約 2 到 9 GiB，其中多少屬於這類沒有逐檔紀錄，無法回推。這些會出現在保留清單，需要使用者決定。
- `config.schema.json` 對 `idle_hours`、`protected_idle_hours` 的說明仍是舊的語意，該檔不在本卡範圍。

### 現場輪次（2027-01-01 10:38Z 唯讀統計，只讀狀態檔，未執行清理）

256 個 run 暫存目錄都有收據，其中 97 個已不在 `state.json`。

| 判定 | 數量 |
|---|---|
| 卡片已關閉，可進入內容比對 | 150 |
| 卡片未關閉，整輪保留 | 94 |
| 卡片 `blocked`，較早輪次的副本可進入內容比對（v4 改為保留） | 8 |
| 仍在執行 | 4 |

### 磁碟壓力預警

門檻、重複間隔與先清順序都沒有變，`supervisor_watchdog.py` 沒有修改（95%、2 GiB、`max_load_1m` 由測試固定）。

## v2 改了什麼（已由 v3 取代，僅留作歷史；僅 `.orchestrator/scratch_cleanup.py`、`.orchestrator/test_scratch_cleanup.py` 與本檔）

入口不變：`supervisor.run_once` → `maintain_worker_scratch` → `Sweep`。

1. **共用刪除前置檢查（`_entry_protection_reason`）**：整項刪除（`consider`）與部分釋放（`release_checkouts` / `_release_worktree` / `_release_files`）在評估前及實際變更前都重核：
   - 即時重讀並驗證 `state_file` / `status_file` schema（`_refresh_runtime_truth`）；無法讀取、解析或格式錯誤一律 fail-closed 記為 `state_unknown`。
   - 僅 `TERMINAL_WORKER_STATUSES` 視為已結束；未知／空／異常 worker 狀態一律視為 `active_run`。
   - 僅 `TERMINAL_TASK_STATUSES = {"done"}` 視為已結束任務；凡在看板上且非 `done`（含 `in_progress`、`review`、`review_approved`、`blocked`、`todo`、空值或未知狀態）的任務，**保護全部輪次與全部代理的 run**（取消只保護每代理最新輪的 `_current_runs`）。
   - 每次變更前重查程序占用（`busy(refresh=True)`）、看板提及、掛載與 `lstat` 身分（`st_dev`/`st_ino`/`st_mode`/`st_mtime_ns`/`st_ctime_ns`），任一變化即放棄刪除。
2. **年齡僅決定何時開始檢查，不再解除保護**：
   - 移除 `protected_idle_hours` 到期放行 `mentioned` 與 `unsaved_git` 的分支；保留該設定鍵僅為相容 `config.schema.json`。
   - `unsaved_git` 先呼叫 `git_metadata_source_refusal` 確認 `.git` 中繼來源安全，並檢查未提交修改、未追蹤檔、忽略的非常見快取檔、`assume-unchanged`/`skip-worktree`、未推送提交與 `stash`；任何錯誤或 `GIT_NO_LAZY_FETCH` 下無法確認皆視為未保存保留。
3. **封閉整項刪除繞過無 Git 逐檔證明的路徑**：
   - `consider` 在刪除目錄前執行 `_scan_entry_safety`（不開檔、不跟隨符號連結、移除原本 `depth < 4` 的 `.git` 搜尋限制）。
   - 偵測到非 Git 專案副本（含前次部分釋放留下的頂層目錄骨架 `_project_top_dirs`）時，**禁止整項刪除**，一律延後交由 `release_checkouts` → `_release_files` 逐檔與 `--remotes=origin` 可達物件證明；受保護路徑（`in_protected_body_domain`）不開啟並保留，外部符號連結不跟隨並保留，未證明檔案保留。
   - 若所有檔案皆可證明安全，仍可完整釋放（保留早期安全釋放正例）。
   - 目錄掃描失敗、`ls-tree HEAD` 失敗、含受保護路徑或外部符號連結時一律保留（`unknown` / `protected_body` / `external_symlink`）。
4. **`_blob_id` 與中斷稽核強化**：
   - `_blob_id` 以 `O_NOFOLLOW` 開啟後複核 `fstat` 身分與總讀取位元組數。
   - `_release_files` 在刪除迴圈內加入 `try/finally` 與即時狀態 `release_state`，發生例外時於拋出前補寫 `"partial": true` 稽核列並同步更新 `copies`、`bytes`、`entries`。
   - `main()` 安裝 `SIGTERM` handler 並於單檔 `unlink` 與計數更新臨界區暫緩 `SIGTERM`（無競態窗），確保 `SIGTERM` 中斷時仍立即寫出與實際磁碟刪除數完全一致的 `"partial": true` 紀錄（不偽造 `last-report.json`，維持 `-signal.SIGTERM` 退出碼）。
   - `main()` 的 `sweep.lock` 於 `finally` 明確關閉，消除 `ResourceWarning`。
5. **磁碟壓力預警與 watchdog 界線**：保留 85% 提早告警（每 6 小時重複、30 分鐘間隔先清建置快取與 run 暫存）；`supervisor_watchdog.py` 未更動（95% 使用率、2 GiB 可用空間、`max_load_1m` 保護維持原值，並由測試固定）。

### 為什麼是 85%

取自 12/15 以來的 watchdog 紀錄，門檻到 95% 之間的時間：

| 門檻 | 提早時數 | 超過門檻的時間比例 |
|---|---|---|
| 80% | 12、35 | 90%，幾乎一直在響 |
| **85%** | 6、9、22、30 | 67% |
| 90% | 1.7、2.4、3.4、4.3、7.4 | 25% |

## 歷史異常對帳（唯讀核實，不補造歷史紀錄）

### 異常一：`inventory-before.csv:88` 與 `released.csv:17`（`run/claude2-20261231T073300Z-b5eeb5ed`，68,722,688 bytes）

- **可核實事實**：
  - 該 run 所屬任務為 `DEV-FIX-B8BE93440BB7354F`（PR `#2250`），執行者 `claude2`；`started_at=2026-12-31T07:33:00Z`、`finished_at=2026-12-31T08:02:27Z`、`status=completed`、`exit_code=0`、`worktree_activity={head_sha: 66bd7ff094be7bb1643b63b77951af2f01bd90e3, dirty_path_count: 0}`。
  - 時間軸（核對 `inventory-before.csv:88`、`ai-activity-log.jsonl`、`20270101.jsonl`）：
    - 盤點時（約 07:30Z，`idle_hours=23.5`）：任務狀態 `in_progress`，暫存共 `203` 檔 / `68,722,688` bytes，因 `recent` 保留。
    - `2027-01-01T07:43:45Z`：`Claude2` 送審 PR `#2250`（`review`）。
    - `2027-01-01T07:55:27Z`：`Codex` 退修（`reopen` / `review_finding`）。
    - `2027-01-01T07:57:45Z`：`Orchestrator` 轉為 `blocked`（`review_churn_supervisor_decision_wait`）。
    - `2027-01-01T08:02:58Z`：v1 `consider()` 未複核任務狀態，逾 24h（`idle_hours=24.1`）後以 `whole entry` 整項刪除。
    - `2027-01-01T08:10:02Z`：`Orchestrator` 裁定 v225 轉回 `in_progress`（目前 PR `#2250` head 為 `d2922149c08c53217e17167308275b83ed8c6924`）。
  - 可確認仍完整保存：Git 提交 `66bd7ff094be7bb1643b63b77951af2f01bd90e3` 及後續提交仍在遠端／本機 git 內；runtime status JSON（`.orchestrator/worker-runtime/status/claude2-20261231T073300Z-b5eeb5ed.json`，5,579 bytes）仍完整存在。
- **未知與不可恢復風險**：
  - `.orchestrator/worker-runtime/scratch/claude2-20261231T073300Z-b5eeb5ed` 已不存在。刪除前未保留 203 個檔案的逐檔清單或內容雜湊，因此無法確認其中是否有非 git 暫存紀錄／測試輸出，亦無法恢復。**列為未決歷史損失風險，不得宣稱已恢復。**

### 異常二：v1 `README.md:87`（`run/claude2-20261228T192439Z-202f5be6/baseline`，2,273 個未入帳檔案）

- **可核實事實**（唯讀檢查，未開啟任何受保護檔案內容）：
  - `baseline/` 目錄仍存在，尚餘 `3,602` 個檔案（`276,566,016` bytes，`0` 個符號連結）：
    - `3,601` 檔雜湊可對應 `--remotes=origin` 可達提交（`0` 檔不符）；
    - `1` 檔屬於受保護領域（`docs/audits/external-source-ingestion-20260913/implementation-handoff/untracked/tests/sources/test_public_source_ingestion.py.txt`），未開啟並保持原狀；
    - `tests/support/native_intake_parser_timing.py` 確認仍存在（`19,167` bytes，`0o100600`）。
  - `candidate/` 尚餘 `1` 個檔案（`8,192` bytes，受保護檔）。
  - `20270101.jsonl` 中**沒有** `202f5be6/baseline` 的任何稽核列（僅有 `08:01:49Z` 的 `run/claude2-20261228T192439Z-202f5be6/candidate`：`files=5877, kept_files=1, bytes=474697728`）。
  - **更正：** v2 用 `3,602 + 2,273 = 5,875` 對上其他 baseline 的 `5,874 + 1`。那些是別的副本，不能當成這一份的清單，只能說數量相同。
  - 該 run 已不在 `state.json`，但 `.orchestrator/worker-runtime/status/claude2-20261228T192439Z-202f5be6.json`（5,152 bytes，`exit_code=0`，任務 `DEV-FIX-B35D37E9077FD32D-DEV`）仍存在。
- **未知與未核實風險**：
  - 因刪除中途被停止且無稽核紀錄與刪除前逐檔雜湊清單，無法獨立重新證明那 `2,273` 個已消失檔案的內容全部在 git 內。**不補造歷史紀錄，原文字宣稱保留為未核實／未入帳風險。**

### 異常三：同一張卡的 13 份副本，在卡片進行中被釋放（`released.csv:8、13、14、26–35`）

- **可核實**：`DEV-FIX-B35D37E9077FD32D-DEV` 的五輪（`202f5be6`、`0a3abe7f`、`dbfb6817`、`aa964d02`、`75cdc5c4`）共 13 份、約 5.8 GiB，在 08:01:49Z 至 08:04:59Z 釋放。
  - 盤點時記為 `blocked`，但活動紀錄顯示 07:32:30Z 已改為 `in_progress`，而且 `claude-20270101T073751Z-a12e79a9` 從 07:37:51Z 跑到 08:56:10Z。**釋放時卡片在進行中、另一輪正在執行，依驗收 3 應該保留。** 這比退修指出的 10 份多 3 份。
  - 每份的稽核列都在，未比對到的檔案（每份 1 至 2 個）現在仍在原處。
  - 在那一輪的執行紀錄檔中找不到被釋放的路徑（`pg-r13-src`、`pg-r13b-src`、`pg-r14-src`、`oldjudge/`、`preflight-archives`、`202f5be6/candidate`）。紀錄檔未必含每一道指令，只能當旁證。它引用的收據（`sf-*.log`、`gaps*`、`pg-r12*`、`pg-r13b`、`pg-r14`、`reread`、`real`）都還在。
- **未知**：刪除當下的程序占用沒有寫進稽核，無法還原。v1 程式沿用最多五秒內的程序掃描，不能當成「沒有人使用」的證明。逐檔內容雜湊也沒有留下。
- 逐列對帳見 `released-reconciled.csv`（34 列）。卡片已關閉的列有封存時間為證；`/tmp` 各列查不到所屬執行。

本版會擋下這 13 份（卡片 `in_progress`）和異常一（內容無法證明）。之後每筆稽核都帶任務、卡片狀態、輪次結束時間和重查次數。

## 每日用量（`.orchestrator/metrics/supervisor-watchdog.jsonl` 每小時取樣，GiB）

| 日期 | 寫入 | 釋放 | 淨變化 | 最低可用 | 最高使用率 | 期末可用 |
|---|---|---|---|---|---|---|
| 12-26 | 25.6 | 11.8 | -13.8 | 39.60 | 83.6% | 39.60 |
| 12-27 | 34.8 | 5.4 | -29.4 | 8.79 | 96.4% | 10.24 |
| 12-28 | 14.2 | 37.8 | +23.5 | 8.95 | 96.3% | 33.79 |
| 12-29 | 19.8 | 34.4 | +14.6 | 32.49 | 86.5% | 48.36 |
| 12-30 | 41.4 | 24.5 | -16.9 | 12.97 | 94.6% | 31.44 |
| 12-31 | 41.6 | 35.7 | -5.9 | 14.37 | 94.0% | 25.59 |
| 01-01（至 12:37Z） | 33.0 | 26.7 | -6.4 | 4.19 | 98.3% | 19.23 |

這是整台主機的量，包含 Docker。上線後的成長需待合併並由 Ops 啟用後量測。

## 驗證（v4 隔離測試）

- `test_scratch_cleanup.py` 全檔 106 項，pytest 分 4 組執行，結束碼都是 0，沒有失敗、錯誤或略過；各項耗時合計 296 秒，主機負載約 17。v3 是 84 項。
- `test_supervisor_watchdog.py` 19 項、`test_supervisor_scope_injection.py` 6 項通過；`check_code_boundaries.py` 與 ruff 通過。
- **提交本檔時沒有本機完整結果：** `test_worktree_authority.py` 分三組重跑，一組已全部通過，另兩組還在跑，結果寫在 PR `#2322` 留言；`test_supervisor.py` 沒有在本機執行。兩者以 CI 為準。
- 變異測試：拿掉 42 個檢查（每次一個），41 個讓測試失敗。剩下一個是「`/tmp` 名稱沒有 run id」的判斷，拿掉後仍會被執行期間的檢查擋下，結果相同。未改動的對照組通過。
- 中斷測試：在寫清單、移離原名、刪檔、刪目錄、寫稽核的前後逐一送 SIGTERM 與 SIGKILL，消失的檔案與稽核一致，移離原名的檔案會放回。
- `1fbccf5c` 的 CI 53127330283 已完成，沒有失敗項目。本版 CI 以送審 SHA 為準。

## 驗證（v3 隔離測試，歷史）

- `test_scratch_cleanup.py` 全檔 84 項通過（直接執行）。pytest 結果與必要 CI 以送審 SHA 為準。
- `test_supervisor_watchdog.py`、`test_supervisor_scope_injection.py` 通過；`check_code_boundaries.py`、ruff、`git diff --check` 通過。
- 中斷測試：在寫清單、每次刪檔、每次刪目錄、寫稽核、移除清單的前後逐一送 SIGTERM（整項與逐檔）和 SIGKILL（逐檔）。每一點都核對消失的檔案數、位元組與稽核相同，下一次清理補完後不重複、不遺漏。
- 占用測試：不推進時鐘，在每一次刪檔或刪目錄之後讓程序進入，整項與逐檔都不再多刪一項。另有一項用真實程序與真實 `/proc`。
- 巢狀變更：改寫、新增、目錄換成外部連結、新掛載、新工作樹登記，兩種刪除方式都測。掛載變更通知另在獨立 mount namespace 以真實 bind mount 手動驗證一次。
- 變異測試：拿掉 18 個檢查（每次一個），測試都會失敗；未改動的對照組通過。
- 沒有本機重跑 `test_supervisor.py`，由 CI 執行。

## 驗證（v2 隔離測試，歷史）

- 更新三支與原驗收衝突的舊測試：`test_unsaved_git_work_is_kept_past_all_idle_thresholds`、`test_path_mentioned_by_the_board_is_kept_past_all_idle_thresholds`、`test_all_runs_of_an_open_task_are_kept_across_all_ages`。
- 新增回歸覆蓋：無 Git 副本含未證明檔／頂層未證明檔跨 `30h` 與 `80h` 及連續兩次掃描；`_guarded()` 直測與全推正例；`pytest-of-<user>/pytest-1` 巢狀非 Git 副本保留並計入 `kept["checkout_unsaved"]`；受保護檔案不開啟與外部符號連結跨 `80h`；深層巢狀 Git／非 Git 副本；途中任務狀態翻轉、`state_file`/`status_file` 損毀與非法 schema fail-closed、未知 worker 狀態；六類原負例跨 `30h` 與 `80h`；`_release_files` 途中例外、途中占用與確定性 `READY` 同步 `SIGTERM` 稽核計數一致性；`maintain_worker_scratch` 子程序端到端週期；watchdog 預設門檻固定檢查。
- 測試結果（詳見最終 commit trailers 與 PR CI）：
  - `python3 .orchestrator/test_scratch_cleanup.py`：76 passed（OK）
  - `python3 .orchestrator/test_supervisor_watchdog.py`：19 passed（OK）
  - `python3 .orchestrator/test_supervisor_scope_injection.py`：6 passed（OK）
  - `uv run pytest .orchestrator/test_supervisor.py -q`：exit 0（log 計 824 `.` / 6 `s`；在無衝突合併 `origin/dev` #2318 與最後 `_guarded` 巢狀 `kept` 計數微調前啟動，無關檔案範圍外未重跑）
  - `uv run ruff check .orchestrator/scratch_cleanup.py .orchestrator/test_scratch_cleanup.py`：All checks passed
  - `git diff --check`：通過
  - 遠端必要 CI：以本版送審 SHA 為準。

## 保留清單，請使用者決定

v1 當時的清單見 `kept.csv`（50 MiB 以上、72 項）與 `idle-volumes.csv`；目前的完整清單由程式每輪輸出，格式見「保留清單格式與對帳」。v2 起未對下列項目執行任何刪除或停止動作。

| 項目 | 佔用 | 為何保留 |
|---|---|---|
| 63 個閒置磁碟區 | 7.7 GB | 內容都是測試資料庫，但查不到是誰建立的 |
| `/tmp/dev14r10-ck` | 4.8 | 一個未推送的合併提交、一支未追蹤測試檔 |
| `/tmp/codex-scratch` | 2.8 | 設定明列排除 |
| 8 個 `combo`／`compose` 工作樹 | 約 3.7 | HEAD 是本機的試合併提交，沒有推送 |
| `/tmp` 中 4 個乾淨的工作樹（`odp-sorc-devcheck`、`oday-order-step58-*`、`oday-resume-*`、`odp_mqvb_base`） | 約 1.6 | 已推送，但不確定是否有人要用 |
| 遺留的 postgres 程序 | 每個約 0.06 | 不是本卡啟動的程式，卡片不允許停止 |
| 異常一（`b5eeb5ed`，203 檔 / 68,722,688 bytes） | 已刪 | 歷史無逐檔清單，無法確認非 git 內容是否遺失 |
| 異常二（`202f5be6/baseline`，2,273 檔） | 已刪 | 歷史無稽核紀錄與刪除前雜湊清單，無法獨立核實 |
