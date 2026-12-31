# Dev 四個模型的排除原因讀回與缺件清單

> **SIMULATED**：全部資料是 Dev 的模擬資料，結果不代表真實資料或正式環境的表現，也不代表任何模型可用。
> 執行卡 `ODP-PRODUCTION-MODEL-REGISTRY-001-DEV-8`，結果接回原卡 `ODP-PRODUCTION-MODEL-REGISTRY-001`。

## 狀態：受阻，本次沒有讀回任何數字

唯一一次盤點 [run 53035352230](https://github.com/alfloop-dev/odayplus/actions/runs/53035352230)（attempt 1，2026-12-31T20:43:18Z）在讀到收據前失敗。

| 項目 | 值 |
|---|---|
| 入口 | `seed-dev-forecast-train.yml`，`action=inventory`、`model=all`，分支 `5bbd5913` |
| log 的 `ODP_RELEASE_COMMIT_SHA` | `819c16e9bf962d843c87674f49a83b1d0aea44ae` |
| 第一個失敗步驟 | `Inventory or train and register…` 內的 `gcloud secrets versions access` |
| 原因 | `BILLING_DISABLED`：GCP 專案 `odayplus-runtime-20260825` 的帳務停用 |
| 影響 | 盤點程式沒有啟動，沒有查詢資料庫，沒有寫入。依卡片規定沒有重送 |

- 同一時段的 [Deploy Dev 53031277632](https://github.com/alfloop-dev/odayplus/actions/runs/53031277632) 也因 `billing_disabled` 失敗，所以不是盤點工具的問題。
- 這次派送與查詢該部署的失敗原因同時進行，所以派送當下還不知道帳務已停用。
- 當天 16:05Z 的 DEV-6 盤點仍正常，帳務在那之後才停用。
- 沒有觸發 `diagnose`、`train`、`install-views` 或晉升。

**恢復條件**：GCP 帳務負責人恢復帳務，且 Supervisor 同意再派送一次。四個模型的筆數、代碼總和核對與實際代碼分類都還沒完成。

## 代碼對照：SQL 條件、上游與分類

依據 `819c16e9` 的 `product_ops/modeling/sql/model_ready_views.sql`。每列只回報**第一個**命中的條件，順序如下。

### SiteScore（`candidate_site_view`，一列一門市）

| 順序 | 代碼 | 條件 | 上游 |
|---:|---|---|---|
| 1 | `OPENED_ON_MISSING` | `opened_on` 為空 | `core.stores.opened_on`，只由開店日回填引擎寫入 |
| 2 | `TARGET_FORMAT_MISSING` | 店型為空 | `core.stores.store_format_code` |
| 3 | `GEO_IDENTITY_MISSING` | 開店當下沒有網格或座標 | `data_plane.place_geography` |
| 4 | `IDENTITY_LINEAGE_INCOMPLETE` | 門市的任何一筆血緣，其批次不是 `SUCCEEDED` 或沒有 `finished_at` | `data_plane.canonical_lineage`、`data_plane.ingestion_runs` |
| 5 | `IDENTITY_NOT_POINT_IN_TIME` | 地理資料生效晚於開店 | `place_geography.valid_from` |
| 6 | `PRIOR_90D_PARTITION_COVERAGE_INCOMPLETE` | 開店前第 91 天到第 2 天，不是 90 天都有單日完整證明 | `model_ready.geographic_order_utc_days` |
| 7 | `PRIOR_FEATURE_LINEAGE_NOT_POINT_IN_TIME` | 前期同網格其他門市的訂單**不存在**、血緣不完整，或 `observation_time` 晚於開店 | `core.transactions`、`canonical_lineage` |
| 8 | `PRIOR_CELL_HISTORY_MISSING` | 前期交易數為 0 | 同上；**實際上不可能出現**，見下 |
| 9 | `LABEL_90D_PARTITION_COVERAGE_INCOMPLETE` | 開店後 90 天不是每天都有單日證明 | `geographic_order_utc_days` |
| 10 | `LABEL_LINEAGE_INCOMPLETE` | 標籤期訂單血緣不完整 | `canonical_lineage` |
| 11 | `LABEL_NOT_MATURE` | 標籤尚未成熟 | 開店日加 90 天、訂單觀測時間 |
| 12 | `SOURCE_LINEAGE_MISSING` | 沒有任何來源快照 | `canonical_lineage` |

### HeatZone（`heatzone_training_view`，一列一租戶、網格、日期）

| 順序 | 代碼 | 條件 | 上游 |
|---:|---|---|---|
| 1 | `GEO_IDENTITY_MISSING` | 沒有網格或座標 | `place_geography` |
| 2 | `IDENTITY_LINEAGE_NOT_POINT_IN_TIME` | 網格內**任何一家**已開店門市的血緣批次未完成，或地理資料不早於當日 | `canonical_lineage`、`ingestion_runs`、`place_geography` |
| 3 | `PRIOR_90D_PARTITION_COVERAGE_INCOMPLETE` | 前期不是 90 天都有單日證明 | `geographic_order_utc_days` |
| 4 | `PRIOR_FEATURE_LINEAGE_NOT_POINT_IN_TIME` | 前期訂單**不存在**、血緣不完整，或觀測時間不早於當日 | `core.transactions`、`canonical_lineage` |
| 5 | `PRIOR_CELL_HISTORY_MISSING` | 前期交易數為 0 | **實際上不可能出現**，見下 |
| 6 | `LABEL_28D_PARTITION_COVERAGE_INCOMPLETE` | 後 28 天不是每天都有單日證明 | `geographic_order_utc_days` |
| 7 | `LABEL_LINEAGE_INCOMPLETE` | 標籤期訂單血緣不完整 | `canonical_lineage` |
| 8 | `LABEL_NOT_MATURE` | 標籤尚未成熟 | 當日加 28 天、訂單觀測時間 |
| 9 | `SOURCE_LINEAGE_MISSING` | 沒有任何來源快照 | `canonical_lineage` |

兩個檢視的前期彙總在沒有任何交易時，會直接把血緣判為不完整，所以先命中 `PRIOR_FEATURE_LINEAGE_NOT_POINT_IN_TIME`。因此「前期沒有歷史」與「時點不符」在讀回時分不開。

## 已知的上游缺口（不依賴本次數字）

下列來自程式與過去的公開 run log。**現況分布仍未讀回**，不能當成各代碼的筆數。

| 缺口 | 分類 | 證據 | 影響 | 負責角色 | 接回條件 |
|---|---|---|---|---|---|
| 390 家門市沒有開店日 | 資料缺件 | [run 48296970535](https://github.com/alfloop-dev/odayplus/actions/runs/48296970535) 為 SITESCORE-LIVE 模擬商家載入 390 家，之後由 `010f0a2feb` 撤回該商家的餵送；[安裝收據](https://github.com/alfloop-dev/odayplus/actions/runs/52994987512) 為 `stores_missing_opened_on=390`。開店日驅動程式不接受這個商家 | SiteScore 390 列 | 資料負責人決定補開店日或排除該商家 | 有決定；只補開店日不會產生訂單 |
| 示範租戶 15 家店的開店日批次沒有完成時間 | 程式缺陷（舊引擎，已修）留下的資料 | 該批次在 [run 48263283491](https://github.com/alfloop-dev/odayplus/actions/runs/48263283491) 寫入；[12-09 讀回](https://github.com/alfloop-dev/odayplus/actions/runs/48322890446) 的開店日批次都沒有 `finished_at`。引擎於 `36b7785afa` 修正，之後只有另一商家在 [run 50615566198](https://github.com/alfloop-dev/odayplus/actions/runs/50615566198) 重播。**推論**現在仍未完成 | SiteScore 15 列，以及示範租戶的 HeatZone 網格 | 模擬資料工具負責人 | 以原快照重播並讀回 `finished_at`；驅動程式目前只會收尾另一商家 |
| 2026-03-10 以前沒有單日證明 | 資料缺件 | 重讀手冊第 5 節 D：該段只有多日視窗，且當時不建議補（541 筆 run） | SiteScore 需要 2025-09-20 起的證明；HeatZone 最早 91 天的列 | 資料平台與 Supervisor | 決定補證明，或改用較晚開店的模擬門市 |
| 訂單觀測時間等於管線讀取時間 | 程式缺陷候選：寫入與檢視的定義不一致 | `apps/data_platform/source.py:443` 用 `now()`，`mapping.py:1121` 寫入 `observation_time`；檢視註解與欄位文件則說它是與入庫無關的來源時間 | 補載的歷史訂單全都晚於開店日或當日，會擋下兩個模型 | 資料契約負責人 | 先裁決 `observation_time` 的定義，再改寫入端或檢視；不得直接回填時間 |
| `PRIOR_CELL_HISTORY_MISSING` 不可能出現 | 程式缺陷 | 見上節 | 只影響原因的準確度，不影響合格與否 | 檢視負責人 | 調整判斷順序並補測試 |

補載歷史的既有測試把觀測時間設為事件後 1 小時，實際寫入端不會產生這種值，所以測試通過不代表 Dev 的補載資料可用。

## 補好後可能接著出現的條件（推論）

每列只回報第一個命中的原因，修好一項後會露出下一項。以下沒有經過讀回驗證，也不是補好後的合格數。

- **SiteScore，390 家**：補開店日後，下一個可能是單日證明不足，再來是沒有前期訂單。
- **SiteScore，示範 15 家**：完成批次後，多數會是單日證明不足；最晚一家在 2026-04-06 開店，也早於可涵蓋的日期。
- **SiteScore，模擬商家 360 家**：以產生器離線重算，若證明從 2026-03-10 起連續，約 288 家缺單日證明，約 72 家有完整證明，但會被觀測時間擋下。72 低於最低 200 筆，所以只修觀測時間仍不能訓練。
- **HeatZone**：示範租戶先卡批次未完成；其他網格先卡單日證明，再卡觀測時間。最近 28 天的列另有標籤未到期。

離線重算得到 160 個網格，安裝收據是 78 個，差異原因未查明，所以沒有推估 HeatZone 筆數。

## 與 DEV-6 對照

DEV-6（run 52995675836，`fc41ea3a`）讀回 forecastops 16194 筆（合格 3555）、`listing_property_avm` 0 筆、SiteScore 765 筆（合格 0）、HeatZone 21672 筆（合格 0），當時沒有原因欄位。本次沒有新值，無法比較差異。

## 接回方式

1. 帳務恢復並取得同意後，以相同入口與輸入重新派送一次，核對 SHA 與代碼總和，再補齊本文件送 Antigravity2 獨審。
2. Supervisor 依完整的缺件清單決定後續修正，合成一份交付，接回原卡。
3. Forecast 再訓練須重新盤點並取得新核准。SHADOW 以上晉升仍需具名核准與回復目標。
4. AVM 仍缺成熟的實際成交結果關聯。
