# 草稿 PR 說明：DEV 模擬訓練 driver 補上顯式 `--data-origin simulated`

> 資料標示：**SIMULATED / OFFLINE ONLY**。這是交給 Ops 開立 PR 的草稿文字；本補丁**尚未套用、尚未推送、尚未合併**。
>
> - base：`seed-dev-data-backfill`（查證基準：`2a4a388bb41fd2c2cdaa8020bb5bb7bcb0addb1b`）
> - head：待 Supervisor 依原生稀疏規則建立專屬工具工作樹與新分支（例如 `fix/seed-dev-forecast-train-origin-261227`）
> - 標題：`ODP-DEV-SEED-TRAIN-ORIGIN-261227: pass explicit --data-origin simulated to release train`
> - 對應 `dev` 證據與補丁：`docs/evidence/runtime/ODP-DEV-SEED-TRAIN-ORIGIN-261227/seed-dev-data-backfill.patch`（`sha256: 796a1b9bf81397c201f0c0eff742c35243c22c9cdeb21763e37ad8319178fd0a`）

---

## 變更範圍（僅兩檔）

- `.github/scripts/seed_dev_forecast_train_driver.py`（+1/-1 行，line 505）：在 `ACTION=train` 逐版本呼叫 `release.main` 時明示加入 `"--data-origin", "simulated"`。
- `tests/integration/test_seed_dev_forecast_train.py`（新增，556 行，29 項隔離測試）：驗證全部 6 個 `MODEL_SPECS` 多版本正例、不從環境猜測 `real`、與 `dev` `release._parser()` 對照的缺失/非法值拒絕、錯誤中止與非訓練流程不變。

不修改 `product_ops/modeling/release.py`、`.github/workflows/seed-dev-forecast-train.yml` 或任何其他檔案。

## 為何需要

`seed-dev-forecast-train.yml` 執行時會從 `origin/dev` 取出 `product_ops/`。自 PR #2075（`DEV-FIX-E41027A52C336538`）起，`product_ops/modeling/release.py:2792-2797` 要求 `train --data-origin` 為必填（`real` 或 `simulated`，無預設、不推測）。原 `seed_dev_forecast_train_driver.py:504-505` 未傳此參數，導致全部 6 個 `MODEL_SPECS` 在 parser 層即以 exit `2` 失敗。

## 行為與安全保證

- 僅針對 DEV 模擬訓練路徑明示 `--data-origin simulated`；不加入預設值、不依輸入推測 `real`。
- 逐版本保留 `model`、`version`、`start`、`end` 與失敗中止行為；其他動作（`inventory`、`install-views`、`promote`、`state`、`cleanup`、`diagnose`）行為不變。
- 不修改資料准入、品質門檻、安裝、授權、模型政策或放行邏輯。
- **合併不會觸發 workflow**：`.github/workflows/seed-dev-forecast-train.yml` 的 `on.push.paths` 僅監看該 workflow 檔案本身，不包含 `.github/scripts/seed_dev_forecast_train_driver.py` 或 `tests/integration/test_seed_dev_forecast_train.py`。

## 使用限制：只限 DEV 模擬資料

- driver 對全部 6 個 `MODEL_SPECS`（`forecastops`、`avm`、`listing_property_avm`、`sitescore`、`heatzone`、`avm-liquidity`）一律標示 `simulated`，且不檢查資料實際來源，因此六個模型都只能用於 DEV 模擬資料。
- `listing_property_avm` 的標籤契約是官方 MOI／NTPC 實價成交（`ls_listing_property_official_sale_v1`）。含這類真實官方成交標籤的資料**不得**使用此 driver 訓練，否則會被錯標為 `SIMULATED`；真實資料的訓練路徑由負責人另行決定。
- 不在 driver 猜測來源，也不加預設值、skip 或 fallback。

## 離線驗證摘要

- **直接在本分支跑新測試會有 16 項失敗，屬預期**：本分支自己的 `product_ops/modeling/release.py` 沒有 `--data-origin`。只加 `PYTHONPATH` 指向 dev 也一樣，因為 pytest 仍先載入本分支的程式。兩種跑法實測皆為 `13 passed, 16 failed, 0 skipped`，exit `1`。
- 依 `seed-dev-forecast-train.yml` 第 59–67 行，在拋棄式副本覆蓋 dev `0d737a2b7736e4e7506a3420e7e971cdac879d35` 的產品目錄與鎖檔，並還原 seed 兩個資料工具後，同套測試為 `29 passed, 0 failed, 0 skipped`，exit `0`。seed 基準為 `2a4a388bb41fd2c2cdaa8020bb5bb7bcb0addb1b`；實際載入的 `release.py` SHA-256 為 `f21c6942981fb71fa1c5f439746b0091b5fea3449ccb8521bb621f5917410889`，與該 dev commit 相同。
- 重現指令在 `dev` 證據 `docs/evidence/runtime/ODP-DEV-SEED-TRAIN-ORIGIN-261227/README.md` 第 4 節第 3 項。覆蓋用的 dev 產品檔與鎖檔只能留在副本，**不得提交到本 PR**。
- 補丁套用前（原 `2a4a388bb4` driver，搭配 dev `c072343bb8` 產品碼）：`10 failed, 19 passed`（10 項訓練案例全敗）。
- `ruff check tests/integration/test_seed_dev_forecast_train.py`：`All checks passed!`（`seed_dev_forecast_train_driver.py` 有 1 筆既有 `I001` 於 line 426，不在本次修改範圍，保持 1 行最小 diff 未動）。
- `seed-dev-data-backfill` PR 無自動 CI，合併前須由 Supervisor 指派、未參與實作的審查者完成同 SHA 審查，並由 Ops 記錄替代 CI 的必要檢查，合併後須讀回合併進 `seed-dev-data-backfill` 的 commit SHA 交回 `ODP-PRODUCTION-MODEL-REGISTRY-001`。
- 未連線 dev DB/GCS/MLflow，未觸發 workflow，未執行任何實際訓練、登錄、部署或 promote。
