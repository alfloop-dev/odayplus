**合併不會寫入 dev。** 合併只執行 `offline-check`：核對計畫與訂單清單的雜湊，沒有 dev environment、沒有密鑰、不連線。資料全部為 SIMULATED。

## 新增
- `.github/workflows/seed-dev-orders-reread.yml`
- `.github/scripts/seed_dev_orders_reread_driver.py`
- `tests/integration/test_seed_dev_orders_reread.py`

不修改任何既有檔案，也不觸發其他 seed-dev workflow（有測試）。

## 用途
每個寫入操作都要手動觸發，並輸入確認字串與五項核准資訊。
- `check`：只讀。
- `restore`：還原 `d665b471` 之後被刪除的 145 筆模擬訂單。名單、商家或任一筆雜湊不符，整批不寫。
- `reread`：依已審查的 57 步計畫重讀與核准結清，再補每日證明（步驟 58）。任何一步失敗就停止，可續跑。

重讀與結清只呼叫 `dev` 既有的 `product_ops.data_platform.backfill`；是否結清只讀 `model_ready.order_run_settlements`。每次寫入前後都會核對未結清清單、5 筆原 run、既有訂單時間與核准紀錄。

## 與每日餵送
共用 `seed-dev-orders-daily` group，不會同時執行。每次觸發只有一個寫入 job，並先在組外確認沒有其他載入，所以不會擠掉等待中的餵送。餵送到點時，工具在目前步驟後讓出。

## 審查重點
- 每日餵送的讓出與不擠掉等待中的 run，依 GitHub 文件設計，本機只能測試判斷邏輯。
- 尚未在 GitHub runner、Atlas 或 Cloud SQL 執行。

## 合併後
操作手冊在 `dev` 分支：`docs/evidence/runtime/ODP-DEV-ORDER-RUN-SETTLEMENT-261223/README.md` 第 4 至 8 節。寫入需蔡尚志或 Ops 另行核准。回復：revert 本 PR，同樣不寫入 dev。

🤖 Generated with [Claude Code](https://claude.com/claude-code)
