# dev 模擬訂單重讀第 23 至 58 步：執行收據

> 資料標示：**SIMULATED**。只涉及 dev 的合成訂單。
> 性質：第 1 至 8 節是 2026-12-29 事後唯讀收證。只讀 GitHub Actions 日誌、git 與任務卡，沒有觸發 workflow、沒有連線 dev、沒有變更停止標籤。
> 狀態：第 1 至 8 節寫於第 58 步派出之前，內容保留當時的狀態。**第 58 步已完成並讀回，第 1 至 58 步全部完成、未結清 0 筆**，見第 9 節。獨審與母卡回寫尚未完成。

核准依據見 [approval-record.md](approval-record.md)，操作規則見[操作手冊](../ODP-DEV-ORDER-RUN-SETTLEMENT-261223/README.md)。逐步的完整欄位在 [run-receipts.json](run-receipts.json)；核准人姓名不在本次兩份檔案重複列出。

## 1. 結論

- 第 23 至 57 步共 35 步、21,610 筆，全部重讀成功，日誌沒有 `SKIP`、`PAUSED`、`FAILED` 或 `SETTLEMENT_REFUSED`，也沒有使用 `recover_run_id`。
- 未結清由 70 筆降到 0 筆。最後一次唯讀 [check 52187437923](https://github.com/alfloop-dev/odayplus/actions/runs/52187437923/job/161379303196)（2026-12-27T23:23Z）讀回：未結清 0、第 1 至 57 步完成、`next_step=58`。
- 這個 0 筆是 **2026-12-27T23:23Z 當時**的狀態。之後的每日餵送還沒有用 check 讀回（第 6 節）。
- 停止標籤目前不存在，不符合本卡「批次結束後立刻重建」的條件（第 5 節第 2 項）。

> **2026-12-29 補查**：實際派出者、停止標籤的刪除時間與合批來源已查到，見 [provenance.md](provenance.md)。第 4、5、8 節寫「無法確認」的相關項目以該文件為準；本文件的數值沒有改動。

## 2. 逐批收據

八批的實際 attempt 都是 1，工具版本都是 `seed-dev-data-backfill` 的 `0df15c8181e447b9f90a3029dc49571185664ee7`，`gate` 都是 `RESULT: OK (gate)`，`offline-check` 都是略過（手動觸發時本來就不執行）。時間為 UTC、2026 年，取自 run job 起訖。

| 步驟 | Actions run / attempt | run job | 起訖 | 筆數 | RESULT | 未結清 | 記錄人 |
|---|---|---|---|---:|---|---|---|
| 23 | [52046734122](https://github.com/alfloop-dev/odayplus/actions/runs/52046734122) / 1 | [160929295059](https://github.com/alfloop-dev/odayplus/actions/runs/52046734122/job/160929295059) | 12-27 02:54 → 12-27 04:22 | 3,902 | `RESULT: OK (steps 23-23 complete)` | 70 → 69 | Antigravity2 |
| 24 | [52065075871](https://github.com/alfloop-dev/odayplus/actions/runs/52065075871) / 1 | [160986883604](https://github.com/alfloop-dev/odayplus/actions/runs/52065075871/job/160986883604) | 12-27 05:51 → 12-27 07:01 | 3,131 | `RESULT: OK (steps 24-24 complete)` | 69 → 68 | Antigravity2 |
| 25–32 | [52075386737](https://github.com/alfloop-dev/odayplus/actions/runs/52075386737) / 1 | [161021767671](https://github.com/alfloop-dev/odayplus/actions/runs/52075386737/job/161021767671) | 12-27 07:39 → 12-27 09:52 | 4,455 | `RESULT: OK (steps 25-32 complete)` | 68 → 60 | Antigravity2 |
| 33 | [52149214353](https://github.com/alfloop-dev/odayplus/actions/runs/52149214353) / 1 | [161256211264](https://github.com/alfloop-dev/odayplus/actions/runs/52149214353/job/161256211264) | 12-27 18:02 → 12-27 18:37 | 1,363 | `RESULT: OK (steps 33-33 complete)` | 60 → 59 | Antigravity |
| 34–52 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359) / 1 | [161272940447](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359/job/161272940447) | 12-27 18:45 → 12-27 21:43 | 5,915 | `RESULT: OK (steps 34-52 complete)` | 59 → 40 | Antigravity |
| 53 | [52176440821](https://github.com/alfloop-dev/odayplus/actions/runs/52176440821) / 1 | [161343809724](https://github.com/alfloop-dev/odayplus/actions/runs/52176440821/job/161343809724) | 12-27 21:48 → 12-27 21:59 | 335 | `RESULT: OK (steps 53-53 complete)` | 40 → 39 | Antigravity |
| 54 | [52178005892](https://github.com/alfloop-dev/odayplus/actions/runs/52178005892) / 1 | [161348754726](https://github.com/alfloop-dev/odayplus/actions/runs/52178005892/job/161348754726) | 12-27 22:02 → 12-27 22:10 | 293 | `RESULT: OK (steps 54-54 complete)` | 39 → 38 | Antigravity |
| 55–57 | [52179488284](https://github.com/alfloop-dev/odayplus/actions/runs/52179488284) / 1 | [161353473242](https://github.com/alfloop-dev/odayplus/actions/runs/52179488284/job/161353473242) | 12-27 22:14 → 12-27 23:19 | 2,216 | `RESULT: OK (steps 55-57 complete)` | 38 → 0 | Antigravity |

SECTION6 五項在 35 步都是 0：`new_unsettled_runs`、`targets_still_unsettled`、`original_runs_changed`、`order_clocks_changed`、`approvals_changed`。

**訂單時鐘**：每一步前後的 `order_clocks` 都是 34,451 筆，摘要都是 `f7830e0b7eb09e5f38973ab53579382cc3d7c12968fc2c14849f584378d94984`，與三次 check 相同。

**批次之間沒有其他變動**：前一次讀回的未結清清單、核准紀錄與 5 筆原 run 摘要，與下一次開始時逐項相同。

三次相關的唯讀 check：

| check run / attempt | 讀回時間 | 完成步驟 | next_step | 未結清 | 145 筆來源訂單 |
|---|---|---|---:|---:|---|
| [52045087101](https://github.com/alfloop-dev/odayplus/actions/runs/52045087101) / 1 | 12-27 02:37 | 1–22 | 23 | 70 | 缺 0、內容不同 0 |
| [52059073485](https://github.com/alfloop-dev/odayplus/actions/runs/52059073485) / 1 | 12-27 04:58 | 1–23 | 24 | 69 | 缺 0、內容不同 0 |
| [52187437923](https://github.com/alfloop-dev/odayplus/actions/runs/52187437923) / 1 | 12-27 23:23 | 1–57 | 58 | 0 | 缺 0、內容不同 0 |

三次的 `unsettled_not_in_plan` 與 `planned_but_not_recorded` 都是空的。

## 3. 核准對應

最後一次 check 讀回 5 筆核准結清，都沒有撤回。本卡新增的 4 筆，重讀 run 與該步收據的 `run_id` 相同，佐證都是 `f209ffa3f12802e38ade4133ef8ab44d0135b815` 的 approval-record.md 固定網址，核准時間都是 `2026-12-26T21:50:48Z`，核准人與 approval-record.md 第 4 節相同。

| 步驟 | 結清的原 run | 重讀 run | 記錄時間（UTC） | 記錄人 |
|---:|---|---|---|---|
| 24 | `80c261e1-7dc6-49e8-b42d-6314527d5c56` | `19788bb4-ac99-4c49-8650-70684024183e` | 12-27 07:01:37 | Antigravity2 |
| 33 | `9903ec60-76d5-464c-a939-b1ea1b45dd3b` | `dd967188-1dd4-4a14-8d63-fa9c40b1790d` | 12-27 18:37:13 | Antigravity |
| 53 | `a6a6ee0e-7a60-42d8-abe3-b4311658496d` | `f485cd87-4734-4f93-be9f-a4b325cca817` | 12-27 21:59:45 | Antigravity |
| 54 | `4d1e4c36-fa3d-47fa-806c-c932117e5a8b` | `783e370e-dec5-4fde-b9f8-18c4a25be981` | 12-27 22:10:23 | Antigravity |

第 5 筆是第 22 步的 `d665b471-3585-43d1-bf11-b40ffe5d6292`，不屬於本卡這次執行，內容未變；佐證連結的更正見 approval-record.md 第 3 節。

四步都是單獨派出，理由都寫明對應的 run。其餘 31 步沒有帶入任何核准結清對象。

## 4. 第 34 至 52 步：實際批次與預告不同

- **日誌明載**：實際只有一批。[52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359) 的輸入是 `from_step=34`、`to_step=52`，確認字串是 `reread 34-52`，19 步依序完成。
- **預告**：任務卡的批次是 34–42 與 43–52 兩批，2026-12-27T18:09Z 的卡上紀錄仍這樣寫。但 18:02Z 派出第 33 步的紀錄已寫「完成後接續 34-52」。
- **影響**：合併後不含第 24、33、53、54 步，沒有超出核准的步驟範圍；中間也沒有略過逐步核對。它仍偏離任務卡指定的批次，卡上**沒有寫明合併的理由或同意者**。補查找到理由，仍沒有找到同意，見 [provenance.md](provenance.md) 第 4 節。
- 筆數實際為 5,915，卡上預估 5,921。差 6 筆在第 52 步（計畫 262、實際 256）；日誌沒有說明原因。

## 5. 缺證與偏差

1. **next_step**：`reread` 成功時不印 `next_step`。日誌明載的只有三次 check 的 23、24、58。其他批次的下一步是推算：該批最後一步有 `DONE`，而且工具發現前面有未完成步驟就會拒絕，下一批都正常開始。
2. **停止標籤**：2026-12-29T05:27Z 查詢，`seed-dev-orders-reread-stop` 不存在。每批 `gate` 通過，表示派出當時標籤也不存在。卡上沒有任何一批結束後重建標籤的紀錄，這次也沒有找到其他證據，所以不能認定曾重建。本次指示不得修改標籤，因此只回報。補查：2026-12-27T02:34:12Z 刪除後沒有重建，見 [provenance.md](provenance.md) 第 3 節。
3. **記錄人是否為實際操作者**：九次執行的 GitHub 觸發帳號相同，無法用來分辨 worker。第 24 步與 25–32 批有 Antigravity2 自己的卡上紀錄；第 23 步沒有查到這樣的紀錄。第 33 步起的記錄人填 `Antigravity`，卡上的派出紀錄則由 Orchestrator 寫入，無法由現有證據確認實際操作者。補查：第 23 步由 worker Antigravity2 派出，第 33 步起由 Agy 互動對話派出，見 [provenance.md](provenance.md) 第 2 節。
4. **第 27、28 步**：第 27 步結清 2 筆，第 28 步結清 0 筆。第 28 步的對象 `2026-05-01__2026-05-08` 落在第 27 步的視窗內，已先被結清；第 28 步仍完整重讀，`targets_still_unsettled` 為 0。
5. **第 23、24 步筆數**：各比計畫多 145 筆。數量與先前還原的 145 筆來源訂單相同，那些訂單的日期也在這兩個視窗內；這是推算，日誌沒有逐筆列出。第 54 步比計畫多 2 筆，日誌沒有說明原因。
6. **時鐘基準**：開卡時的 [check 52007763083](https://github.com/alfloop-dev/odayplus/actions/runs/52007763083) 是 34,407 筆、摘要不同。差 44 筆，與 12-27 每日餵送 [52043040576](https://github.com/alfloop-dev/odayplus/actions/runs/52043040576) 載入的 44 筆相同。摘要不能證明原有 34,407 筆在那段期間未變；第 23 步起的不變則有逐步比對。
7. **更正卡上紀錄**：25–32 批的 run job 由 07:39:05Z 開始，卡上寫 07:37:14Z。最後一次 check 的卡上紀錄寫「由原 92 筆歸零」；92 是手冊的推算值，本卡日誌能證明的是 70 → 0。

## 6. 第 58 步停止原因與剩餘工作

> 本節是第 58 步派出之前的狀態，後續見第 9 節。

第 58 步是每日證明，**沒有派出**。2026-12-29 查證，前置仍未滿足：

- 修正同一營業日多次中斷的工具提交 `448d9e2cd8771cae7c01e960864c12343757c9fd` 不在 `seed-dev-data-backfill`（目前 `78fa167d143d55c507f7711c69c483ee0aa27e5c`）。該分支自執行版本 `0df15c8181` 以來只多了每日餵送的 tick 檔。
- 對應的文件 [PR #2195](https://github.com/alfloop-dev/odayplus/pull/2195) 尚未合併，`task-review-gate` 為失敗；`ODP-DEV-ORDER-DAY-RECOVERY-261227` 仍在進行中。文件 PR 合併不等於工具已進入 seed 分支，兩者要分開確認。
- 再查：後續工具提交 `887515ea969e40ca783013206d67f0d584d56f78` 也不在該分支，第 58 步維持禁止執行。

最後一次 check 之後又有兩次每日餵送成功：[52208063752](https://github.com/alfloop-dev/odayplus/actions/runs/52208063752)（45 筆）與 [52431568936](https://github.com/alfloop-dev/odayplus/actions/runs/52431568936)（38 筆）。它們的收據都是 `SUCCEEDED`、對帳成功，但是否結清尚未由 check 讀回。

接回順序：

1. 工具修正經獨審並實際進入 `seed-dev-data-backfill`。
2. 重新核對原授權、既有 run、停止標籤與其他載入，再單獨派出第 58 步。
3. 以 check 讀回，確認未結清 0 筆，再依原卡永久刪除停止標籤。
4. 補上第 58 步收據，交獨審。
5. 回寫 `ODP-PRODUCTION-MODEL-REGISTRY-001`。本卡不執行訓練、登錄或其核准。

未結清 0 筆不代表模型可以訓練，合格筆數要另外盤點。

## 7. 逐步明細

時間、對帳、隔離數、五項差異與結清的 run 在 [run-receipts.json](run-receipts.json)。每一步的 `status` 都是 `SUCCEEDED`、`reconciled=true`、`quarantined_count=0`、`sink_delete_drift=0`。視窗為 UTC，含起不含迄。

| 步驟 | Actions run | 類型 | 視窗 | 筆數 | 未結清 | 重讀 run_id |
|---:|---|---|---|---:|---|---|
| 23 | [52046734122](https://github.com/alfloop-dev/odayplus/actions/runs/52046734122/job/160929295059) | 一般重讀 | 2026-02-23 → 2026-03-16 | 3,902 | 70 → 69 | `7c76d1da-5ded-4909-91d5-4e8b678d6716` |
| 24 | [52065075871](https://github.com/alfloop-dev/odayplus/actions/runs/52065075871/job/160986883604) | 核准結清 | 2026-02-26 → 2026-03-12 | 3,131 | 69 → 68 | `19788bb4-ac99-4c49-8650-70684024183e` |
| 25 | [52075386737](https://github.com/alfloop-dev/odayplus/actions/runs/52075386737/job/161021767671) | 一般重讀 | 2026-03-15 → 2026-04-05 | 875 | 68 → 67 | `b769faaf-5cf6-4f9c-8202-983ae090f31f` |
| 26 | [52075386737](https://github.com/alfloop-dev/odayplus/actions/runs/52075386737/job/161021767671) | 一般重讀 | 2026-04-04 → 2026-04-25 | 897 | 67 → 66 | `f7b9c1c7-3409-4923-8d2d-fb107847218a` |
| 27 | [52075386737](https://github.com/alfloop-dev/odayplus/actions/runs/52075386737/job/161021767671) | 一般重讀 | 2026-04-24 → 2026-05-15 | 916 | 66 → 64 | `24fdad62-7078-4be1-ba8d-d3160eb988e4` |
| 28 | [52075386737](https://github.com/alfloop-dev/odayplus/actions/runs/52075386737/job/161021767671) | 一般重讀 | 2026-05-01 → 2026-05-09 | 349 | 64 → 64 | `bfba13b4-4db7-490c-a387-9ea673d06423` |
| 29 | [52075386737](https://github.com/alfloop-dev/odayplus/actions/runs/52075386737/job/161021767671) | 一般重讀 | 2026-05-08 → 2026-05-16 | 352 | 64 → 63 | `28c87e51-39bf-4b72-bc6f-9a7b36c1fec5` |
| 30 | [52075386737](https://github.com/alfloop-dev/odayplus/actions/runs/52075386737/job/161021767671) | 一般重讀 | 2026-05-15 → 2026-05-23 | 353 | 63 → 62 | `355e0af4-89eb-4bf5-90fd-03e4a1998fbc` |
| 31 | [52075386737](https://github.com/alfloop-dev/odayplus/actions/runs/52075386737/job/161021767671) | 一般重讀 | 2026-05-22 → 2026-05-30 | 356 | 62 → 61 | `ef45aafa-a4a7-443c-b432-1c246a8dbc8a` |
| 32 | [52075386737](https://github.com/alfloop-dev/odayplus/actions/runs/52075386737/job/161021767671) | 一般重讀 | 2026-05-29 → 2026-06-06 | 357 | 61 → 60 | `2377c698-a229-498d-81b7-fd194adf3ce6` |
| 33 | [52149214353](https://github.com/alfloop-dev/odayplus/actions/runs/52149214353/job/161256211264) | 核准結清 | 2026-05-01 → 2026-06-01 | 1,363 | 60 → 59 | `dd967188-1dd4-4a14-8d63-fa9c40b1790d` |
| 34 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359/job/161272940447) | 一般重讀 | 2026-06-05 → 2026-06-13 | 356 | 59 → 58 | `7667d3b8-a549-416e-91e8-31d0faf09517` |
| 35 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359/job/161272940447) | 一般重讀 | 2026-06-12 → 2026-06-20 | 356 | 58 → 57 | `181be174-c367-4406-9ba3-c6e4cd8bf580` |
| 36 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359/job/161272940447) | 一般重讀 | 2026-06-19 → 2026-06-27 | 353 | 57 → 56 | `0c7f61e4-2070-4b40-b248-9325ee28e729` |
| 37 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359/job/161272940447) | 一般重讀 | 2026-06-26 → 2026-07-04 | 354 | 56 → 55 | `f8d58c48-d955-420f-a7cf-498b7379ab22` |
| 38 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359/job/161272940447) | 一般重讀 | 2026-07-03 → 2026-07-11 | 355 | 55 → 54 | `840dee28-02bb-475d-b796-6a37fc1f1e88` |
| 39 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359/job/161272940447) | 一般重讀 | 2026-07-10 → 2026-07-18 | 351 | 54 → 53 | `c76db738-7a18-47ac-9194-d95d6704db63` |
| 40 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359/job/161272940447) | 一般重讀 | 2026-07-17 → 2026-07-25 | 338 | 53 → 52 | `4751f6f3-10e1-48e9-a006-d808a23d5eba` |
| 41 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359/job/161272940447) | 一般重讀 | 2026-07-24 → 2026-08-01 | 333 | 52 → 51 | `be83a466-4155-4efc-85a9-d23045f37fbe` |
| 42 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359/job/161272940447) | 一般重讀 | 2026-07-31 → 2026-08-08 | 319 | 51 → 50 | `dd956dc4-1454-41f2-bc02-fed41a792c27` |
| 43 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359/job/161272940447) | 一般重讀 | 2026-08-07 → 2026-08-15 | 317 | 50 → 49 | `37d7a596-904d-459e-9110-42acba8df7b7` |
| 44 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359/job/161272940447) | 一般重讀 | 2026-08-14 → 2026-08-22 | 303 | 49 → 48 | `816f3b97-811d-40ab-bfb0-21c38fff9023` |
| 45 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359/job/161272940447) | 一般重讀 | 2026-08-21 → 2026-08-29 | 300 | 48 → 47 | `710c4543-6be3-43fd-b24d-374f6ed86dcc` |
| 46 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359/job/161272940447) | 一般重讀 | 2026-08-28 → 2026-09-05 | 289 | 47 → 46 | `8c7881a4-1090-401a-a1b9-95adfa44fde2` |
| 47 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359/job/161272940447) | 一般重讀 | 2026-09-04 → 2026-09-12 | 285 | 46 → 45 | `5f17200c-9afd-4320-b73b-e3ef891cda4e` |
| 48 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359/job/161272940447) | 一般重讀 | 2026-09-11 → 2026-09-19 | 272 | 45 → 44 | `64066609-d65a-46cd-a15c-c37febac757b` |
| 49 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359/job/161272940447) | 一般重讀 | 2026-09-18 → 2026-09-26 | 269 | 44 → 43 | `6a3796d9-04a9-4fb6-a134-949ea9e6b515` |
| 50 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359/job/161272940447) | 一般重讀 | 2026-09-25 → 2026-10-03 | 256 | 43 → 42 | `0930a9fb-a58a-4643-8c87-ba63158382e2` |
| 51 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359/job/161272940447) | 一般重讀 | 2026-10-02 → 2026-10-10 | 253 | 42 → 41 | `69d719f8-417e-4b67-b9b8-c19b1e8bb990` |
| 52 | [52154429359](https://github.com/alfloop-dev/odayplus/actions/runs/52154429359/job/161272940447) | 一般重讀 | 2026-10-09 → 2026-10-17 | 256 | 41 → 40 | `ab2dd356-8545-4165-b47d-f1667c1e2433` |
| 53 | [52176440821](https://github.com/alfloop-dev/odayplus/actions/runs/52176440821/job/161343809724) | 核准結清 | 2026-10-14 → 2026-10-23 | 335 | 40 → 39 | `f485cd87-4734-4f93-be9f-a4b325cca817` |
| 54 | [52178005892](https://github.com/alfloop-dev/odayplus/actions/runs/52178005892/job/161348754726) | 核准結清 | 2026-10-16 → 2026-10-24 | 293 | 39 → 38 | `783e370e-dec5-4fde-b9f8-18c4a25be981` |
| 55 | [52179488284](https://github.com/alfloop-dev/odayplus/actions/runs/52179488284/job/161353473242) | 一般重讀 | 2026-10-23 → 2026-11-12 | 600 | 38 → 37 | `28e16013-f682-42b7-8276-a73ad76d41e5` |
| 56 | [52179488284](https://github.com/alfloop-dev/odayplus/actions/runs/52179488284/job/161353473242) | 一般重讀 | 2026-11-11 → 2026-12-10 | 1,043 | 37 → 12 | `aca5c412-0cee-47d2-b89b-ac143afd5c3e` |
| 57 | [52179488284](https://github.com/alfloop-dev/odayplus/actions/runs/52179488284/job/161353473242) | 一般重讀 | 2026-12-09 → 2026-12-24 | 573 | 12 → 0 | `50e76468-6884-4a11-ac7a-88cc6c7cb86e` |

查核方式：開啟該步的 run job 日誌，搜尋 `step <步驟>` 可看到 `START`、前後各四項 `SECTION6`、`SECTION6 diff` 與 `DONE`；`ODP_BACKFILL_RECEIPT` 是重讀收據，`RESULT` 是該批結果。也可用 `gh run view <run> --repo alfloop-dev/odayplus --log` 取得全文。

## 8. 原始日誌來源與送審交接（2026-12-29 補充）

前一次獨審因 GitHub API 回應 HTTP 403 而讀不到日誌，沒有完成；那次退回不是核准，也不是內容缺陷。原始日誌與 job 資料保留在任務卡 2026-12-29T06:44Z 裁定所列的目錄，檔名為 `<run>.log` 與 `<run>.json`。原始檔不放進公開倉庫，這裡只列日誌的 SHA-256。

| Actions run | 內容 | 日誌 SHA-256 |
|---|---|---|
| 52007763083 | check，開卡時基準 | `a357a1b77e7de6f111731925c083a793e89e74643c95c32173b789705a453b17` |
| 52045087101 | check，第 23 步前 | `fc3e0f3386cda6a8daab2734cfdcab637d68cc918a42d66821810e31f9527f41` |
| 52046734122 | 第 23 步 | `68742a1f27b6aa270bf8784de982d44b12df9297deb20829411fd4f59e1d03df` |
| 52059073485 | check，第 23 步後 | `2059b3f1c1025d52ba16d9d9570fed634dac8e5e7743bcbb6075f97d5a266f46` |
| 52065075871 | 第 24 步 | `3df388caacad04b320e9596f3f81968fe48aa743347ef2dca3c20e8d671aa78a` |
| 52075386737 | 第 25–32 步 | `f2ed68ea50b7e65ad58aa6241a0c9b14d0fb19da51366dd49c325e2cd54a9d90` |
| 52149214353 | 第 33 步 | `98762ce74adcf828b3199cd726a1e440db30fc836398e87bfb4f3d708a64b701` |
| 52154429359 | 第 34–52 步 | `dadc467ed4b3ec60d9c180182734fa2feca76e9ac192892ac0a81520ae79fa0e` |
| 52176440821 | 第 53 步 | `39b744e7d16037ac94e026ab8fc58cc398a646053d3c4112bcb7cd4fd43e2b9b` |
| 52178005892 | 第 54 步 | `6460883b0eaecbb8b3511d3f19852d34f772a2a8fd84b9b4fde0495c386dc291` |
| 52179488284 | 第 55–57 步 | `5fa0f342759413bfc748a345c8b3c9ca8d30dca769b229f31323dbd944c73296` |
| 52187437923 | check，第 57 步後 | `f43f082991d4f0e5f56e91bd29ddbe1a72f6f28aefaf0780a49fcb48e1869ea9` |

**作者端實測（不是獨審）**

- 2026-12-29T07:00Z 從 GitHub 重新下載這 12 份日誌，與保留檔逐位元相同。
- 從原始日誌重新解析，與 `run-receipts.json` 的 11 個 run 比對 594 項，不符 0 項。範圍包含 attempt、job、輸入、核准固定連結、RESULT、SECTION6、逐步時鐘、未結清與 check 的 `next_step`。
- 同日 07:00Z 重查：`seed-dev-orders-reread.yml` 在 52187437923 之後沒有新的 run；停止標籤仍不存在；第 6 節的兩項第 58 步前置仍未滿足。

**這些來源證明不了的事**

- 日誌是工具當時印出的內容。本次沒有連線 dev，不能證明資料庫現在的狀態。
- 第 5 節所列缺證仍然成立，包括合批的同意者、停止標籤是否曾重建，以及第 23 步與第 33 步起的實際操作者。日誌相符不會補足這些項目。

**先前那一項失敗的檢查**：`98ec6adf98` 唯一失敗的是 commit status `task-review-gate`，內容為「Review rejected or reopened. Task status is in_progress」，由退回審查造成。該提交的 CI check run 沒有失敗，只有成功或依條件略過。

**審查者需知**：任務卡 2026-12-27T04:54Z 的紀錄由 Codex 寫入，內容是已送出唯讀 check 52059073485；05:02Z 的讀回也由 Codex 記錄。Codex 不是本 PR 的作者，但這一筆由 Codex 自行複核時並非完全獨立。可以改看不由它記錄的兩份日誌：52046734122（未結清 70 → 69）與 52065075871（開始時 69 筆、時鐘摘要相同）。

## 9. 第 58 步：派出、結果與最終 check

> 狀態：**已派出一次並完成，結果已讀回。請勿重派。**

**派出前的唯讀 check**：[52615324917](https://github.com/alfloop-dev/odayplus/actions/runs/52615324917/job/162818380977)，attempt 1，2026-12-29T21:20Z 讀回。任務卡由 Orchestrator 記錄這次 check；本文件沒有追查派出者。

| 項目 | 讀回值 |
|---|---|
| RESULT | `RESULT: OK (read-only; source orders complete)` |
| 完成步驟、`next_step` | 1–57、58 |
| 未結清 | 0 筆 |
| `unsettled_not_in_plan`、`planned_but_not_recorded` | 都是空的 |
| 145 筆來源訂單 | 缺 0、內容不同 0 |
| 5 筆原 run、5 筆核准結清 | 與 check 52187437923 逐項相同，沒有撤回 |
| 訂單時鐘 | 34,534 筆，摘要 `de1f1a58cc6f6fef53bc542bff1c93f0173ee97548de0fa3d15f8aff0ac8b13e` |
| 日誌 SHA-256 | `47d9bd614db87ea9fa6cd7bfe9962902ca71b431c08d47095a4d156878919501` |

- 訂單時鐘比 34,451 筆多 83 筆，等於 12-28 與 12-29 兩次每日餵送的 45 筆加 38 筆。摘要不能證明原有 34,451 筆未變。
- 未結清仍是 0，表示第 6 節所說的兩次餵送沒有留下未結清 run。

**派出條件**（2026-12-29T21:32:51Z，與派出在同一個指令內查詢）

| 條件 | 查到 |
|---|---|
| 工具版本 | `seed-dev-data-backfill` 為 `ebd44ba3822505611411a8596c9b8e879d32bdc2`，即 PR #2269 的合併提交，含 `887515ea969e40ca783013206d67f0d584d56f78`；離線檢查 [52564844910](https://github.com/alfloop-dev/odayplus/actions/runs/52564844910) 成功 |
| dev 程式 | `1159b5cddabd20ef75854038305b0b2706fc83b8`，與 check 載入的相同 |
| 停止標籤 | 不存在 |
| 其他載入 | 沒有未結束的 seed、gapfill 或 Forecast 執行；最新的重讀 workflow run 就是上面的 check |
| 每日餵送 | 12-29 已完成，下一次是 12-30T02:15Z |

**派出**：[52618389699](https://github.com/alfloop-dev/odayplus/actions/runs/52618389699)，2026-12-29T21:32:54Z 建立，由看板 worker Claude 單獨派出一次。

- 輸入：`operation=reread`、`from_step=58`、`to_step=58`、`recover_run_id` 空白，確認字串 `reread 58-58`。
- 核准欄位沿用 approval-record.md 第 4 節，佐證是 `f209ffa3f1` 的固定網址，記錄人 `Claude`。理由是 `ODP-DEV-ORDER-RUN-EXECUTION-261227 step 58 daily proofs`。
- `gate` 成功，寫入 job [162826922338](https://github.com/alfloop-dev/odayplus/actions/runs/52618389699/job/162826922338) 於 21:34:07Z 開始。
- 預估 23:00–23:30Z 完成。這是依手冊的約 1.5 小時推估，不是實測。

**讀回結果**（2026-12-29T23:16Z 起，由看板 worker Claude 讀取同一個 run，沒有重派）

| 項目 | 日誌讀回值 |
|---|---|
| attempt、run job | 1、[162826922338](https://github.com/alfloop-dev/odayplus/actions/runs/52618389699/job/162826922338)，21:34:07Z → 22:59:49Z，成功 |
| 載入的 dev 程式 | `1159b5cddabd20ef75854038305b0b2706fc83b8` |
| RESULT | `RESULT: OK (steps 58-58 complete)`；沒有 `SKIP`、`PAUSED`、`FAILED` 或拒絕 |
| SECTION6 五項差異 | 全部為 0 |
| 未結清 | 0 → 0 |
| 訂單時鐘 | 前後都是 34,534 筆，摘要都是 `de1f1a58cc6f6fef53bc542bff1c93f0173ee97548de0fa3d15f8aff0ac8b13e`，與派出前的 check 相同 |
| 5 筆原 run、5 筆核准結清 | 前後逐項相同，沒有新增或撤回 |
| 逐日 run | 71 筆，台北 2026-10-14 至 2026-12-23 各一筆、沒有缺日；都是 `SUCCEEDED`、`reconciled=true`、隔離 0、`sink_delete_drift` 0 |
| 載入前判定 | 71 次都讀到結尾，`changed` 都是 0 |
| 筆數 | 逐日合計 2,487；整個視窗 2,484 |
| `next_step` | `reread` 成功時不印，見下方 check |

逐日的 run id、筆數與起訖在 [run-receipts.json](run-receipts.json) 的 `daily_runs`。

**筆數差 3 筆**：不是多載入訂單，時鐘前後的筆數與摘要都沒變。

- 工具的視窗條件是 `createdAt` 或 `updatedAt` 任一落在視窗內。合成訂單的 `updatedAt` 比 `createdAt` 晚 2 分鐘，所以在台北 23:58 或 23:59 建立的訂單，會被相鄰兩日各讀一次；整個視窗只算一次。
- **已驗證**：用 `ebd44ba382` 的產生器離線重算，2026-11-13 至 12-23 共 41 天的逐日筆數與日誌完全相同，其中有 2 筆跨午夜（11-19、11-27 建立）。
- **推論**：第 3 筆應在 10-14 至 11-12 之間。這 30 天有 29 天的重算筆數與日誌不同，無法用同一方法重現，所以沒有直接證明是哪一筆。

**完成後的唯讀 check**：[52635227863](https://github.com/alfloop-dev/odayplus/actions/runs/52635227863/job/162884928864)，attempt 1，2026-12-29T23:17:18Z 由看板 worker Claude 派出一次，23:23:30Z 讀回。派出前查過：沒有其他未結束的 seed 執行、停止標籤不存在、最新的重讀 run 仍是 52618389699。

| 項目 | 讀回值 |
|---|---|
| RESULT | `RESULT: OK (read-only; source orders complete)` |
| 完成步驟、`next_step` | 1–58、`null`（計畫沒有剩餘步驟） |
| 未結清 | **0 筆** |
| `unsettled_not_in_plan`、`planned_but_not_recorded` | 都是空的 |
| 145 筆來源訂單 | 缺 0、內容不同 0 |
| 訂單時鐘、5 筆原 run、5 筆核准結清 | 與派出前的 check 52615324917 逐項相同 |
| 工具、dev 程式 | `ebd44ba3822505611411a8596c9b8e879d32bdc2`、`b1a6430c0ab19972d5f08d78055cb6737624e2cc` |

**日誌 SHA-256**（保留在第 8 節所述的同一目錄）

| 檔案 | SHA-256 |
|---|---|
| `52618389699.log` | `67d240b220e4cd489975a2763ac6cd31c3d02fde02c0fe061834b2624f84c2cb` |
| `52618389699.job-162826922338.log`（單一 job 的 API 原文） | `3919d38033a999fa71eaff38a0978f88987ece97899e361e3fe15010008a12ec` |
| `52635227863.log` | `0f24ddbc05ec4854d4e14467f7759b5e6e1fd24a952fe3d8d93d80687cd6c144` |

`52618389699.log` 的步驟欄都顯示 `UNKNOWN STEP`，這是 GitHub 匯出時的標示；重新下載一次，內容逐位元相同。

**限制與剩餘工作**

- 0 筆是 2026-12-29T23:23Z 當時的狀態。之後的每日餵送要另外讀回。
- 未結清 0 筆不代表模型可以訓練。合格筆數由 `ODP-PRODUCTION-MODEL-REGISTRY-001` 另行盤點。
- 停止標籤：任務卡要求第 58 步讀回後永久刪除。標籤目前就不存在，本次沒有變更。先前每批未重建的偏差仍照 [provenance.md](provenance.md) 保留。
- `f22b1c5aeb` 的檢查：19 項成功、10 項依條件略過；唯一失敗的是 `task-review-gate`，原因是任務卡仍在進行中，不是 CI 失敗。
- 尚待 Pi 獨審，之後回寫 `ODP-PRODUCTION-MODEL-REGISTRY-001`。
