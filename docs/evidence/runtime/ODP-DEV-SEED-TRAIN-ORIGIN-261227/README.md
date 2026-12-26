# ODP-DEV-SEED-TRAIN-ORIGIN-261227：DEV 模擬訓練 `--data-origin` 介面修復與交接

> **SIMULATED / OFFLINE ONLY**
> - 本目錄與 `dev` PR **只包含文件與離線驗證產物**。
> - `seed-dev-data-backfill.patch` **尚未套用、尚未推送、尚未合併**到 `seed-dev-data-backfill`。
> - 全程不連網、不讀秘密/個資/真實資料、不連線 DB/GCS/MLflow、不觸發 workflow、不執行訓練/登錄/部署/promote/訂單操作。
> - 本件不能替代 `seed-dev-data-backfill` 實際合併讀回，亦不能解鎖訂單結清或任何模型操作。

## 1. 基準與雙分支邊界

查證時間（2026-12-26 UTC）：

| 項目 | 值 |
|---|---|
| `origin/dev` 基準 | `c072343bb89c1562e6d232373e09c282e46faeed` |
| `origin/seed-dev-data-backfill` 基準 | `2a4a388bb41fd2c2cdaa8020bb5bb7bcb0addb1b` |
| 既有 `release.py` 要求 | `product_ops/modeling/release.py:2792-2797` `--data-origin`（choices=`real`, `simulated`，`required=True`；PR #2075 `DEV-FIX-E41027A52C336538`） |
| 未修改檔案 | `product_ops/modeling/release.py`、`.github/workflows/seed-dev-forecast-train.yml` |
| 交付補丁 SHA-256 | `796a1b9bf81397c201f0c0eff742c35243c22c9cdeb21763e37ad8319178fd0a`（`seed-dev-data-backfill.patch`） |

### 為何採補丁交接路徑

查核 `git worktree list` 與 `/tmp/oday-*` 後，確認本卡 `ODP-DEV-SEED-TRAIN-ORIGIN-261227` 尚無由 Supervisor 依原生稀疏規則建立的專屬 `seed-dev-data-backfill` 工作樹（`/home/lupin/odayplus` 為共用樹、`/tmp/oday-order-step58-qc9njzcb/tool` 為訂單第 58 步專屬工作樹，兩者均禁止混用）。

依本卡說明與 `#2148`、`#2170`、`ODP-DEV-ORDER-DAY-RECOVERY-261227` 雙分支程序：

- 僅在獨立暫存目錄以 `git show 2a4a388bb41fd2c2cdaa8020bb5bb7bcb0addb1b:.github/scripts/seed_dev_forecast_train_driver.py` 取出目標檔，產出並驗證最小補丁與隔離測試，打包為 [seed-dev-data-backfill.patch](seed-dev-data-backfill.patch)。
- `dev` 工作樹只修改 [product_ops/modeling/README.md](../../../../product_ops/modeling/README.md) 與本證據目錄，**不將** driver 或 seed 測試檔加入 `dev`。兩邊互不合併。

| 分支 | 檔案範圍 | 狀態 |
|---|---|---|
| `task/ODP-DEV-SEED-TRAIN-ORIGIN-261227` → `dev` | `product_ops/modeling/README.md`、`docs/evidence/runtime/ODP-DEV-SEED-TRAIN-ORIGIN-261227/{README.md,pr-description-seed.md,seed-dev-data-backfill.patch}` | 本 PR 送審 |
| `seed-dev-data-backfill` 專屬工作樹（待 Supervisor 建立 / Ops 開 PR） | `.github/scripts/seed_dev_forecast_train_driver.py`（+1/-1 行）、`tests/integration/test_seed_dev_forecast_train.py`（新增 556 行） | **未套用、未推送、未合併** |

## 2. 實際變更

### Seed 補丁（[seed-dev-data-backfill.patch](seed-dev-data-backfill.patch)）

1. `.github/scripts/seed_dev_forecast_train_driver.py:504-505`（僅 1 行變更）：
   - `["train", "--model", model, "--version", version, "--start", start, "--end", end]`
   - 改為 `["train", "--model", model, "--version", version, "--start", start, "--end", end, "--data-origin", "simulated"]`
   - 不加預設值、不從環境或輸入推測 `real`、不改 `inventory` / `install-views` / `promote` / `state` / `cleanup` / `diagnose`、身分驗證或資料准入與政策邏輯。
2. `tests/integration/test_seed_dev_forecast_train.py`（新增，556 行，29 項測試）：
   - 參考既有 `tests/integration/test_seed_dev_model_state.py`，完全隔離合成環境（不連真實 DB/GCS/MLflow/網路）。
   - 覆蓋所有 6 個 `MODEL_SPECS` 多版本正例（擷取真正呼叫的 `argv` 並以 `release._parser().parse_args(argv)` 實測驗證）、`DATA_ORIGIN=real` 環境變數不得影響輸出、parser 缺失與非法值（`synthetic`/`dev`/`""`/`SIMULATED`）拒絕、`real`/`simulated` 顯式通過、首/次版本錯誤中止、`release._parser()` 缺失退出碼 2、空 `MODEL_VERSIONS`、drift policy 未種入中止，以及 `inventory` / `install-views` / `promote` / `state` / `unknown` 非訓練流程不變。

### Dev 文件（`product_ops/modeling/README.md`）

- 更新 `## Bounded training` 主範例加入顯式 `--data-origin real`。
- 新增明確標示為 DEV / `SIMULATED` 的 `--data-origin simulated` 範例。
- 清楚說明 `--data-origin` 必填（無預設、不推測、缺失或非法值在開啟任何資源前 exit `2`）、`real` 與 `simulated` 的 metadata/tag/receipt/model-card 差異，以及 `DEV` 候選登錄與正式模型准入／`promote` 的邊界。

## 3. 驗證結果（離線 / 合成）

所有驗證均在 Python 3.12（`UV_PYTHON=3.12`）與隔離暫存目錄執行；未連線任何外部資源。

| 驗證項目 | 指令 / 對象 | 結果 | Exit Code |
|---|---|---|---|
| 原始問題重現（7 組） | `python3 -IB /home/lupin/.codex-bjoe/Documents/Codex/2026-12-27/new-chat/verification/seed-training-origin.py "$PANTHEON_STATUS_ROOT"` | 6 個 `seed/<MODEL_SPECS>` + `dev/README`：`before` 皆 exit `2`（缺少 `--data-origin`）；加 `--data-origin simulated` 皆 exit `0`；加 `--data-origin synthetic` 皆 exit `2` | `0` |
| `dev` 宣告回歸 | `UV_PYTHON=3.12 uv run --frozen pytest -q tests/integration/test_model_training_release.py -k test_train_cli_` | `4 passed, 0 failed, 0 skipped`（commit 後由 `task_verification.py run` 綁定最終 HEAD 另存收據） | `0` |
| 更新後 README 範例 parser 驗證 | `.venv/bin/python` 以 `shlex.split` 解析 `## Bounded training` 兩段 bash 範例並送入 `release._parser()` | `real` 與 `simulated` 範例皆 exit `0`；移除 `--data-origin` 或改為 `synthetic` 皆 exit `2` | `0` |
| 補丁前隔離測試（原 `2a4a388bb4` driver） | `PYTHONPATH="$PWD" .venv/bin/python -m pytest -q --tb=no .../orig/tests/integration/test_seed_dev_forecast_train.py` | `10 failed, 19 passed in 58.49s`（10 項訓練案例全敗，19 項 parser/非訓練案例通過） | `1`（預期失敗） |
| 補丁後隔離測試（patched driver） | `PYTHONPATH="$PWD" .venv/bin/python -m pytest -v .../patched/tests/integration/test_seed_dev_forecast_train.py` | `29 passed in 52.27s`（0 failed, 0 skipped） | `0` |
| `git apply --check` + `git apply` + 重跑 | 新建空 repo 放入 `2a4a388bb4` 原始 driver，套用 `seed-dev-data-backfill.patch`，`diff -q` 比對一致並重跑 pytest | `git apply --check` / `git apply` 通過；`diff -q` 零差異；`29 passed in 48.32s` | `0` |
| Lint（`ruff check`） | `.venv/bin/python -m ruff check` 對新增測試與 patched driver | 新增 `test_seed_dev_forecast_train.py`：**All checks passed!**；既有 `seed_dev_forecast_train_driver.py` 有 1 筆**既有** `I001`（line 426，不在本次變更範圍，刻意保持 1 行最小 diff 未動） | `0`（測試檔）/ `1`（driver 既有） |

注意：本環境 `$HOME` 為 `/home/lupin/.gemini2-home`，而 repo 位於 `$PANTHEON_STATUS_ROOT`（`/home/lupin/odayplus`），故重現腳本須傳入 `"$PANTHEON_STATUS_ROOT"`。另外 `uv run` 若不指定 `UV_PYTHON=3.12` 會誤選 CPython 3.14（`pgserver==0.1.4` 僅提供 `cp312` wheel）。

## 4. 可重現離線指令

```bash
# 1. 重現原 seed 2a4a388bb4 與 dev c072343bb8 的 7 組 CLI 缺失
python3 -IB /home/lupin/.codex-bjoe/Documents/Codex/2026-12-27/new-chat/verification/seed-training-origin.py "$PANTHEON_STATUS_ROOT"

# 2. dev 既有 CLI 回歸（須使用 Python 3.12）
UV_PYTHON=3.12 uv run --frozen pytest -q tests/integration/test_model_training_release.py -k test_train_cli_

# 3. 隔離驗證 seed-dev-data-backfill.patch 可套用且全數通過
PATCH_PATH="$PWD/docs/evidence/runtime/ODP-DEV-SEED-TRAIN-ORIGIN-261227/seed-dev-data-backfill.patch"
sha256sum "$PATCH_PATH"  # 預期 796a1b9bf81397c201f0c0eff742c35243c22c9cdeb21763e37ad8319178fd0a
TMP="$(mktemp -d)"
mkdir -p "$TMP/.github/scripts"
git show 2a4a388bb41fd2c2cdaa8020bb5bb7bcb0addb1b:.github/scripts/seed_dev_forecast_train_driver.py \
  > "$TMP/.github/scripts/seed_dev_forecast_train_driver.py"
git -C "$TMP" init -q
git -C "$TMP" apply --check "$PATCH_PATH"
git -C "$TMP" apply "$PATCH_PATH"
PYTHONPATH="$PWD" .venv/bin/python -m pytest -v "$TMP/tests/integration/test_seed_dev_forecast_train.py"
rm -rf "$TMP"
```

## 5. 待 Supervisor / Ops 處理與原模型卡接回清單

- [ ] **Supervisor**：依原生稀疏規則自 `origin/seed-dev-data-backfill`（`2a4a388bb41fd2c2cdaa8020bb5bb7bcb0addb1b`）建立本卡專屬工具工作樹與新分支（例如 `fix/seed-dev-forecast-train-origin-261227`）。禁止共用 `/home/lupin/odayplus` 或訂單工作樹。
- [ ] **Ops**：核對 `seed-dev-data-backfill.patch` 的 SHA-256（`796a1b9bf81397c201f0c0eff742c35243c22c9cdeb21763e37ad8319178fd0a`），以 `git apply` 套用後只提交兩個檔案（`.github/scripts/seed_dev_forecast_train_driver.py`、`tests/integration/test_seed_dev_forecast_train.py`），非強制推送該新分支（禁止直推 `seed-dev-data-backfill`）。
- [ ] **Ops**：參考 [pr-description-seed.md](pr-description-seed.md) 開立 base 為 `seed-dev-data-backfill` 的 PR。該 workflow `on.push.paths` 僅監看 `.github/workflows/seed-dev-forecast-train.yml`，因此合併這兩檔**不會**觸發 `seed-dev-forecast-train.yml`。
- [ ] **獨立審查（Claude）**：對 `dev` PR HEAD 與 `seed-dev-data-backfill` PR HEAD **分別**執行同 SHA 獨立審查。
- [ ] **合併讀回**：兩個 PR 各自合併後，讀回並記錄實際合併進 `dev` 與 `seed-dev-data-backfill` 的 commit SHA 到 `ODP-PRODUCTION-MODEL-REGISTRY-001`。
- [ ] **限制重申**：本卡完成文件與離線驗證**不**代表 `seed-dev-data-backfill` 已修好，也**不**授權任何 live inventory、訓練、登錄、部署、promote 或訂單結清／重讀操作；上述實際執行仍需既有治理與真人核准。
