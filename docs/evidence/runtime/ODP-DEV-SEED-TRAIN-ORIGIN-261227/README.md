# ODP-DEV-SEED-TRAIN-ORIGIN-261227：DEV 模擬訓練 `--data-origin` 介面修復與交接

> **SIMULATED / OFFLINE ONLY**
> - 本目錄與 `dev` PR **只包含文件與離線驗證產物**。
> - **目前狀態（2026-12-30 UTC 讀回）**：文件 PR #2196 已合入 `dev`；工具補丁已提交在既有草稿 PR #2206，**尚未合併**到 `seed-dev-data-backfill`。**不要再套用補丁，也不要另開 seed PR。** 待辦以第 5 節為準。
> - 全程不連網、不讀秘密/個資/真實資料、不連線 DB/GCS/MLflow、不觸發 workflow、不執行訓練/登錄/部署/promote/訂單操作。
> - 本件不能替代 `seed-dev-data-backfill` 實際合併讀回，亦不能解鎖訂單結清或任何模型操作。

## 1. 基準與雙分支邊界

### 目前狀態（2026-12-30 UTC 讀回）

| 項目 | 狀態 |
|---|---|
| 文件 PR [#2196](https://github.com/alfloop-dev/odayplus/pull/2196) → `dev` | **已合併**（2026-12-27T04:08:47Z），送審版本 `b895d171619dafc7ca42b0cc970e2ee37682c4a4`，合併提交 `4484d010f2725d5f3b37a1cf453d37c818ae9b44` |
| 工具 PR [#2206](https://github.com/alfloop-dev/odayplus/pull/2206) → `seed-dev-data-backfill` | **草稿、未合併**；分支 `fix/seed-dev-forecast-train-origin-261227`，唯一提交 `a5c4aed26cd69992efb3b5dd52c942836cebeee9`，父提交 `0df15c8181e447b9f90a3029dc49571185664ee7` |
| `seed-dev-data-backfill` 目前版本 | `92f8dafbef6bf4f41edef548a4dc74d842465890`；driver 仍是修正前的 blob `71aef4947bac5b9fcd119dd22e895ef32e6230cd` |
| #2206 的兩個檔案 | driver blob `5789b47634e50f9ad3ada126e4c8a9b13cafed99`、測試 blob `69bd9f747d7e62732ee92a75357dd45af60411eb` |

#2196 的審查只涵蓋文件與補丁檔，**不涵蓋 #2206 的工具提交**。[pr-description-seed.md](pr-description-seed.md) 是開立 #2206 之前的草稿，其中「尚未套用／尚未推送」及建立分支的文字已過期，只作歷史紀錄。

### 原始基準與當時分工（2026-12-26 UTC，歷史紀錄）

以下到第 2 節之前是製作補丁當時的狀態，保留原文；目前狀態以上表為準。

查證時間（2026-12-26 UTC）：

| 項目 | 值 |
|---|---|
| `origin/dev` 基準 | `c072343bb89c1562e6d232373e09c282e46faeed` |
| `origin/seed-dev-data-backfill` 基準 | `2a4a388bb41fd2c2cdaa8020bb5bb7bcb0addb1b` |
| 既有 `release.py` 要求 | `product_ops/modeling/release.py:2792-2797` `--data-origin`（choices=`real`, `simulated`，`required=True`；PR #2075 `DEV-FIX-E41027A52C336538`） |
| 未修改檔案 | `product_ops/modeling/release.py`、`.github/workflows/seed-dev-forecast-train.yml` |
| 交付補丁 SHA-256 | `796a1b9bf81397c201f0c0eff742c35243c22c9cdeb21763e37ad8319178fd0a`（`seed-dev-data-backfill.patch`） |

### 當時為何採補丁交接路徑

查核 `git worktree list` 與 `/tmp/oday-*` 後，確認本卡 `ODP-DEV-SEED-TRAIN-ORIGIN-261227` 尚無由 Supervisor 依原生稀疏規則建立的專屬 `seed-dev-data-backfill` 工作樹（`/home/lupin/odayplus` 為共用樹、`/tmp/oday-order-step58-qc9njzcb/tool` 為訂單第 58 步專屬工作樹，兩者均禁止混用）。

依本卡說明與 `#2148`、`#2170`、`ODP-DEV-ORDER-DAY-RECOVERY-261227` 雙分支程序：

- 僅在獨立暫存目錄以 `git show 2a4a388bb41fd2c2cdaa8020bb5bb7bcb0addb1b:.github/scripts/seed_dev_forecast_train_driver.py` 取出目標檔，產出並驗證最小補丁與隔離測試，打包為 [seed-dev-data-backfill.patch](seed-dev-data-backfill.patch)。
- `dev` 工作樹只修改 [product_ops/modeling/README.md](../../../../product_ops/modeling/README.md) 與本證據目錄，**不將** driver 或 seed 測試檔加入 `dev`。兩邊互不合併。

| 分支 | 檔案範圍 | 狀態（當時） |
|---|---|---|
| `task/ODP-DEV-SEED-TRAIN-ORIGIN-261227` → `dev` | `product_ops/modeling/README.md`、`docs/evidence/runtime/ODP-DEV-SEED-TRAIN-ORIGIN-261227/{README.md,pr-description-seed.md,seed-dev-data-backfill.patch}` | 當時送審；現已由 #2196 合併 |
| `seed-dev-data-backfill` 專屬工作樹（待 Supervisor 建立 / Ops 開 PR） | `.github/scripts/seed_dev_forecast_train_driver.py`（+1/-1 行）、`tests/integration/test_seed_dev_forecast_train.py`（新增 556 行） | 當時未套用、未推送；現為 #2206，**未合併** |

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

所有驗證均在 Python 3.12（`UV_PYTHON=3.12`）與隔離暫存目錄執行；未連線 DB、GCS、MLflow 或任何執行環境。

### 3.1 完整 seed 副本驗證（退修後補做，2026-12-27 UTC）

**`29 passed` 只在使用 dev 產品碼時成立。** `seed-dev-data-backfill` 自己的 `product_ops/modeling/release.py` 還沒有 `--data-origin`，套用補丁後直接在 seed 工作樹跑同一套測試會有 16 項失敗，這是預期結果，不是補丁損壞。

固定版本：seed `2a4a388bb41fd2c2cdaa8020bb5bb7bcb0addb1b`、dev `0d737a2b7736e4e7506a3420e7e971cdac879d35`、補丁 SHA-256 `796a1b9b…78fd0a`。三組使用同一份補丁、同一套 29 項測試、同一個依 dev 鎖檔安裝的 Python 3.12.14 環境，指令見第 4 節第 3 項。副本保留 seed 的 `tests/__init__.py`、`tests/conftest.py` 及 fixtures。

| 組別 | 執行方式 | 通過 / 失敗 / 錯誤 / 略過 | Exit Code | 耗時（前景依序） | 實際載入的 `product_ops/modeling/release.py`（SHA-256） |
|---|---|---|---|---|---|
| `direct` | 套補丁後直接在 seed 副本執行 | 13 / 16 / 0 / 0 | `1` | `51.08s` | seed 副本，`ef4895e73075379b191f22fa66013e62aae13751c3a54b9b87fd49e395dab669`（與 seed commit 相同） |
| `pythonpath` | 同上，只加 `PYTHONPATH=<dev 產品碼>` | 13 / 16 / 0 / 0（與 `direct` 同 16 項） | `1` | `35.97s` | 仍是 seed 副本，`ef4895e73075379b191f22fa66013e62aae13751c3a54b9b87fd49e395dab669` |
| `overlay` | 依 workflow 第 59–67 行覆蓋 dev 產品目錄與鎖檔，再還原 seed 兩個資料工具 | **29 / 0 / 0 / 0** | `0` | `72.34s` | 覆蓋後的副本，`f21c6942981fb71fa1c5f439746b0091b5fea3449ccb8521bb621f5917410889`（與 dev commit 相同） |

16 項失敗的原因都是 seed 舊 parser 不認得 `--data-origin`：

- 7 項訓練案例（6 個模型各 1 項，加上「不從環境猜 `real`」1 項）及 2 項「接受顯式 `real`／`simulated`」：舊 parser 以 `unrecognized arguments: --data-origin …` 結束，拋出 `SystemExit(2)`。
- 1 項 `test_train_with_real_parser_exits_2_if_origin_missing`：patched driver 傳入顯式 `--data-origin simulated`，舊 parser 不認得此旗標而在 `release._parser().parse_args(argv)` 直接以 `unrecognized arguments: --data-origin simulated` 拋出 `SystemExit(2)`（未走到後續回傳 `2` 再由 driver 回傳 `1` 的路徑）。
- 6 項「缺少時拒絕」（`test_dev_parser_rejects_missing_data_origin`）：舊 parser 沒有 `--data-origin` 必填參數，缺少時不會拒絕，測試得到 `DID NOT RAISE SystemExit`。

只加 `PYTHONPATH` 無效的原因：seed 樹有 `tests/__init__.py`，pytest 會把該樹的根目錄放到 `sys.path` 最前面，seed 的 `pyproject.toml` 也設定 `pythonpath = ["."]`，兩者都排在 `PYTHONPATH` 之前，所以載入的仍是 seed 舊碼。第一輪是在沒有 `tests/__init__.py` 的空暫存目錄驗證，因此沒有發現。

這 16 項不得以 skip、預設值或 fallback 迴避。實際 workflow 一定先覆蓋 dev 產品碼，`overlay` 才是對應的執行狀態。

### 3.2 第一輪驗證紀錄

下表的 seed 測試（補丁前、補丁後、`git apply` 重跑）是在**只有 driver 與新測試的空暫存目錄**、以 dev `c072343bb8` 產品碼測得，不能代表 seed 工作樹直接執行的結果；seed 端以 3.1 及 3.3 為準。`c072343bb8` 與 `0d737a2b77` 在 workflow 覆蓋的產品目錄及鎖檔沒有差異。

| 驗證項目 | 指令 / 對象 | 結果 | Exit Code |
|---|---|---|---|
| 原始問題重現（7 組） | `python3 -IB /home/lupin/.codex-bjoe/Documents/Codex/2026-12-27/new-chat/verification/seed-training-origin.py "$PANTHEON_STATUS_ROOT"` | 6 個 `seed/<MODEL_SPECS>` + `dev/README`：`before` 皆 exit `2`（缺少 `--data-origin`）；加 `--data-origin simulated` 皆 exit `0`；加 `--data-origin synthetic` 皆 exit `2` | `0` |
| `dev` 宣告回歸 | `UV_PYTHON=3.12 uv run --frozen pytest -q tests/integration/test_model_training_release.py -k test_train_cli_` | `4 passed, 0 failed, 0 skipped`（commit 後由 `task_verification.py run` 綁定最終 HEAD 另存收據） | `0` |
| 更新後 README 範例 parser 驗證 | `.venv/bin/python` 以 `shlex.split` 解析 `## Bounded training` 兩段 bash 範例並送入 `release._parser()` | `real` 與 `simulated` 範例皆 exit `0`；移除 `--data-origin` 或改為 `synthetic` 皆 exit `2` | `0` |
| 補丁前隔離測試（空暫存目錄、dev 產品碼；原 `2a4a388bb4` driver） | `PYTHONPATH="$PWD" .venv/bin/python -m pytest -q --tb=no .../orig/tests/integration/test_seed_dev_forecast_train.py` | `10 failed, 19 passed in 58.49s`（10 項訓練案例全敗，19 項 parser/非訓練案例通過） | `1`（預期失敗） |
| 補丁後隔離測試（空暫存目錄、dev 產品碼；patched driver） | `PYTHONPATH="$PWD" .venv/bin/python -m pytest -v .../patched/tests/integration/test_seed_dev_forecast_train.py` | `29 passed in 52.27s`（0 failed, 0 skipped） | `0` |
| `git apply --check` + `git apply` + 重跑 | 新建空 repo 放入 `2a4a388bb4` 原始 driver，套用 `seed-dev-data-backfill.patch`，`diff -q` 比對一致並重跑 pytest | `git apply --check` / `git apply` 通過；`diff -q` 零差異；`29 passed in 48.32s` | `0` |
| Lint（`ruff check`） | `.venv/bin/python -m ruff check` 對新增測試與 patched driver | 新增 `test_seed_dev_forecast_train.py`：**All checks passed!**；既有 `seed_dev_forecast_train_driver.py` 有 1 筆**既有** `I001`（line 426，不在本次變更範圍，刻意保持 1 行最小 diff 未動） | `0`（測試檔）/ `1`（driver 既有） |

注意：第一輪執行環境的 `$HOME` 為 `/home/lupin/.gemini2-home`，而 repo 位於 `$PANTHEON_STATUS_ROOT`（`/home/lupin/odayplus`），故重現腳本須傳入 `"$PANTHEON_STATUS_ROOT"`。另外 `uv run` 若不指定 `UV_PYTHON=3.12` 會誤選 CPython 3.14（`pgserver==0.1.4` 僅提供 `cp312` wheel）。

### 3.3 以目前版本對 #2206 複驗（2026-12-30 UTC）

3.1 之後，dev 被 workflow 覆蓋的產品目錄已有變動（`release.py`、`pyproject.toml`、`uv.lock` 未變），seed 也合入了 #2269，所以依第 4 節第 3 項重跑。只把 `SEED` 與 `DEV` 換成下列版本，並加一段核對：兩個副本中套用補丁後的 driver 與測試檔，blob 都與 #2206 的 `a5c4aed26cd69992efb3b5dd52c942836cebeee9` 相同。

固定版本：seed `92f8dafbef6bf4f41edef548a4dc74d842465890`、dev `01acfd0fa95e718a443c6feb3cd87d6a9c574f23`、補丁 SHA-256 `796a1b9bf81397c201f0c0eff742c35243c22c9cdeb21763e37ad8319178fd0a`（核對通過）。三組前景依序執行，整段腳本 exit `0`。

| 組別 | 通過 / 失敗 / 錯誤 / 略過 | Exit Code | 起訖（UTC） | 耗時 | 實際載入的 `release.py`（SHA-256） | JUnit SHA-256 |
|---|---|---|---|---|---|---|
| `direct` | 13 / 16 / 0 / 0 | `1` | 16:10:07–16:11:32 | `84.62s` | seed 副本，`ef4895e73075379b191f22fa66013e62aae13751c3a54b9b87fd49e395dab669` | `0cdc9a9f0fb263d34d4a91b1bced810d25578c4be6e0e69d64ae52d4909c9b4e` |
| `pythonpath` | 13 / 16 / 0 / 0 | `1` | 16:11:33–16:13:50 | `136.52s` | seed 副本，`ef4895e73075379b191f22fa66013e62aae13751c3a54b9b87fd49e395dab669` | `ef2fe2b69a2ecf623c802a41e659dc830abd0d538495525bdf33dee56a59ce50` |
| `overlay` | **29 / 0 / 0 / 0** | `0` | 16:13:54–16:18:14 | `255.23s` | 覆蓋後的副本，`f21c6942981fb71fa1c5f439746b0091b5fea3449ccb8521bb621f5917410889` | `96f3b7f482b11db771dd2c7bd7872791e9ddcd1c48158e884c1ec76d2d274656` |

- 前兩組的 16 項失敗，項目與原因分布都和 3.1 相同。主機負載高，耗時不可與 3.1 比較。
- dev 既有 CLI 回歸（`test_train_cli_`）在 dev `01acfd0fa9` 的工作樹為 `4 passed`，exit `0`。
- `git diff --check` 對 #2206 通過。Ruff：測試檔通過；driver 仍只有第 426 行既有的 `I001`。
- 執行期間 dev 前進到 `5f5d562471cc4f73e27dc8b71c720b77361babbf`（#2256）。它沒有改動 workflow 覆蓋的任何路徑，因此本次結果仍適用。
- 呼叫鏈核對：seed 的 workflow（blob `6054a17a75e7ee37d9c631f460a1c27e01cf2aba`，與原基準相同）執行 driver；`ACTION=train` 逐版本呼叫 `release.main`，固定傳入 `--data-origin simulated`，沒有可改成 `real` 的輸入或環境變數。這只固定標示，不檢查資料實際來源，第 5 節的使用限制仍然必要。
- 本次未載入真實資料，未連線雲端，未執行 workflow、訓練或任何模型操作。

## 4. 可重現離線指令

1. 7 組 CLI 缺失重現（選用，腳本只在本機，Ops 不需要存取）：

   ```bash
   python3 -IB /home/lupin/.codex-bjoe/Documents/Codex/2026-12-27/new-chat/verification/seed-training-origin.py "$PANTHEON_STATUS_ROOT"
   ```

2. dev 既有 CLI 回歸（在 dev 工作樹執行，須使用 Python 3.12）：

   ```bash
   UV_PYTHON=3.12 uv run --frozen pytest -q tests/integration/test_model_training_release.py -k test_train_cli_
   ```

3. seed 端驗證。可在 seed 專屬工作樹或本 repo 任何工作樹執行，存成檔案後用 `bash <檔案>` 執行。需要 `git`、`uv`、Python 3 和 `bwrap`。

   - 只從 git 物件匯出到 `mktemp` 副本，不改目前工作樹與 index。**覆蓋用的 dev 產品檔與鎖檔只存在副本，不得複製回 seed 工作樹，也不得提交**；seed PR 只能有補丁內的兩個檔案。
   - `git fetch` 與 `uv sync` 會連到 git 遠端與套件來源（本次實跑設 `UV_OFFLINE=1`，套件只取自本機快取）；測試本身在無網路的 namespace 執行。
   - 三組測試依序在前景執行（禁止背景化），逐組保留原程序退出碼、單調時鐘耗時、起訖 UTC 時間、JUnit 統計及實際載入的 `release.py` 路徑與 SHA-256。結果須為 exit `1`、`1`、`0`，且 `overlay` 為 `total=29 passed=29 failed=0 error=0 skipped=0`。前兩組失敗是用來證明原因，不是待修項目。

```bash
set -euo pipefail
SEED=2a4a388bb41fd2c2cdaa8020bb5bb7bcb0addb1b
DEV=0d737a2b7736e4e7506a3420e7e971cdac879d35
PATCH_COMMIT=53d65d7865ab5737dca141feeeafe50442f2f105
PATCH=docs/evidence/runtime/ODP-DEV-SEED-TRAIN-ORIGIN-261227/seed-dev-data-backfill.patch
TEST=tests/integration/test_seed_dev_forecast_train.py
RELEASE=product_ops/modeling/release.py
cd "$(git rev-parse --show-toplevel)"
git fetch --quiet origin dev seed-dev-data-backfill pull/2196/head

# 拋棄式副本：只從 git 物件匯出，不動目前工作樹與 index；受保護路徑不匯出。
T="$(mktemp -d)"; mkdir "$T"/{seed,dev,overlay,home,tmp,plugin}
export GIT_CEILING_DIRECTORIES="$T"
KEEP_OUT=(':(exclude,glob)**/tests/sources/**' ':(exclude,glob)**/test_listing_production_asset.py*' ':(exclude,glob)**/*\\*')
git archive "$SEED" -- . "${KEEP_OUT[@]}" | tar -x -C "$T/seed"
git show "$PATCH_COMMIT:$PATCH" > "$T/seed.patch"
echo "796a1b9bf81397c201f0c0eff742c35243c22c9cdeb21763e37ad8319178fd0a  $T/seed.patch" | sha256sum -c -
(cd "$T/seed" && git apply --check --whitespace=error "$T/seed.patch" && git apply "$T/seed.patch")

# 同 seed-dev-forecast-train.yml 第 63-64 行：先覆蓋 dev 產品目錄與鎖檔，再還原 seed 兩個資料工具。
git archive "$DEV" -- apps modules shared packages pipelines services models product_ops solver \
  infra/vendor pyproject.toml uv.lock "${KEEP_OUT[@]}" | tar -x -C "$T/dev"
cp -a "$T/seed/." "$T/overlay/"; cp -a "$T/dev/." "$T/overlay/"
git archive "$SEED" -- product_ops/data_platform/synthetic_source.py \
  product_ops/data_platform/seed_sample_mongo.py | tar -x -C "$T/overlay"

# 依 dev 鎖檔安裝到暫存 venv（三組共用），測試本身在無網路 namespace 執行。
(cd "$T/overlay" && UV_PYTHON=3.12 UV_PROJECT_ENVIRONMENT="$T/venv" uv sync --quiet --frozen --compile-bytecode)
cat > "$T/plugin/loaded_from.py" <<'PY'
import hashlib, sys
def pytest_unconfigure(config):
    f = sys.modules["product_ops.modeling.release"].__file__
    print("LOADED", f, hashlib.sha256(open(f, "rb").read()).hexdigest())
PY
cat > "$T/count.py" <<'PY'
import sys, xml.etree.ElementTree as E
c = list(E.parse(sys.argv[1]).iter("testcase"))
n = {k: sum(x.find(k) is not None for x in c) for k in ("failure", "error", "skipped")}
print(f"total={len(c)} passed={len(c) - sum(n.values())} failed={n['failure']} error={n['error']} skipped={n['skipped']}")
PY
run() {  # run <名稱> <副本> <PYTHONPATH>（依序前景執行，禁止背景化）
  local started finished t0 t1 rc
  started="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  t0="$(python3 -I -c 'import time; print(f"{time.monotonic():.6f}")')"
  if env -i PATH=/usr/bin:/bin HOME="$T/home" TMPDIR="$T/tmp" LC_ALL=C.UTF-8 PYTHONPATH="$3" \
    OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 \
    bwrap --unshare-all --die-with-parent --ro-bind / / --dev /dev --proc /proc --bind "$T" "$T" \
    --chdir "$T/$2" "$T/venv/bin/python" -m pytest -q -p no:cacheprovider -p loaded_from \
    --tb=line --junitxml="$T/$1.xml" "$TEST" > "$T/$1.log" 2>&1; then
    rc=0
  else
    rc=$?
  fi
  t1="$(python3 -I -c 'import time; print(f"{time.monotonic():.6f}")')"
  finished="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "$rc" > "$T/$1.exit"
  python3 -I -c 'import sys; print(f"{float(sys.argv[2]) - float(sys.argv[1]):.2f}")' "$t0" "$t1" > "$T/$1.dur"
  printf '%s %s\n' "$started" "$finished" > "$T/$1.times"
}
run direct     seed    "$T/plugin"
run pythonpath seed    "$T/plugin:$T/dev"
run overlay    overlay "$T/plugin"

for ref in "$SEED" "$DEV"; do echo "GIT $ref $(git show "$ref:$RELEASE" | sha256sum | cut -d' ' -f1)"; done
for n in direct pythonpath overlay; do
  read -r started finished < "$T/$n.times"
  echo "== $n exit=$(cat "$T/$n.exit") duration=$(cat "$T/$n.dur")s started=$started finished=$finished"
  python3 -I "$T/count.py" "$T/$n.xml"
  grep '^LOADED' "$T/$n.log"
done
for f in product_ops/data_platform/{synthetic_source,seed_sample_mongo}.py; do cmp "$T/seed/$f" "$T/overlay/$f"; done
test "$(cat "$T/direct.exit") $(cat "$T/pythonpath.exit") $(cat "$T/overlay.exit")" = "1 1 0"
echo "logs: $T"
```

實跑結果（2026-12-27 01:25:29 UTC 完成，前景依序執行，整段腳本 exit `0`；`$T` 代表暫存目錄）：

```text
$T/seed.patch: OK
GIT 2a4a388bb41fd2c2cdaa8020bb5bb7bcb0addb1b ef4895e73075379b191f22fa66013e62aae13751c3a54b9b87fd49e395dab669
GIT 0d737a2b7736e4e7506a3420e7e971cdac879d35 f21c6942981fb71fa1c5f439746b0091b5fea3449ccb8521bb621f5917410889
== direct exit=1 duration=51.08s started=2026-12-27T01:22:48Z finished=2026-12-27T01:23:40Z
total=29 passed=13 failed=16 error=0 skipped=0
LOADED $T/seed/product_ops/modeling/release.py ef4895e73075379b191f22fa66013e62aae13751c3a54b9b87fd49e395dab669
== pythonpath exit=1 duration=35.97s started=2026-12-27T01:23:40Z finished=2026-12-27T01:24:16Z
total=29 passed=13 failed=16 error=0 skipped=0
LOADED $T/seed/product_ops/modeling/release.py ef4895e73075379b191f22fa66013e62aae13751c3a54b9b87fd49e395dab669
== overlay exit=0 duration=72.34s started=2026-12-27T01:24:16Z finished=2026-12-27T01:25:29Z
total=29 passed=29 failed=0 error=0 skipped=0
LOADED $T/overlay/product_ops/modeling/release.py f21c6942981fb71fa1c5f439746b0091b5fea3449ccb8521bb621f5917410889
logs: $T
```

上面是 2026-12-27 的原始紀錄；目前版本的結果見 3.3。workflow 實際執行時取當下最新的 dev。若 seed 或 dev 的產品目錄在合入前又有變動，Ops 應把 `SEED`、`DEV` 換成當時的完整 SHA 重跑，並記錄新結果。

## 5. 待 Supervisor / Ops 處理與原模型卡接回清單

### 使用限制：只限 DEV 模擬資料

- 補丁讓 driver 對全部 6 個 `MODEL_SPECS`（`forecastops`、`avm`、`listing_property_avm`、`sitescore`、`heatzone`、`avm-liquidity`）一律傳 `--data-origin simulated`。driver 不會檢查資料實際來源，所以**六個模型都只有在訓練資料確定是 DEV 模擬資料時才能使用**。
- `listing_property_avm` 的標籤契約是官方 MOI／NTPC 實價成交（`models/model_ready/contracts.py:253` 的 `ls_listing_property_official_sale_v1`，及 `product_ops/modeling/README.md` 的 NTPC 段落）。**含 MOI／NTPC 真實官方成交標籤的資料不得使用此 driver 訓練**，否則真實資料會被錯標為 `SIMULATED`。其他模型若含真實資料，同樣不得使用。
- 真實資料要走哪條訓練路徑，由負責人另行決定，不在本卡範圍。不得為此在 driver 猜測來源，或增加預設值、skip、fallback。

### 待辦（各項分開追蹤，前一項完成不代表後一項完成）

已完成，**不要重做**：

- [x] **建立工具分支並套用補丁**：分支 `fix/seed-dev-forecast-train-origin-261227` 已自 seed `0df15c8181e447b9f90a3029dc49571185664ee7` 建立，補丁（SHA-256 `796a1b9bf81397c201f0c0eff742c35243c22c9cdeb21763e37ad8319178fd0a`）已提交為 `a5c4aed26cd69992efb3b5dd52c942836cebeee9`，只含 `.github/scripts/seed_dev_forecast_train_driver.py` 與 `tests/integration/test_seed_dev_forecast_train.py`。提交的 trailer 記錄實作者為 Codex，審查者為 `pending-independent-review`。
- [x] **開立工具 PR**：即既有草稿 #2206，base 為 `seed-dev-data-backfill`。不要另開 PR 或改 base。該 workflow 的 `on.push.paths` 只監看 `.github/workflows/seed-dev-forecast-train.yml`，合併這兩檔**不會**觸發它。
- [x] **文件 PR 審查、CI 與合併讀回**：#2196 由 Antigravity2、Claude、Antigravity4 先後實作，Codex 審查。前一版 `53d65d7865` 的 CI run `52028406498` 全部 job 成功，當時的 `task-review-gate` 失敗是退修造成；合併版本 `b895d171619dafc7ca42b0cc970e2ee37682c4a4` 的檢查為 34 項成功、1 項略過、0 項失敗，合併提交 `4484d010f2725d5f3b37a1cf453d37c818ae9b44`。

尚待處理：

- [ ] **獨立審查（兩個版本分開判斷）**：`ODP-DEV-SEED-TRAIN-ORIGIN-261227-REVIEW` 指派 Pi，依 #2195／#2269 的兩分支獨審先例辦理。Pi 須先核實自己從未參與兩邊實作，再分別審查 (a) 本次文件 PR 的完整 HEAD SHA，(b) #2206 的 `a5c4aed26cd69992efb3b5dd52c942836cebeee9`，並在正式交接寫明兩個完整 SHA、兩個工具檔的檢查與各自的裁決。文件 PR 通過不等於 #2206 通過。任一端版本改變、審查資格不足或證據不全時，保留待決。
- [ ] **Ops：替代檢查**：#2206 的 base 不在 `ci.yml` 的 `pull_request` 分支（`main`、`dev`）內，不會自動執行 CI，目前沒有任何檢查紀錄。由 Ops 決定並記錄替代的必要檢查；第 3.3 節的離線結果可供參考，但不能代替這項決定。
- [ ] **Ops：合併 #2206**：須先有獨立審查與替代檢查的決定，並確認 #2206 的 HEAD 仍是審查過的完整 SHA，再依既有程序合併。合入前若 seed 或 dev 的產品目錄有變動，依第 4 節第 3 項以當時的完整 SHA 重跑。覆蓋用的 dev 產品檔不得提交。
- [ ] **合併讀回**：#2206 合併後，讀回實際合併進 `seed-dev-data-backfill` 的 commit SHA，與 #2196 的合併提交一併記錄到 `ODP-PRODUCTION-MODEL-REGISTRY-001`。
- [ ] **限制重申**：完成文件、離線驗證或獨立審查**都不**代表 `seed-dev-data-backfill` 已修好，也**不**授權任何 live inventory、訓練、登錄、部署、promote 或訂單結清／重讀操作；上述實際執行仍需既有治理與真人核准。
