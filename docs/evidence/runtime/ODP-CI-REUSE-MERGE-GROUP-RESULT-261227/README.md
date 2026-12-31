# dev push 沿用合併佇列 CI 結果：合併前證據

狀態：程式與離線驗證完成。**合併後的真實 dev push 收證尚未進行**，在那之前不能宣稱驗收全部通過。

操作方式見 [`docs/runbooks/dev-merge-queue.md`](../../../runbooks/dev-merge-queue.md)。
判定規則在 `delivery_toolchain/governance/verify_ci_product_jobs.py`。
部分做法移植自 Codex 的離線補丁 `ci29.patch`（基準 `841b717c`，七個檔案在該基準後都沒有變動）。

## 與離線補丁的差異

- 判定只在 `change-scope` 做一次。三個必要檢查只核對「應略過的工作全部略過」，不再各自查 GitHub，避免判定成立後因查詢失敗而變紅。
- 自動發布工作的名稱不變。部署前以同一個 SHA 重新找出並核對 merge_group，不依賴寫在工作名稱裡的標記。
- `orchestrator-shard` 有自訂名稱，被略過時 GitHub 可能列出未展開的名稱，因此兩種寫法都接受。
- 手動觸發沒有 `before` 可比對，原本會在保護路徑檢查失敗，已補上。
- 紀錄同時寫明 run id 與 attempt。
- 證明步驟本身失敗時不會讓 `change-scope` 變紅，也不採用它的輸出，所以會跑完整檢查，而不是略過分片。

## 以真實資料重播

2026-12-31 讀取最近 60 次 dev push 與各自的 merge_group，用本版函式重新判定。只讀取，沒有重跑或取消任何執行。

| 結果 | 次數 |
|---|---:|
| 可沿用，產品範圍 | 35 |
| 可沿用，只含工具類改動 | 18 |
| 退回完整檢查，merge_group 略過了 push 需要的產品工作 | 7 |

`github-runs.json` 保存其中兩組的必要欄位，測試直接讀取：

| 提交 | push | merge_group | 判定 |
|---|---|---|---|
| `2d6dc668` | 52058835829 | 52049559613/1 | 可沿用 |
| `841b717c`（#2204） | 52075069120 | 52071315814/1，結論成功但略過產品工作 | 退回完整檢查 |

2026-12-31T17:31Z 又以目前的程式直接向 GitHub 查這兩個提交，結果與上表相同。
`841b717c` 的拒絕訊息列出被略過的九項產品工作與 `product-e2e-gate`。

## 修改前後的工作數

以兩版 `ci.yml` 自己的條件計算會啟動的測試工作（含分片）。每個工作的測試指令、分片與逾時設定都沒有改變。

| 事件 | 產品範圍 | 只含工具類改動 |
|---|---|---|
| pull_request | 24 → 24 | 11 → 11 |
| merge_group | 24 → 24 | 11 → 11 |
| push 到 main | 24 → 24 | 11 → 11 |
| push 到 dev，不可沿用 | 24 → 24 | 11 → 11 |
| push 到 dev，沿用 | 24 → 0 | 11 → 0 |

[`job-selection.json`](job-selection.json) 是完整清單，比較對象是 `origin/dev` 的 `678bc1cbe8d2`。
內容包括各事件啟動的工作與分片，以及每個測試工作的步驟、測試指令與逾時。
除了 `if` 與 `needs`，九個測試工作的定義與修改前完全相同。

## 本機測試

2026-12-31T17:31Z 開始，六檔一次執行，已包含 `origin/dev` `678bc1cbe8d2`。實跑 781、略過 0、失敗 0，結束碼 0。

| 測試檔 | 實跑數 |
|---|---:|
| `tests/release/test_automatic_dev_deployment.py` | 232 |
| `tests/tooling/test_ci_product_parallel.py` | 370 |
| `tests/tooling/test_ci_orchestrator_parallel.py` | 44 |
| `tests/contract/test_merge_queue_batch_policy.py` | 93 |
| `delivery_toolchain/governance/test_classify_change_review_scope.py` | 18 |
| `tests/tooling/test_staging_iac_ci_collection.py` | 24 |

## 分鐘數（修改前的實測）

| push | 範圍 | 執行機合計 | 其中沿用後仍會執行的工作 | 從開始到結束 |
|---|---|---:|---:|---:|
| 52987696528 | 產品 | 248.6 | 1.5 | 61.6 |
| 52981099682 | 工具類 | 58.5 | 1.2 | 18.4 |

沿用後的實際分鐘數要等合併後才量得到。

## 合併時機（驗收 7，尚待 Supervisor 在合併前處理）

使用者同意的原紀錄是看板 2026-12-31T16:24:36Z 的 `dependency_update`，由 Claude 互動工作階段轉登，紀錄本身註明「是轉述，不是使用者簽章」：

> 使用者在 odayplus 主機的對話看過說明後回覆「都做」，包含讓本卡提前開工、解除對 ODP-STAGING-ADMISSION-P10-20261226 的等待。

> 原「等 #2180 候選」一項改為：合併前確認進行中的 staging 部署使用固定發行分支，不依賴 dev 直接派送。

這段紀錄寫的是提前開工與解除等待，**沒有寫明同意提前合併**，因此不把它當成合併同意。

2026-12-31T17:31Z 查得最近一次 staging 部署 run 52926530398 使用固定發行分支 `release/odp-b1a6430c0ab1`，已取消，當時沒有進行中的 staging 部署。
ODP-STAGING-ADMISSION-P10-20261226 仍是 `blocked`，等待使用者決定是否再發。合併前要重新查一次。

## 合併後待補

- push 與 merge_group 的 run id、是否沿用、自動部署是否觸發、前後分鐘數。
- 若那次 push 退回完整檢查，照實記錄，再等下一次符合條件的 push。
- 手動觸發在 `--ref dev` 是否可用。`main` 是預設分支，目前那一版還沒有這個觸發條件。
