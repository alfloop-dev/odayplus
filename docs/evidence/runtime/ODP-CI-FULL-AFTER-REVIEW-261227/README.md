# PR 審查通過後才跑完整檢查：第一階段證據

狀態：`ci.yml`、測試與操作手冊完成。**派工器尚未接上，這個分支不得單獨合併。**
單獨合併後沒有人會自動啟動完整檢查，PR 會停在「完整檢查尚未跑」。

基準是 `origin/dev` 的 `819c16e9bf`。操作方式見
[`docs/runbooks/dev-merge-queue.md`](../../../runbooks/dev-merge-queue.md)。

## 決定：核准流程中跑兩次完整檢查

| | PR 上的完整檢查 | 合併佇列的完整檢查 |
|---|---|---|
| 測試的提交 | PR 推送當時與 `dev` 的合併結果 | 最新 `dev`，加上排在前面的 PR，再加本 PR |
| #2185 的單元測試數 | 16404 | 16481，多出的 77 項來自 #2184 |
| 失敗時的影響 | 只有這個 PR，在排隊前就退回負責人 | PR 被踢出佇列，後面的 PR 要重建 |
| 能否代替另一次 | 不能，沒有測到新的 `dev` | 不能，失敗會拖累其他 PR，而且必要檢查也要在 PR head 上回報 |

兩次都保留。省下的是審查通過前每次推送的完整檢查。
合併佇列的條件不讀審查狀態，也沒有任何方式能設成快速檢查。

數字取自卡片紀錄：PR 執行 51983468688、merge_group 執行 51994042162。

## 做法

- 任務 PR 的第一次執行只跑快速檢查。對同一次執行按 **Re-run all jobs**，就跑完整檢查。
- 快速檢查時，三個必要檢查會改名為 `orchestrator (full checks not run)` 等名稱。原名沒有回報，GitHub 就不讓 PR 進佇列。
- 同時在該提交發布 `full-checks-requested` 狀態：`pending` 表示完整檢查尚未跑，`success` 只表示已經啟動。
- 新提交沒有舊提交的檢查、狀態或核准，會從快速檢查重新開始。
- 快速檢查執行的指令與完整檢查的原步驟是同一份文字，用 YAML 別名引用。

改名用 `strategy`，不能用 `name:`。GitHub 對被略過的工作不會展開名稱，
只含工具類改動的合併佇列會因此缺少 `product-e2e-gate`，整個佇列都合不進去。
實例：本專案執行 53031135255 列出 `orchestrator-shard (${{ matrix.shard }})`；
公開專案 valhalla 執行 52962293139 列出 `publish ${{ needs.check_version.outputs.version }}`。

## 修改前後對照

| 事件 | 產品範圍的測試工作 | 只含工具類改動 |
|---|---:|---:|
| 任務 PR 第一次執行 | 24 → 2 | 11 → 0 |
| 任務 PR 重新執行全部工作 | 24 → 24 | 11 → 11 |
| 其他 PR、merge_group、push、手動觸發 | 24 → 24 | 11 → 11 |

[`job-selection.json`](job-selection.json) 是完整清單，由兩版 `ci.yml` 自己的條件算出。
九個測試工作除了 `if`，步驟、指令、分片、環境與逾時都和修改前相同。必要檢查沒有移除任何步驟。

快速檢查另外在 `orchestrator` 與 `product` 內執行下列項目，不含任何 pytest、資料庫、瀏覽器、相依套件稽核或效能檢查：

- 程式邊界、評分預設值、需求成員、詞彙、設定接線、工具與產品程式的 `ruff`；
- 全專案機密掃描；
- 產品範圍再加 `product-api-contract` 與 `product-node`。

以產品 PR 執行 53020471557 的實際時間計算，完整檢查共 263 分鐘機器時間。
同一次執行中，快速階段會用到的七個工作共 5.5 分鐘；`orchestrator` 內新增的檢查約再加 2 分鐘。後者是估計，尚未在 GitHub 上量測。

## 與派工器的狀態約定（第二階段依此實作）

以現行 `task_pr_ci_status` 與 `_review_pr_failed_ci_facts` 餵入各種檢查組合，實際結果如下：

| 送審提交的狀態 | 現行判讀 | 現行行為 | 第二階段要做的事 |
|---|---|---|---|
| 快速檢查通過，完整檢查尚未跑 | `pending` | 派審查者；可記 `pre_review`；`approve` 被拒 | 有本提交的 `pre_review` 時，啟動一次完整檢查 |
| 快速檢查失敗 | `failure` | 停派，**但不會退回負責人**，因為 `full-checks-requested` 仍是 pending | `_review_pr_failed_ci_facts` 比照 `task-review-gate` 排除這個狀態 |
| 完整檢查執行中 | `pending` | 不派 | 不變，不重複啟動 |
| 完整檢查通過 | `success` | 派審查者正式核准 | 不變 |
| 完整檢查失敗 | `failure` | `recover_failed_ci_review_prs` 退回負責人 | 不變 |

- **審查通過的訊號**沿用 `pre_review`。它的定義就是「已完成獨立審查且沒有問題」，並綁定送審提交；重新送審後舊紀錄自動失效。發現問題時審查者用 `reopen`，不會觸發完整檢查。正式 `approve` 仍要求完整檢查成功。
- **觸發入口**是 `dispatch_engine.py` 的審查派工。條件全部成立才呼叫 GitHub 重新執行全部工作：PR 仍開啟且 head 等於送審提交、`pre_review` 有效、`full-checks-requested` 為 pending、該 head 最新一次 `pull_request` 執行已完成且成功。同一 head 只啟動一次，先寫入紀錄再呼叫。
- 只看檢查名稱不足以判斷是否要啟動。重新執行後，舊的 `(full checks not run)` 檢查可能仍列在 PR 上，所以要看狀態。

## 本機測試

2026-12-31 在 `66c6923e33` 的 `ci.yml` 與測試上執行，涵蓋讀取 `ci.yml` 的主要測試檔。
反例測試先對舊版 `ci.yml` 執行：93 項中 92 項失敗；對新版 93 項全部通過。

| 測試檔 | 執行 | 失敗 |
|---|---:|---:|
| `tests/tooling/test_ci_product_parallel.py` | 451 | 0 |
| `tests/tooling/test_ci_orchestrator_parallel.py` | 56 | 0 |
| 合併佇列政策、分片、staging IaC、變更範圍、相依稽核、基礎、發布安全，共 7 檔 | 263 | 11 |
| 自動發布與部署流程，共 3 檔 | 579 | 0 |
| E2E 啟動、發布門檻登錄、評分預設值，共 3 檔 | 336 | 0 |
| `tests/security/test_supply_chain_security_gate.py` | 37 | 0 |

- 11 項失敗都來自下方第 1 項的三個檔案。在獨立工作目錄套用 `out-of-scope-pins.patch` 後，三檔共 135 項全部通過。
- 發布門檻登錄有 2 項、供應鏈有 1 項第一次執行失敗，原因是工作目錄沒有安裝 Node 套件。`npm ci` 後單獨重跑這 3 項，全部通過；表內是重跑後的結果。
- `check_code_boundaries.py` 與 `check_config_wiring.py` 通過。

## 尚未完成

1. **三個測試檔需要擴大可改範圍。** 它們逐字固定 `ci.yml` 的條件，不在第一階段允許的路徑內，目前在這個分支會失敗。所需修改在 [`out-of-scope-pins.patch`](out-of-scope-pins.patch)，尚未套用：
   - `tests/contract/test_merge_queue_batch_policy.py`
   - `tests/tooling/test_staging_iac_ci_collection.py`
   - `delivery_toolchain/governance/test_classify_change_review_scope.py`
2. 第二階段的派工器接線與測試。
3. 在 GitHub 上實際確認檢查名稱。本卡自己的 PR 會先走快速檢查，再走完整檢查；若名稱與預期不同，PR 會合不進去，不會誤放行。
4. 產品 PR 走完快速檢查、審查、完整檢查、合併佇列的真實紀錄，要等合併後從正常交付的 PR 取得。

沒有修改 GitHub 組織、ruleset 或分支保護設定，也沒有取消任何執行中的工作。
