# Dev v4 預測檢視安裝、模型盤點與候選訓練收據

> **SIMULATED**：全部資料是 Dev 的模擬訂單，結果不代表真實資料或正式環境的表現。
> 執行卡 `ODP-PRODUCTION-MODEL-REGISTRY-001-DEV-6`，結果接回原卡 `ODP-PRODUCTION-MODEL-REGISTRY-001`。機器可核對的值在 [forecast-v4-dev-readback.json](forecast-v4-dev-readback.json)。

## 結論

1. **v4 檢視已裝進 Dev**，讀回的契約版本與安裝器摘要都與 `dev` `fc41ea3aa7a27fc76865821946f01bae950d3dc2` 的 SQL 一致。
2. **只有 forecastops 通過資料準入**：3555 筆合格列全部有品質量測。AVM、SiteScore、HeatZone 都沒有合格列。
3. **forecastops 訓練執行一次，被拒絕，沒有產生候選模型。** 原因是時間切分後可用的訓練列為 0，不是筆數或品質不足。
4. 沒有晉升、沒有改門檻、沒有填補品質值，也沒有重跑訓練。

## 1. 核准範圍

原始對話是 Agy 互動對話 `9e06a40c-19ec-4f21-9105-3b011d45493c`，保存在主機本機，不在 repo。各則訊息的行號與 SHA-256 列在 JSON 的 `approval.messages`。原卡 v41（2026-12-30T15:20:50Z）是轉述，不是使用者簽章。

| 時間（UTC） | 使用者原文 | 回覆的對象 |
|---|---|---|
| 2026-12-26T03:58:05Z | 「都確定」 | 模型訓練與登錄一項列出「另需核准：在 Dev 補回 145 筆訂單、**安裝 view**、結清、57 步重讀與每日證明」 |
| 2026-12-30T15:16:57Z | 「都同意」 | 「`forecastops` 訓練放行前決策」：定案品質量測規格、審查合併 #2206、Dev 以外的訓練與晉升需另行核准 |
| 2026-12-30T21:01:08Z | 「繼續」 | 15:36:48Z 的訊息，其中列出「後續條件成立後之 Dev `forecastops` `action=train`；不含晉升與 Production Tier 2」 |

**要注意的落差**：15:16:57Z 回覆的那份清單，**沒有逐字列出**「在 Dev 執行 `action=train`」，也沒有列出 `install-views`。這兩項是原卡 v41 的轉述寫明的。之後 15:21:17Z 與 15:36:48Z 兩則訊息把 Dev 訓練的範圍完整告知使用者，使用者才回覆「繼續」。

| 寫入動作 | 本卡認定 | 依據 |
|---|---|---|
| Dev `install-views` | 涵蓋 | 12-26「都確定」的提案逐字列出安裝 view；原卡 v41 也以完成 install-views 驗證為訓練前提 |
| Dev `forecastops` `action=train`，只登錄 DEV 候選 | 涵蓋，條件是品質修正與 #2206 已合併、安裝驗證完成、準入通過 | 15:36:48Z 告知的範圍與 21:01:08Z「繼續」；原卡 v41 (b) |
| 晉升到 SHADOW、staging、production | **不涵蓋**，沒有執行 | 沒有任何一次核准涵蓋；15:36:48Z 的訊息明文排除晉升 |
| AVM、SiteScore、HeatZone 訓練 | 本卡不做 | 由原卡處理 |
| 移除 `forecast_training_view`、`forecast_store_days` 以退回舊版 | **不涵蓋**，沒有執行 | 會刪除 Dev 物件，須另行確認 |

## 2. 使用的工具與寫入範圍

沿用 run 52891270056 的 `.github/workflows/seed-dev-forecast-train.yml`，ref 為 `seed-dev-data-backfill`（`5bbd59136af8673d0e8d5e4bc6494ff0ccdc9716`）。沒有改工作流程、driver 或 seed 分支。

工作流程先取當時的 `dev`，用它覆蓋產品程式目錄，所以安裝與盤點用的是 `dev` 的程式。`dev` SHA 記在 log 的 `ODP_RELEASE_COMMIT_SHA`。

| action | 對 Dev 的寫入 |
|---|---|
| `inventory`、`state`、`diagnose` | 無。driver 對資料庫連線設定 `default_transaction_read_only=on` |
| `install-views` | 在單一交易內建立或取代 `model_ready` 的檢視，更新 `model_ready.view_contracts` |
| `train` | 補建平台政策租戶列（已存在就不動）、登錄資料集快照與回測收據、上傳產物，並在 MLflow 登錄 DEV 候選；**失敗也會留下拒絕紀錄** |

`train` 的補建租戶列與拒絕紀錄都是該 action 的固有步驟，在此明列，供審查者對照核准範圍。

## 3. 執行紀錄

以下依序單獨派送，全部是 attempt 1。開始前，`c5bafc08` 的 Deploy Dev（run 52983802437）已成功結束，也沒有每日餵送或訂單重讀在執行。`fc41ea3a` 的 Deploy Dev（run 52996870957）在訓練派送後才建立；最後一次檢查（16:17:00Z）時仍在輸入驗證，尚未進到部署步驟。

| 順序 | run | 動作 | 結果 |
|---:|---|---|---|
| 1 | [52994987512](https://github.com/alfloop-dev/odayplus/actions/runs/52994987512) | `install-views` | 成功 |
| 2 | [52995675836](https://github.com/alfloop-dev/odayplus/actions/runs/52995675836) | `inventory`，`model=all` | 六份收據都讀回，其中兩份因契約封鎖而沒有查詢筆數；只要有模型不可訓練，workflow 就顯示 failure |
| 3 | [52996302086](https://github.com/alfloop-dev/odayplus/actions/runs/52996302086) | `state`（訓練前） | 成功 |
| 4 | [52996816605](https://github.com/alfloop-dev/odayplus/actions/runs/52996816605) | `train`，`dev-forecast-20261231-1` | 拒絕 |
| 5 | [52997434193](https://github.com/alfloop-dev/odayplus/actions/runs/52997434193) | `state`（訓練後） | 成功，輸出與訓練前完全相同 |
| 6 | [52997965018](https://github.com/alfloop-dev/odayplus/actions/runs/52997965018) | `seed-dev-forecast-probe`（唯讀） | 成功 |

## 4. 安裝讀回

| 項目 | 預期 | 讀回 |
|---|---|---|
| `contract_version` | `2026-12-31.1` | `2026-12-31.1` |
| `installer_sha256` | `6df11ccd14c3a980df8195dbabd154fbc420346ec6029ade557894c9b009e473` | 相同，六個契約都是這個值 |
| 預測檢視 | `forecast-training-view-v4` | 相同 |

預期摘要由 `git show fc41ea3a:product_ops/modeling/sql/model_ready_views.sql | sha256sum` 算出。前一次安裝（run 52891270056）是 v3，摘要 `5699546c…`。

## 5. 四個模型的準入盤點

| 模型 | 總筆數 | 合格 | 有品質量測 | 門檻 | 可訓練 | 合格資料日期 | 拒絕原因 |
|---|---:|---:|---:|---:|---|---|---|
| forecastops | 16194 | 3555 | 3555 | 90 | **是** | 2026-04-07 至 2026-12-30 | 見第 6 節 |
| AVM（`avm`） | 未知 | 0（未查詢，佔位值） | 未知 | 120 | 否 | 無 | 契約封鎖：`MATURE_REALIZED_TRANSACTION_OUTCOME_RELATION_MISSING` |
| AVM（`listing_property_avm`） | 0 | 0 | 0 | 120 | 否 | 無 | 檢視沒有資料列；只盤點，沒有用模擬訓練工具處理 |
| SiteScore | 765 | 0 | 0 | 200 | 否 | 無 | 390 筆缺開店日；其餘 375 筆目前的原因**未知** |
| HeatZone | 21672 | 0 | 0 | 200 | 否 | 無 | 目前的原因分布**未知** |

- SiteScore 的 390 筆由安裝讀回的 `stores_missing_opened_on=390` 推得：缺開店日是檢視判斷的第一個條件，且檢視筆數與門市數同為 765。12 月 9 日的舊收據（run 48322890446）中，其他拒絕原因只有 `IDENTITY_LINEAGE_INCOMPLETE`；那是當時的狀態，不能當成現況。
- SiteScore 與 HeatZone 的現況分布只有 `action=diagnose` 會印出，但它同時把 Dev 帳號名稱、角色與門市範圍印進公開日誌，所以沒有執行。
- 同一批盤點也讀回 `avm-liquidity`：契約封鎖，`OFFICIAL_SALE_OUTCOME_HAS_NO_MARKETING_INTERVAL`。

## 6. forecastops 的拒絕分布

示範租戶 `d4fe5181` 共 9750 個店日：

| 狀態 | 店日數 | 意義 |
|---|---:|---|
| 合格 | 3555 | 全部有品質量測 |
| `SOURCE_RUN_NOT_COMPLETE` | 5327 | 來源訂單批次沒有完成證明 |
| `INSUFFICIENT_28_DAY_HISTORY` | 449 | 前 28 天有缺日 |
| `PRIOR_SOURCE_NOT_COMPLETE` | 419 | 前 28 天有來源未完成 |
| `SOURCE_DIGEST_MISMATCH` | 0 | 沒有摘要不符 |

其餘 6444 列屬於其他租戶，全部不合格，原因未讀回。既有唯讀入口不提供逐店逐日明細，所以這裡只到原因別。

## 7. 訓練結果

派送時指定盤點讀回的完整合格範圍：起日 2026-04-07，訖日 2026-12-31（不含）。工作流程預設的 2025-10-13 至 2026-01-14 沒有任何合格資料，沒有採用。

driver 回傳：

```text
temporal split produced an undersized available training partition (0 available row(s), 7382 immature row(s) or unavailable features/predictions excluded at holdout cutoff 2026-10-16T00:00:00+00:00)
```

**原因。** 訓練把日期最後 20% 留作驗證，切分點落在 2026-10-16。訓練列的標籤、特徵與預測時點，必須在切分點以前就已經可用。但這個租戶的訂單最早在 2026-11-11T12:26:02Z 才入庫（run 48322890446），比切分點晚，所以切分點之前不可能有可用的訓練列。這是補載歷史造成的，不是品質量測的問題。

**留下的紀錄。** 拒絕發生在擬合之前，所以沒有指標、模型卡、模型版本或產物摘要。依 `product_ops/modeling/release.py` 的流程，Dev 資料庫會留下資料集快照登錄與一筆 FAILED 回測收據；driver 沒有印出它們的識別碼，本卡沒有讀回，JSON 記為 `null`。平台政策租戶原本就存在，沒有新建（`tenant_created=False`）。

**登錄庫沒有變動。** 訓練前後的 `state` 輸出完全相同，都只有 `dev-forecast-20261115-1`（shadow）與 `dev-forecast-20261115-2`（production）。這兩個是既有版本，本卡沒有更動。

## 8. 剩餘缺件

| 缺件 | 說明 |
|---|---|
| forecastops 候選 | 需要切分點落在訂單實際可用之後。**補批次或重讀解決不了**，因為現在補進的資料，可用時間不可能早於補進的當下；要靠每日餵送繼續累積準時入庫的店日 |
| AVM 標籤 | 缺成熟的實際成交結果關聯；物件估價檢視沒有資料列 |
| SiteScore、HeatZone | 合格列為 0；要先有不印帳號資料的原因讀回，才能指定該補哪些批次 |
| SHADOW 以上晉升 | 缺具名模型負責人與風險核准，以及回復目標 |

**再訓練的時間，屬推估、未驗證**：最短預測期是 4 週，而重讀（第 57 步）涵蓋到 2026-12-23 的訂單。若每日餵送不中斷，留出期最早約從 2026-12-30 起算，第一批 4 週標籤要到 2027 年 1 月底才成熟，因此 2027 年 2 月以前重跑很可能仍被拒絕。再訓練前應重新盤點，並重新確認核准；本次核准的一次訓練已用掉。

不建議用放寬切分規則或回填較早的可用時間來通過，兩者都會讓模型用到當時還不存在的資料。
