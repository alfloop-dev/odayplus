# Dev 四個模型的排除原因讀回與缺件清單

> **SIMULATED**：全部資料是 Dev 的模擬資料，結果不代表真實資料或正式環境的表現，也不代表任何模型可用。
> 執行卡 `ODP-PRODUCTION-MODEL-REGISTRY-001-DEV-8`，結果接回原卡 `ODP-PRODUCTION-MODEL-REGISTRY-001`。

**狀態：草稿。盤點尚未派送，正在等進行中的 Dev 部署結束。以下只有程式查證，沒有任何本次讀回的數字。**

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
