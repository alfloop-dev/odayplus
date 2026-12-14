# EMGI readback 第六輪離線開發收據

Task: `ODP-EMGI-CONSUMER-READBACK-261213-DEV`  
Owner: Pi / Reviewer: Codex2  
原卡：`ODP-EMGI-CONSUMER-READBACK-261213`

## 基準及獨立差異

- 原候選基準：`4cd335c2ccc5c26ceb8d4333c8edd0c9543692f7`，包含第三、四、五輪修正。
- 本分支從 dev 開出；`22e5a6739f12` 僅匯入原候選相對共同基準的十檔變更，保留 dev 上其他改動，未操作原分支。
- 第六輪反例 anchor：`0af63ae9d681`；修補：`d1d7ceea29b7`。
- 獨審程式增量：`git diff 22e5a6739f12..d1d7ceea29b7`，僅 client、repository 與既有兩檔測試。
- 後續原卡獲准續行時，接回上述**合併增量**，不是再次匯入 baseline anchor；仍須在同一原候選重新審查與回歸。

## 已重現／移除的舊行為

1. DataGap 文件根及每筆版本未驗證；records 解碼失敗遭 `except Exception: pass` 吞掉。
   現在兩個既有入口都先用 `DataPlatformClient.validate_product_version_envelope` 驗證，再解碼，錯誤沿既有 BFF 結構化錯誤返回，不回傳部分成功。
   `emgi.data-gap.v1` 沒有獨立 pin；使用 checksum-verified coverage-surface schema 的 `DataGapDocument` / `DataGap` 定義，未改 pin 或 generated client。
2. Coverage 可同時為 ready 且含 blocking reason / blocking blocker；非字串 blocker.surface_id 在 `.strip()` 產生 500。
   現有 validator 拒絕矛盾，包含 cell 的明示 blocking reason；先檢查型別，再比對 blocker target。
3. Listing history 的 null days_on_market 被當作可略過數值；list/dict 識別碼在 dict/set 查找產生 TypeError。
   現有數值 validator 對此必填欄位拒絕 null；身分比對先檢查字串型別。client → facade → bridge 不得形成可用證據或 allow audit。

初次 `-k round6` 基準執行 exit 1，共 16 個失敗參數案例；其中 reason 控制組另有空 fixture 陣列的 IndexError，已修正該測試，不能把這個 fixture 錯誤算作產品缺陷。其餘案例已重現上述三組問題。修後補了合法 ready/blocked、v1 文件／records、零天數、缺欄、非有限數值，以及租戶缺失／外租戶／衝突控制組。

## 驗證收據

程式與測試內容：`d1d7ceea29b7`。

```text
git diff --check origin/dev...HEAD
exit 0

env UV_PYTHON=3.12 uv run --frozen pytest -q \
  tests/integration/test_market_data_facade.py \
  tests/integration/test_listing_platform_observations.py \
  tests/contract/test_market_intelligence_api.py \
  --junitxml=<worker scratch>/verified.xml
exit 0; JUnit: tests=231, failures=0, errors=0, skipped=0
```

三檔測試由原 terminal exit code 判定完成；測試數來自同次 JUnit，不為計數重跑。只加 JUnit 輸出旗標，未變更測試選擇。先前一次擴充後執行遭工具 120 秒 timeout，沒有完成收據，未宣稱成功；上述是其後 600 秒工具上限內正常完成的收據。

四個第六輪 Python 檔案的 `uv run --frozen ruff check` exit 0。
唯一測試警告為既有 Starlette TestClient/httpx deprecation。

## 邊界

- 租戶／授權檢查順序保留；records 也拒絕衝突租戶。未增加 matcher、repository、registry、保存路徑或 fallback。
- 測試使用既有 TestClient、in-memory transport、facade、bridge；不是實際 provider 或發布證據。
- 本卡僅離線開發。未修改／推送原 task branch，未操作原 PR，未真實發布或 LIVE 驗收。
- 原卡續行核准、原生核准、原 PR、獨立審查、必要 CI 及外部驗收皆保留，不能以本收據宣稱完成。
