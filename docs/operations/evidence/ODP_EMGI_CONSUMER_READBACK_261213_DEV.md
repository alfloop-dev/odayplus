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

## 首次送審驗證收據（歷史版本）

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

## PR #1947 退修增量

審查基準：`0e7c47ef66fb458d62a2c06338fccd87b9431458`。
反例 anchor：`8832edcb9e0c`；本次獨審增量從該基準起核對，不重匯原候選。

- 移除兩組 DataGap records 測試的 `fetch_document` monkeypatch，改用空的原
  `InMemoryDataPlatformTransport`，只透過 `store_record` 建立 records-only 路徑。
  合法 gap 在加 transport 租戶欄位前通過 pinned `DataGap` schema；文件也先排除
  transport 租戶 envelope 後核對 pinned `DataGapDocument`，未更動 pin。
- Transport 保留真文件優先；DataGap 找不到文件時返回 None，讓 repository 走
  原有 `query_records` 逐筆版本與解碼驗證，不再把首筆 record 冒充文件。
  合法清單／明細 200，後筆錯版、缺版本或缺欄整批 422；外租戶不可讀。
- 現有 raw envelope validator 依 pinned required 拒絕缺 `gaps`，在 generated
  decoder 預設空陣列之前失敗。明示 `[]` 合法；另存不同 gap_id 的 records 證明
  壞文件不 fallback、空文件不 fallback、有效文件優先。租戶檢查仍先於解碼。
- 現有數值 validator 不再把 int 轉 float；整數直接比較 pinned 界限，浮點仍查
  finite。原參數 `days_on_market=-(10**400)` 在 client、facade、bridge 都回
  `status_histories.days_on_market:minimum` 結構化錯誤，不能形成 allow audit；0 保留可用。

重現收據：指定三檔加 `-k 'round6_data_gap or data_gap_document_required or negative-huge-int'`
及 JUnit 輸出，原 terminal exit 1；20 cases、5 failures（其餘控制組通過）。
五例為巨大負天數、records 後筆錯版／缺版本、合法 records-only、文件缺 gaps。
第一次重現中的 schema assertion 曾誤把 transport tenant_id 視作 pinned 文件欄位；
已修正 assertion 並重新重現，未把該測試錯誤算作產品缺陷。
修補後 focused `-k 'round6 or data_gap_document_required'` exit 0，42 cases 通過。

最終同版三檔回歸與 `git diff --check origin/dev...HEAD` 在提交後執行；
**最新候選 SHA、完整命令、exit code、JUnit 統計與 log 雜湊以 PR #1947 的 owner
verification comment 為準**，不可沿用上節歷史版本的 231-case 收據。
本文件不聲稱新候選的 CI 已通過；CI 與 Codex2 獨審仍須核對新 head。

## 邊界

- 租戶／授權檢查順序保留；records 也拒絕衝突租戶。未增加 matcher、repository、registry、保存路徑或 fallback。
- 測試使用既有 TestClient、in-memory transport、facade、bridge；不是實際 provider 或發布證據。
- 本卡僅離線開發。未修改／推送原 task branch，未操作原 PR，未真實發布或 LIVE 驗收。
- 原卡續行核准、原生核准、原 PR、獨立審查、必要 CI 及外部驗收皆保留，不能以本收據宣稱完成。
