# Intake 來源新鮮度期限

- **決定人（具名）**: 蔡尚志（負責人）
- **裁示日期**: 2026-12-24
- **裁示方式**: 由任務卡 `ODP-INTAKE-SOURCE-FRESHNESS-POLICY-261224` 轉述，AI 謄錄
- **任務**: `ODP-INTAKE-SOURCE-FRESHNESS-POLICY-261224`，接續 W34（PR #2052，merge `6faf46c7`）
- **政策版本**: `intake-source-freshness-20261224-v1`
- **量測基準**: `origin/dev` @ `f0c16f8241`

---

## 決定

| 來源 | `source_id` | 期限 | 秒數 |
|---|---|---|---|
| 591 | `SRC-591` | 7 天 | 604800 |
| 樂屋網 | `SRC-RAKUYA` | 7 天 | 604800 |
| 好房網 | `SRC-HOUSEFUN` | 7 天 | 604800 |
| 仲介確認 | `SRC-BROKER` | 14 天 | 1209600 |

從快照的觀察時間（`observed_at`）起算，未滿期限顯示 `FRESH`，達到期限即顯示 `STALE`。

模擬來源（`SRC-SYNTHETIC`）、已封鎖來源（`SRC-AGGREGATOR`）與其他未列來源不設定期限，
維持 `UNKNOWN`。

## 依據不足之處

- 7 天與 14 天是**業務判斷**。目前沒有各來源更新頻率的文件或量測可以佐證。
- 取得實際更新頻率後可以調整。調整時須另立決定紀錄、使用新的政策版本，並以新的
  migration 更新；不可修改已套用的 migration。

## 適用範圍

- 判定**只供顯示**。它不授權也不撤銷來源存取，不影響評分准入，也不觸發重新擷取。
- 本決定不改 `source_registry` 的 `version`、核准、到期日或其他授權欄位。
- 既有來源由 migration `000042`（Alembic `0036`）設定，且只填兩個新鮮度欄位都是空值的列；
  已有政策的列不覆寫，不存在的來源不新增。
- 之後才登記的來源，由 `product_ops/migrations/assisted_listing_intake/migrate.py` 的
  `register_sources_and_parsers` 寫入同一組值。

## 查證到的現況

- `register_sources_and_parsers` 預設只登記 `SRC-591` 與 `SRC-BROKER`。`SRC-RAKUYA` 與
  `SRC-HOUSEFUN` 只列在 `assisted_intake.py` 的 `SOURCE_REGISTRY`，程式不會自動把它們寫入
  資料庫；本卡沒有補登記。未登記的來源要等登記後才會有期限。
- 本卡沒有連線任何環境的資料庫，因此沒有確認各環境實際有哪些來源列。

## 本紀錄的效力限制

- 本紀錄**非數位簽署**，不是 H01 要求的外部權威收據。
- 本紀錄**不構成正式環境 GO**，也不構成來源授權或任何其他閘門的放行依據。

---

> **具名來源**：決定內容與具名取自上述任務卡，Claude 代為謄錄，
> **非簽核人本人在此檔案上的數位簽署**。若後續閘門要求可驗證的簽署憑據
> （principal ID、簽章或身分系統憑證），須由簽核人本人補齊，本檔不足以替代。
