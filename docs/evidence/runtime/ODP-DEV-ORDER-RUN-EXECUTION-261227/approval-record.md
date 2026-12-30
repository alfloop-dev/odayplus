# dev 模擬訂單重讀第 23 至 58 步：核准紀錄

> 資料標示：**SIMULATED**。只涉及 dev 的合成訂單。
> 性質：**轉述，不是使用者簽章**。內容取自任務卡 `ODP-DEV-ORDER-RUN-EXECUTION-261227`，由 Claude 於 2026-12-26 整理。原始對話不在 repo，整理者沒有重新讀取對話核對。
> 狀態：寫這份文件時，第 23 步以後都還沒有派出。

操作步驟以[操作手冊](../ODP-DEV-ORDER-RUN-SETTLEMENT-261223/README.md)為準，這裡只記錄誰在何時核准了什麼。

## 1. 兩次核准

核准人都是蔡尚志。

| | 第一次 | 第二次 |
|---|---|---|
| 時間（UTC） | 2026-12-26T03:58:05Z | 2026-12-26T21:50:48Z |
| 時間（台北） | 2026-12-26 11:58:05 | 2026-12-27 05:50:48 |
| 對話 | Agy 對話「PR #2003 專案進度審核與合併」 | Claude 互動對話 |
| 當時問的內容 | 「另需核准：在 Dev 補回 145 筆訂單、安裝 view、結清、57 步重讀與每日證明」 | 「要不要開第 23–58 步的執行卡？我建議開，並附上正確的核准紀錄；第 24、33、53、54 步各自單獨派出」<br>「要不要先建立停止標籤？」 |
| 使用者回覆 | 「都確定」 | 「都同意」 |
| 涵蓋範圍 | 還原 145 筆、安裝 view、結清、第 1 至 57 步重讀、第 58 步每日證明 | 第 23 至 58 步改由執行卡推進、建立停止標籤 |

第二次提問列的是步驟編號，**沒有列出 run 編號**。第 2 節的 run 編號取自已審查的計畫 `reread-plan.json`（SHA-256 `d189ed9c7fcb8311d1881ebe39d3bc9e751067692b16e60415d2e07a391a2001`），不是使用者當時逐一念出的。

## 2. 本卡可以執行的範圍

只用 `seed-dev-orders-reread.yml`，ref 為 `seed-dev-data-backfill`，操作只有 `check` 與 `reread`。

以下四步會核准結清一筆原 run，各自單獨派出，理由要寫明該 run：

| 步驟 | 核准結清的 run |
|---:|---|
| 24 | `80c261e1-7dc6-49e8-b42d-6314527d5c56` |
| 33 | `9903ec60-76d5-464c-a939-b1ea1b45dd3b` |
| 53 | `a6a6ee0e-7a60-42d8-abe3-b4311658496d` |
| 54 | `4d1e4c36-fa3d-47fa-806c-c932117e5a8b` |

第 23 至 57 步的其他步驟是一般重讀，不另立核准結清紀錄。第 58 步是每日證明，要等 `ODP-DEV-ORDER-DAY-RECOVERY-261227` 的修正進入 `seed-dev-data-backfill` 後才執行。

**本卡的核准不含**以下各項，遇到時停止並另問使用者：

- 再次執行 `restore`
- 用 `recover_run_id` 復原中斷的重讀
- 計畫以外的任何 run
- 模型訓練與登錄
- staging 或 production

## 3. 更正：先前的佐證連結

第 22 步以前的寫入，`settlement_evidence` 都填 [PR #2170](https://github.com/alfloop-dev/odayplus/pull/2170)：

| Actions run | 操作 |
|---|---|
| [51905651652](https://github.com/alfloop-dev/odayplus/actions/runs/51905651652) | 還原 145 筆 |
| [51905996034](https://github.com/alfloop-dev/odayplus/actions/runs/51905996034) | 第 1 至 12 步 |
| [51931888879](https://github.com/alfloop-dev/odayplus/actions/runs/51931888879) | 第 13 至 20 步 |
| [51956941966](https://github.com/alfloop-dev/odayplus/actions/runs/51956941966) | 第 21 步 |
| [51973589226](https://github.com/alfloop-dev/odayplus/actions/runs/51973589226) | 第 22 步，結清 `d665b471-3585-43d1-bf11-b40ffe5d6292` |

這個連結不足以作為寫入的核准紀錄。PR #2170 的說明有一段「Owner Approval」，寫了核准人、時間與「都確定」，但對象是採用並合併工具分支；沒有寫當時的問題、核准寫入的範圍，也沒有結清的 run 編號。同一份說明還寫著寫入需另行核准。

**正確依據是第 1 節的第一次核准**，它涵蓋還原、結清與重讀。各次填寫的核准人與核准時間和第一次核准一致，需要更正的只有連結。

資料庫裡受影響的核准結清紀錄只有第 22 步那一筆，[check 52007763083](https://github.com/alfloop-dev/odayplus/actions/runs/52007763083) 讀回的也只有這一筆。**不撤回、不改寫**：撤回會讓 `d665b471` 變回未結清。以本節說明代替。

## 4. 之後派出時填寫的內容

| 欄位 | 內容 |
|---|---|
| `settlement_approved_by` | 蔡尚志 |
| `settlement_approved_at` | `2026-12-26T21:50:48Z` |
| `settlement_recorded_by` | 實際操作的 worker 名稱，不得與核准人相同 |
| `settlement_evidence` | 本文件的固定提交網址：`https://github.com/alfloop-dev/odayplus/blob/<完整提交 SHA>/docs/evidence/runtime/ODP-DEV-ORDER-RUN-EXECUTION-261227/approval-record.md` |
| `settlement_reason` | 步驟範圍；第 24、33、53、54 步另寫第 2 節對應的 run 編號 |

- `<完整提交 SHA>` 用本文件獨審通過並併入 `dev` 後的提交，不用分支名稱，也不再填 PR #2170。
- 本文件併入 `dev` 之前，不得派出第 23 步。
- repo 與 log 都是公開的，不要填其他個資或敏感內容。

## 5. 補充：2026-12-29 的裁定與同意

> 這一節在 `f209ffa3f12802e38ade4133ef8ab44d0135b815` 之後補上，第 1 至 4 節沒有改動。
> 性質：**轉述，不是使用者簽章**。內容取自任務卡 2026-12-29T16:39:35Z 的紀錄，由當時的 Claude 互動工作階段轉登；整理者沒有重新讀取對話核對。

| 項目 | 內容 |
|---|---|
| 時間（UTC） | 2026-12-29T16:39:04Z |
| 使用者回覆 | 「接受 33–57，同意跑第 58 步」 |
| 當時說明的偏差 | 第 33–57 步由 Agy 視窗派出而非看板 worker；第 34–52 步合成一批；每批後未重建停止標籤 |
| 當時說明的第 58 步 | 逐日重讀 2026-10-14 至 12-23 的 dev 模擬訂單，71 天約 2,500 筆、約 1.5 小時，異常即停並回報 |

- **這是事後接受**，不是事前同意。第 33–57 步的結果不重做、不撤回，偏差照實保留在 [provenance.md](provenance.md)。
- **第 58 步**只限 dev 的 SIMULATED 資料，用 `seed-dev-orders-reread.yml`，`from_step=58`、`to_step=58`，由看板 worker 單獨派出一次。派工時的核准欄位仍沿用第 4 節。
- **不含** `recover_run_id` 復原、重送第 1–57 步、模型訓練、staging 或 production。工具拒絕、要求復原、差異不為零或出現新的未結清時，停止並回報使用者。
- Orchestrator 於 2026-12-29T21:23:31Z 依此裁定，由看板 worker Claude 接續。
