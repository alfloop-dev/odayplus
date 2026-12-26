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

## 離線驗證摘要

- 補丁套用前（原 `2a4a388bb4`）：`10 failed, 19 passed in 58.49s`（10 項訓練案例全敗）。
- 補丁套用後（`git apply` 至獨立暫存副本）：`29 passed in 48.32s`（0 failed, 0 skipped）。
- `ruff check tests/integration/test_seed_dev_forecast_train.py`：`All checks passed!`（`seed_dev_forecast_train_driver.py` 有 1 筆既有 `I001` 於 line 426，不在本次修改範圍，保持 1 行最小 diff 未動）。
- `seed-dev-data-backfill` PR 無自動 CI，合併前須由獨立審查者（`Claude`）完成同 SHA 審查，合併後須讀回合併進 `seed-dev-data-backfill` 的 commit SHA 交回 `ODP-PRODUCTION-MODEL-REGISTRY-001`。
- 未連線 dev DB/GCS/MLflow，未觸發 workflow，未執行任何實際訓練、登錄、部署或 promote。
