## DEV-FIX-707C73B7A9DFA95F 驗證證據（產品碼 58612a9d7d，基準 b44a0bb8b8）

PR #2324。共用問題 listing-history-read-contention，原卡 ODP-P10-GANTT-VIEW-TOGGLE-CONTRAST-261227。合併後交回原卡同步 dev，並執行正式完整產品 E2E。F11 正式驗收保留。

本輪先把 origin/dev 359b6d61e0 正常合併進分支（a2e47860bd，無衝突），再加入本目錄的檔案。五個產品與測試檔案與 58612a9d7d 完全相同，所以下面的量測仍適用。

### 1. 更正與結論
**更正 PR 留言 8284228819。** 該留言第 4 節的三句因果敘述撤回，以本頁為準：

| 原敘述 | 更正 |
|---|---|
| 「差距只來自服務端修正」 | 撤回。該輪兩版的主機壓力相近，但沒有獨占主機，不能排除其他因素。 |
| 「差異來自環境」 | 撤回。沒有資料能指出原因。 |
| 「主機爭用本身就足以造成逾時」 | 撤回。PSI 是整台主機在該輪的觀察值，不能證明延遲的原因。 |

**可以確定的**
- 單筆 history 與照片讀取不再建立全量快照，取件與可見性投影的時間隨之消失。
- 切換物件、讀取者或卸載時，瀏覽器會取消被取代的 history 請求，過期結果不會覆蓋新資料。
- 五秒內完成的 decide：原始批次修正版 84/90、基準 90/90，其中上線組合（修正且會取消）30/30。重建批次修正版 60/60、基準 30/30。兩批不合併。

**不能宣稱的**
- 正式環境的五秒逾時已經解決。六筆超限的原因未定，樣本也太小。
- 瀏覽器取消會停止服務端工作。已送達的請求仍會執行完（第 4 節）。
- 隔離量測等於甘特圖的完整產品負載通過。

### 2. 交付檔案與還原

| 檔案 | 內容 |
|---|---|
| `evidence.md` | 本頁 |
| `tools.md` | 五個工具的完整原始碼與雜湊（compare.sh、seed_bench.py、bench2.py、reconcile.py、run_e2e.sh） |
| `original-requests.csv`、`rebuild-requests.csv` | 原始四輪與重建兩輪的逐請求紀錄 |
| `playwright-342-1029.json`、`playwright-terminal.txt` | 本機兩案的報告與終端退出紀錄 |
| `ci-342-1029.json` | 正式 CI 兩案的報告摘錄 |
| `SHA256SUMS` | 以上檔案的雜湊 |

這些檔案都是合成資料或測試報告，本機路徑已換成佔位字。工具只以 `tools.md` 交付一次，不另外提交同一份程式。

`extract.py` 收在本頁，沒有另存成 `.py`。庫內任何新的 `.py` 都要登錄到 `docs/audits/code-boundary-inventory.csv`，該檔不在本卡範圍。還原方式如下，雜湊不符就停止：

```bash
set -eu
cd docs/evidence/runtime/DEV-FIX-707C73B7A9DFA95F
sha256sum -c SHA256SUMS
NEW=$(mktemp -d)
sed -n '/^<!-- file:extract.py -->$/,/^<!-- end -->$/p' evidence.md | sed '1,3d' | sed '/^```$/,$d' > "$NEW/extract.py"
echo "1520c98a287c8c0af02d4728648186d7e95bd7e3f7c2d8a786b91ec6f0e7b250  $NEW/extract.py" | sha256sum -c
python3 "$NEW/extract.py" tools.md "$NEW/bench"
python3 "$NEW/bench/reconcile.py" original-requests.csv      # 第 3、4 節的原始表格
python3 "$NEW/bench/reconcile.py" rebuild-requests.csv       # 第 3、4 節的重建表格
bash "$NEW/bench/compare.sh" <repo clone> "$NEW/work"        # 約 7 分鐘，重跑整個對照
```

<details><summary>extract.py</summary>

<!-- file:extract.py -->

```python
#!/usr/bin/env python3
"""python extract.py <local markdown> <new directory>: restore the listed files, or stop with nothing written."""
import hashlib
import re
import sys
from pathlib import Path

ALLOWED = ("compare.sh", "seed_bench.py", "bench2.py", "reconcile.py", "run_e2e.sh")
text = Path(sys.argv[1]).read_text(encoding="utf-8")
blocks = re.findall(r"<!-- file:([^\n]+?) -->\n\n```(?:bash|python)\n(.*?)```\n", text, re.S)
listed = dict(re.findall(r"^\| (\S+) \| [^|]* \| `([0-9a-f]{64})` \|$", text, re.M))
if sorted(n for n, _ in blocks) != sorted(ALLOWED) or sorted(listed) != sorted(ALLOWED):
    raise SystemExit("file list differs from the allowed names")
for name, body in blocks:
    if hashlib.sha256(body.encode()).hexdigest() != listed[name]:
        raise SystemExit(f"{name}: sha256 differs from the table")
target = Path(sys.argv[2])
target.mkdir()  # refuses an existing directory
for name, body in blocks:
    with open(target / name, "x", encoding="utf-8") as f:
        f.write(body)
    print("ok", name, listed[name])
```
<!-- end -->

</details>

<details><summary>原件 13 個檔案的雜湊（接手時全部核對相符）</summary>

本目錄的 `tools.md`、兩份 CSV、三份瀏覽器紀錄與原件逐位元相同。`evidence.md` 是原件加上本輪的更正與補驗，所以雜湊不同。其餘六個程式檔由上面的指令還原。

```text
f52054656a79886af9d7add9c23c5137ddb21138cd56a7aa57c1949f610542ce  bench2.py
44703ec9a7897edbd0ce6ed7c05d2aaf20029d8b1822431a8721dc887bc48d72  ci-342-1029.json
5e7c00575c37f774ba495c04cf736732fedf7e26d08c042d0a61a605d00b92c5  compare.sh
5d0fd9db4b25c9bd57d7c32236a18f6cbb7187dd2fc02bdced67d52d5dda311e  evidence.md
1520c98a287c8c0af02d4728648186d7e95bd7e3f7c2d8a786b91ec6f0e7b250  extract.py
ecdb0239a0255b4d8bbb0116ea2fc2697731e430928cc28ce9a4cfc9a218e5c1  original-requests.csv
cf1f7eb5aca7c6210b48e5507bbdbffa993a725be318435c77937926e7865d10  playwright-342-1029.json
a0dfd38243a1dc1edb8f8dfdd72ab5a26ff90c9d3580899fec3bddde623d86ad  playwright-terminal.txt
ba937c1bd1f58b03b722390a303a9504f02cc4467da2d65aa8866d038a174cc2  rebuild-requests.csv
d963e873c217777af950943af5d5dae09523e0d6d86c9c25055270ef3b12ec6a  reconcile.py
4e4ea24da9b700fae1f65fb22160c63b7a27cabf39bdc26923fb77ab1e0a1848  run_e2e.sh
96926e104541961d3ad32a29ff7b8f55f9fefc77c76425b041372f7de8b5e78a  seed_bench.py
9af86964fe6f5c54aa0828248455c1a962d9e3c64a51d3c41c00ad9def04db1c  tools.md
```

</details>

**輸入資料的重建。** `seed_bench.py` 保留原函式。原函式用隨機 UUID，不能逐位元重現原檔。固定識別碼與寫入時間後，兩版程式產生的檔案逐位元相同。將隨機識別碼依出現順序編號後，原檔與重建檔的內容摘要相同。

| | 原始 | 重建 |
|---|---|---|
| bench-shared.sqlite3 | `eb45f7d6…9dfb6` | `cd5a5642…f9999e` |
| bench-shared-seed.json | `4d1d52df…ff075a` | `b1cf68f7…c9414ee` |
| 內容摘要 | `a5ea7a16…b4bab5e` | `a5ea7a16…b4bab5e` |

**本輪還原核對。** 在空目錄只用本目錄的檔案還原，五個工具與原件逐位元相同，用還原的 `seed_bench.py` 重建的兩份輸入與內容摘要都等於上表的重建值，兩份 CSV 重新對帳的結果與第 4 節的表格相同，退出碼皆為 0。完整的 compare.sh 在前一輪以空環境實跑過，本輪沒有重跑。

### 3. 五秒內完成的 decide

| 組合 | 原始第 1 至 4 輪 | 重建 2 輪 |
|---|---|---|
| 基準，不取消 | 60/60 | 30/30 |
| 基準，會取消 | 30/30 | 未跑 |
| 修正，不取消 | 54/60 | 30/30 |
| 修正，會取消（上線組合） | 30/30 | 30/30 |
| 基準合計 | 90/90 | 30/30 |
| 修正合計 | 84/90 | 60/60 |

兩批分開計算，不合併。所有有 HTTP 回應的請求都是 200，沒有未知終態。

**六筆超限**（全部在「修正，不取消」，終態皆為 HTTP 200，客戶端期限由量測腳本事後以 5000 ms 判定）

| 執行 | 請求 | 情境 | ms | 狀態載入 | service 重建 | decide 本體 |
|---|---|---|---|---|---|---|
| 1-fixed-keep | r3-d | 快速切換 | 5822 | 759 | 991 | 599 |
| 4-fixed-keep | s1-d | 單獨 | 6221 | 1509 | 3701 | 90 |
| 4-fixed-keep | s4-d | 單獨 | 8924 | 1314 | 4658 | 440 |
| 4-fixed-keep | o0-d | 重疊 | 13693 | 2048 | 2909 | 35 |
| 4-fixed-keep | o1-d | 重疊 | 11533 | 434 | 1271 | 77 |
| 4-fixed-keep | o2-d | 重疊 | 17228 | 1300 | 1609 | 111 |

- 其中兩筆是單獨 decide，當時沒有任何 history 請求，本卡也沒有修改 decide 的路徑。
- 六筆的原因都無法由這些資料判定。重建的兩輪沒有再出現，目前沒有可重現的本卡退步。樣本只有每組 30 筆，不能證明不會再發生。
- 這是隔離資料的結果，不算 Gantt 完整負載通過。

### 4. 逐輪對帳：取消與服務端終態
取消只結束客戶端等待。已送到服務端的請求仍會執行完成，原始與重建都沒有例外。快速切換情境合計：

| 批次與組合 | 發出 | 嘗試取消 | 客戶端取消 | 客戶端 200 | 服務端受理且完成 | 未到服務端 |
|---|---|---|---|---|---|---|
| 原始，修正會取消 | 60 | 50 | 50 | 10 | 59 | 1 |
| 原始，基準會取消 | 60 | 50 | 50 | 10 | 52 | 8 |
| 重建，修正會取消 | 60 | 50 | 48 | 12 | 55 | 5 |

重建有兩筆（1-fixed-cancel 的 r2-h1、r3-h2）呼叫了取消但仍收到 200，所以嘗試數與實際取消數分列。這是量測腳本的 Python 客戶端，原因未再追查，不代表瀏覽器行為。

下表的階段欄為每筆 history 的中位數 ms。

**重建**

| 執行 | 情境 | decide HTTP 200 | 五秒內 | decide 中位／最慢 | history 發出 | 嘗試取消 | 客戶端取消 | 客戶端 200 | 未知 | 服務端受理 | 服務端完成且 200 | 未到服務端 | 全量快照 | 取件 | 可見性 | 組裝 | 狀態載入 | service 重建 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1-base-keep | 單獨 | 5/5 | 5/5 | 556／669 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | - | - | - | - |
| 1-base-keep | 重疊 | 5/5 | 5/5 | 2282／2693 | 15 | 0 | 0 | 15 | 0 | 15 | 15 | 0 | 15 | 35.86 | 123.89 | 0.74 | 211.00 | 218.00 |
| 1-base-keep | 快速切換 | 5/5 | 5/5 | 3526／3858 | 30 | 0 | 0 | 30 | 0 | 30 | 30 | 0 | 30 | 36.98 | 145.56 | 0.94 | 247.50 | 263.00 |
| 1-fixed-cancel | 單獨 | 5/5 | 5/5 | 534／553 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | - | - | - | - |
| 1-fixed-cancel | 重疊 | 5/5 | 5/5 | 1578／1846 | 15 | 0 | 0 | 15 | 0 | 15 | 15 | 0 | 0 | 0.01 | 0.19 | 0.67 | 114.00 | 155.00 |
| 1-fixed-cancel | 快速切換 | 5/5 | 5/5 | 2114／2247 | 30 | 25 | 23 | 7 | 0 | 25 | 25 | 5 | 0 | 0.01 | 0.22 | 0.91 | 171.00 | 268.00 |
| 1-fixed-keep | 單獨 | 5/5 | 5/5 | 549／779 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | - | - | - | - |
| 1-fixed-keep | 重疊 | 5/5 | 5/5 | 1560／1897 | 15 | 0 | 0 | 15 | 0 | 15 | 15 | 0 | 0 | 0.01 | 0.20 | 0.66 | 106.00 | 176.00 |
| 1-fixed-keep | 快速切換 | 5/5 | 5/5 | 2495／3119 | 30 | 0 | 0 | 30 | 0 | 30 | 30 | 0 | 0 | 0.02 | 0.26 | 0.93 | 162.50 | 247.50 |
| 2-base-keep | 單獨 | 5/5 | 5/5 | 548／712 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | - | - | - | - |
| 2-base-keep | 重疊 | 5/5 | 5/5 | 2535／2979 | 15 | 0 | 0 | 15 | 0 | 15 | 15 | 0 | 15 | 35.46 | 150.64 | 0.90 | 194.00 | 227.00 |
| 2-base-keep | 快速切換 | 5/5 | 5/5 | 2267／2474 | 30 | 0 | 0 | 30 | 0 | 30 | 30 | 0 | 30 | 21.89 | 87.53 | 0.69 | 153.00 | 159.50 |
| 2-fixed-cancel | 單獨 | 5/5 | 5/5 | 611／707 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | - | - | - | - |
| 2-fixed-cancel | 重疊 | 5/5 | 5/5 | 1601／2392 | 15 | 0 | 0 | 15 | 0 | 15 | 15 | 0 | 0 | 0.01 | 0.23 | 0.89 | 162.00 | 233.00 |
| 2-fixed-cancel | 快速切換 | 5/5 | 5/5 | 1851／2400 | 30 | 25 | 25 | 5 | 0 | 30 | 30 | 0 | 0 | 0.02 | 0.23 | 0.72 | 116.00 | 193.00 |
| 2-fixed-keep | 單獨 | 5/5 | 5/5 | 787／907 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | - | - | - | - |
| 2-fixed-keep | 重疊 | 5/5 | 5/5 | 1592／2025 | 15 | 0 | 0 | 15 | 0 | 15 | 15 | 0 | 0 | 0.01 | 0.23 | 0.70 | 131.00 | 207.00 |
| 2-fixed-keep | 快速切換 | 5/5 | 5/5 | 1638／1849 | 30 | 0 | 0 | 30 | 0 | 30 | 30 | 0 | 0 | 0.01 | 0.18 | 0.68 | 102.00 | 153.00 |

| 組合 | 單獨 | 重疊 | 快速切換 | 合計五秒內 |
|---|---|---|---|---|
| 修正不取消 | 10/10 | 10/10 | 10/10 | 30/30 |
| 修正會取消 | 10/10 | 10/10 | 10/10 | 30/30 |
| 基準不取消 | 10/10 | 10/10 | 10/10 | 30/30 |

超過五秒的 decide：0 筆，非 200 的終態：0 筆 

**原始**（由 8284229523 的 CSV 重算，計數欄與原始 JSON 全部相同）

| 執行 | 情境 | decide HTTP 200 | 五秒內 | decide 中位／最慢 | history 發出 | 嘗試取消 | 客戶端取消 | 客戶端 200 | 未知 | 服務端受理 | 服務端完成且 200 | 未到服務端 | 全量快照 | 取件 | 可見性 | 組裝 | 狀態載入 | service 重建 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1-base-cancel | 單獨 | 5/5 | 5/5 | 2840／3858 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | - | - | - | - |
| 1-base-cancel | 重疊 | 5/5 | 5/5 | 2220／3127 | 15 | 0 | 0 | 15 | 0 | 15 | 15 | 0 | 15 | 32.00 | 140.00 | 0.75 | 198.00 | 329.00 |
| 1-base-cancel | 快速切換 | 5/5 | 5/5 | 2352／2871 | 30 | 25 | 25 | 5 | 0 | 28 | 28 | 2 | 28 | 24.00 | 98.00 | 0.75 | 180.00 | 182.50 |
| 1-base-keep | 單獨 | 5/5 | 5/5 | 532／574 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | - | - | - | - |
| 1-base-keep | 重疊 | 5/5 | 5/5 | 1782／2738 | 15 | 0 | 0 | 15 | 0 | 15 | 15 | 0 | 15 | 23.00 | 101.00 | 0.77 | 180.00 | 207.00 |
| 1-base-keep | 快速切換 | 5/5 | 5/5 | 2459／3011 | 30 | 0 | 0 | 30 | 0 | 30 | 30 | 0 | 30 | 24.00 | 91.00 | 0.74 | 165.50 | 169.00 |
| 1-fixed-cancel | 單獨 | 5/5 | 5/5 | 528／653 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | - | - | - | - |
| 1-fixed-cancel | 重疊 | 5/5 | 5/5 | 1379／1706 | 15 | 0 | 0 | 15 | 0 | 15 | 15 | 0 | 0 | 0.01 | 0.18 | 0.70 | 105.00 | 149.00 |
| 1-fixed-cancel | 快速切換 | 5/5 | 5/5 | 1831／2174 | 30 | 25 | 25 | 5 | 0 | 30 | 30 | 0 | 0 | 0.01 | 0.19 | 0.72 | 114.00 | 167.50 |
| 1-fixed-keep | 單獨 | 5/5 | 5/5 | 558／676 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | - | - | - | - |
| 1-fixed-keep | 重疊 | 5/5 | 5/5 | 4172／4810 | 15 | 0 | 0 | 15 | 0 | 15 | 15 | 0 | 0 | 0.01 | 0.28 | 1.03 | 301.00 | 417.00 |
| 1-fixed-keep | 快速切換 | 5/5 | 4/5 | 4039／5822 | 30 | 0 | 0 | 30 | 0 | 30 | 30 | 0 | 0 | 0.02 | 0.29 | 1.08 | 282.00 | 440.50 |
| 2-base-cancel | 單獨 | 5/5 | 5/5 | 625／682 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | - | - | - | - |
| 2-base-cancel | 重疊 | 5/5 | 5/5 | 2047／2552 | 15 | 0 | 0 | 15 | 0 | 15 | 15 | 0 | 15 | 24.00 | 101.00 | 0.91 | 205.00 | 190.00 |
| 2-base-cancel | 快速切換 | 5/5 | 5/5 | 2553／3843 | 30 | 25 | 25 | 5 | 0 | 24 | 24 | 6 | 24 | 24.00 | 113.00 | 0.93 | 352.00 | 222.00 |
| 2-base-keep | 單獨 | 5/5 | 5/5 | 632／748 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | - | - | - | - |
| 2-base-keep | 重疊 | 5/5 | 5/5 | 2176／2537 | 15 | 0 | 0 | 15 | 0 | 15 | 15 | 0 | 15 | 31.00 | 143.00 | 0.79 | 232.00 | 199.00 |
| 2-base-keep | 快速切換 | 5/5 | 5/5 | 2719／3759 | 30 | 0 | 0 | 30 | 0 | 30 | 30 | 0 | 30 | 25.00 | 116.00 | 0.76 | 208.50 | 279.00 |
| 2-fixed-cancel | 單獨 | 5/5 | 5/5 | 705／870 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | - | - | - | - |
| 2-fixed-cancel | 重疊 | 5/5 | 5/5 | 2010／2430 | 15 | 0 | 0 | 15 | 0 | 15 | 15 | 0 | 0 | 0.01 | 0.23 | 0.92 | 158.00 | 236.00 |
| 2-fixed-cancel | 快速切換 | 5/5 | 5/5 | 2546／2806 | 30 | 25 | 25 | 5 | 0 | 29 | 29 | 1 | 0 | 0.02 | 0.25 | 0.97 | 172.00 | 257.00 |
| 2-fixed-keep | 單獨 | 5/5 | 5/5 | 1018／1902 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | - | - | - | - |
| 2-fixed-keep | 重疊 | 5/5 | 5/5 | 3121／3340 | 15 | 0 | 0 | 15 | 0 | 15 | 15 | 0 | 0 | 0.01 | 0.25 | 1.03 | 223.00 | 324.00 |
| 2-fixed-keep | 快速切換 | 5/5 | 5/5 | 3846／4206 | 30 | 0 | 0 | 30 | 0 | 30 | 30 | 0 | 0 | 0.02 | 0.25 | 1.08 | 303.00 | 408.50 |
| 3-base-keep | 單獨 | 5/5 | 5/5 | 820／823 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | - | - | - | - |
| 3-base-keep | 重疊 | 5/5 | 5/5 | 2574／2750 | 15 | 0 | 0 | 15 | 0 | 15 | 15 | 0 | 15 | 31.00 | 141.00 | 0.93 | 202.00 | 229.00 |
| 3-base-keep | 快速切換 | 5/5 | 5/5 | 3117／3441 | 30 | 0 | 0 | 30 | 0 | 30 | 30 | 0 | 30 | 31.00 | 137.00 | 0.93 | 222.50 | 234.50 |
| 3-fixed-keep | 單獨 | 5/5 | 5/5 | 678／774 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | - | - | - | - |
| 3-fixed-keep | 重疊 | 5/5 | 5/5 | 2151／2184 | 15 | 0 | 0 | 15 | 0 | 15 | 15 | 0 | 0 | 0.01 | 0.26 | 0.92 | 149.00 | 230.00 |
| 3-fixed-keep | 快速切換 | 5/5 | 5/5 | 2280／2504 | 30 | 0 | 0 | 30 | 0 | 30 | 30 | 0 | 0 | 0.02 | 0.26 | 0.94 | 161.50 | 242.00 |
| 4-base-keep | 單獨 | 5/5 | 5/5 | 650／773 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | - | - | - | - |
| 4-base-keep | 重疊 | 5/5 | 5/5 | 2334／2585 | 15 | 0 | 0 | 15 | 0 | 15 | 15 | 0 | 15 | 26.00 | 122.00 | 0.79 | 208.00 | 201.00 |
| 4-base-keep | 快速切換 | 5/5 | 5/5 | 3886／4138 | 30 | 0 | 0 | 30 | 0 | 30 | 30 | 0 | 30 | 39.00 | 163.00 | 1.00 | 287.50 | 290.50 |
| 4-fixed-keep | 單獨 | 5/5 | 3/5 | 4319／8924 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | - | - | - | - |
| 4-fixed-keep | 重疊 | 5/5 | 2/5 | 11533／17228 | 15 | 0 | 0 | 15 | 0 | 15 | 15 | 0 | 0 | 0.01 | 0.27 | 1.11 | 990.00 | 1180.00 |
| 4-fixed-keep | 快速切換 | 5/5 | 5/5 | 2600／2808 | 30 | 0 | 0 | 30 | 0 | 30 | 30 | 0 | 0 | 0.02 | 0.25 | 0.95 | 170.00 | 256.50 |

| 組合 | 單獨 | 重疊 | 快速切換 | 合計五秒內 |
|---|---|---|---|---|
| 修正不取消 | 18/20 | 17/20 | 19/20 | 54/60 |
| 修正會取消 | 10/10 | 10/10 | 10/10 | 30/30 |
| 基準不取消 | 20/20 | 20/20 | 20/20 | 60/60 |
| 基準會取消 | 10/10 | 10/10 | 10/10 | 30/30 |

超過五秒的 decide：6 筆，非 200 的終態：0 筆 
- 1-fixed-keep r3-d（快速切換）HTTP 200 5822 ms，服務端 5816，狀態載入 759，service 重建 991，decide 本體 599
- 4-fixed-keep s1-d（單獨）HTTP 200 6221 ms，服務端 6190，狀態載入 1509，service 重建 3701，decide 本體 90
- 4-fixed-keep s4-d（單獨）HTTP 200 8924 ms，服務端 8915，狀態載入 1314，service 重建 4658，decide 本體 440
- 4-fixed-keep o0-d（重疊）HTTP 200 13693 ms，服務端 13510，狀態載入 2048，service 重建 2909，decide 本體 35
- 4-fixed-keep o1-d（重疊）HTTP 200 11533 ms，服務端 11428，狀態載入 434，service 重建 1271，decide 本體 77
- 4-fixed-keep o2-d（重疊）HTTP 200 17228 ms，服務端 16848，狀態載入 1300，service 重建 1609，decide 本體 111

### 5. 指定的兩個瀏覽器案例

| | 本機隔離環境 | 正式 CI |
|---|---|---|
| 程式 | 58612a9d7d | 1d82bd9936，為 b44a0bb8b8 與 58612a9d7d 的合併 |
| 來源 | `playwright-342-1029.json`、`playwright-terminal.txt`、`run_e2e.sh` | run 53158138274，job 164612466801，artifact 18408864721（保留至 2027-04-01） |
| :342 | passed 14.0 秒 | passed 5.2 秒 |
| :1029 | passed 22.9 秒 | passed 11.9 秒 |
| 全部 | 2 通過，略過 0，flaky 0，重試 0，42.815 秒 | 130 通過，略過 0，flaky 0，重試 0 |
| 退出碼 | 0 | playwright 0，runner 0 |

本機退出碼取自原執行的終端輸出（2027-01-01T15:14:55Z 至 15:16:20Z，`2 passed (42.8s)` 後為 `exit=0`），沒有補跑。JSON 只把本機路徑換成佔位字。

本機追蹤紀錄中的 history：:342 共 7 筆，4 筆 net::ERR_ABORTED（其中 1 筆已收到 200 標頭）、2 筆 200、1 筆在案例結束時沒有終態。:1029 共 9 筆，5 筆 net::ERR_ABORTED、4 筆 200。成功的 decide 為 1208 與 1561 ms。

### 6. 回歸（合併 dev 後的 a2e47860bd，本輪實跑）
`test_listing_platform_observations.py` 33 通過（radar 24，其餘 9），`ListingPhotoHistory.test.tsx` 29 通過。略過皆為 0，退出碼皆為 0。

```bash
python -m pytest tests/integration/test_listing_platform_observations.py
cd apps/web && npx vitest run features/operator/network/__tests__/ListingPhotoHistory.test.tsx
```

| 要求 | 測試 |
|---|---|
| 持久列、租戶、區域、品牌，清單與 history、photo 一致 | `..._show_a_stored_row_exactly_when_the_list_does` 7 案 |
| 角色、所有權、遮罩、機密等級 | `..._follows_the_list_visibility_and_clearance` |
| 版本無法組裝為 503 | `..._cannot_assemble_as_unavailable` 2 案 |
| 撤回、隔離、退回、重試 | `..._withdraws_the_photo...` 6 案、`..._once_its_source_is_quarantined` |
| 照片內容與摘要不符 | `..._no_longer_matches_its_record_is_refused` |
| 切換、讀取者、重試、卸載的取消與過期結果 | `ListingPhotoHistory.test.tsx` 第 476、602 至 738 行 |

單筆讀取零全量快照由 `_RadarReads` 在每次讀取時核對。

### 7. CI product-db (1) 失敗與隔離 PG 對照
**正式收據。** run 53158138274 第 1 次執行，job 164612466824 第 12 步，58612a9d7d 與基準的合併。1422 通過、1 個錯誤，隨後因 `-x` 停止。`product` 的失敗是這一項的彙總，不另計。
- 案例：`test_native_intake_parser_storage_auth_postgresql.py::test_an_auth_status_on_an_unrecognized_observation_code_is_not_a_storage_grant_failure[NATIVE_HTTP_STATUS_REJECTED]`。
- 位置：fixture 準備階段。`parser_io_case` 第 76 行 → `owner._accept` → `native_intake_parser_runs.py:217 accept` → `_cas` 第 208 行，`QueryCanceled: statement timeout`。測試本體沒有執行。
- 同一工作在前一個 SHA（run 53152824793，cae733bd1e）為 1675 通過，此案例通過，4.186 秒。這次失敗的案例為 4.121 秒。

**期限的來源。** 每個命令只有一份 750 ms 的根期限，由 `NativeIntakeCommandBudget` 建立。每個 SQL 之前都把 `statement_timeout` 設為剩餘時間，所以被取消的是用盡剩餘期限時正在執行的那一句，不代表那一句本身慢。

**對照設定。** 一個拋棄式 `postgis/postgis:16-3.5`（PostgreSQL 16.9，與 CI 同映像），同一份 uv.lock 環境，Python 3.12.14。兩版只差本 PR 的五個檔案。pytest 參數同 CI（`-m requires_live_env --tb=short`），差別是沒有 `-x`，以便取得全部結果。期限沒有放寬，失敗沒有重跑取代。

- 單案：只跑該案例，兩版交錯各 4 次。
- CI 組合：`-n3 --dist=loadfile`，加上失敗當時另外兩個 worker 執行的檔案 `test_area_planning_draft_postgresql.py` 與 `test_operator_intake_workflow_postgresql.py`。各 1 次，先後執行。
- 同時：兩版在同一時刻各跑一個程序，包含該參數化測試的 3 個案例，共 5 輪，啟動順序輪流。

| 執行 | 退出碼 | 秒 | 主機 CPU 壓力 | 通過 | 準備階段錯誤 | 本體失敗 | 指定案例 |
|---|---|---|---|---|---|---|---|
| node-base-0 | 0 | 20 | 1% | 1 | 0 | 0 | 通過 |
| node-fixed-0 | 0 | 21 | 9% | 1 | 0 | 0 | 通過 |
| node-fixed-1 | 0 | 14 | 11% | 1 | 0 | 0 | 通過 |
| node-base-1 | 0 | 33 | 68% | 1 | 0 | 0 | 通過 |
| node-fixed-2 | 1 | 39 | 69% | 0 | 1 | 0 | 錯誤，`admit` |
| node-base-2 | 0 | 32 | 67% | 1 | 0 | 0 | 通過 |
| node-fixed-3 | 1 | 76 | 79% | 0 | 1 | 0 | 錯誤，上游工作 |
| node-base-3 | 0 | 63 | 81% | 1 | 0 | 0 | 通過 |
| ci-base-1 | 1 | 414 | 67% | 70 | 11 | 0 | 通過 |
| ci-fixed-1 | 1 | 456 | 75% | 66 | 13 | 2 | 錯誤，上游工作 |
| pair-1-base | 1 | 64 | 78% | 2 | 1 | 0 | 通過 |
| pair-1-fixed | 0 | 67 | 77% | 3 | 0 | 0 | 通過 |
| pair-2-base | 0 | 58 | 73% | 3 | 0 | 0 | 通過 |
| pair-2-fixed | 0 | 59 | 73% | 3 | 0 | 0 | 通過 |
| pair-3-fixed | 0 | 57 | 71% | 3 | 0 | 0 | 通過 |
| pair-3-base | 1 | 57 | 71% | 2 | 1 | 0 | 通過 |
| pair-4-fixed | 1 | 71 | 73% | 2 | 1 | 0 | 通過 |
| pair-4-base | 1 | 73 | 72% | 2 | 1 | 0 | 通過 |
| pair-5-base | 0 | 56 | 61% | 3 | 0 | 0 | 通過 |
| pair-5-fixed | 0 | 57 | 61% | 3 | 0 | 0 | 通過 |

| 組別 | 基準未通過 | 修正未通過 | 指定案例，基準 | 指定案例，修正 |
|---|---|---|---|---|
| 單案 | 0/4 | 2/4 | 0/4 | 2/4 |
| CI 組合 | 11/81 | 15/81 | 0/1 | 1/1 |
| 同時 | 3/15 | 1/15 | 0/5 | 0/5 |

主機壓力低於 12% 的 3 次全部通過。從第 4 次執行起，同一主機上有其他工作的測試在跑。單案與 CI 組合是先後執行，兩版遇到的主機壓力不同，不能直接比次數。只有「同時」組共用同一段負載。

**分段耗時**（ms，中位／最大。由 pytest 外掛在外層計時，不改期限）

| 組別 | 版本 | `admit`：次數，耗時，用盡期限 | `_accept`：次數，耗時，用盡期限 | 被取消的那句 UPDATE |
|---|---|---|---|---|
| CI 組合 | 基準 | 27，493／775，6 | 21，308／768，2 | 4.8／18.7 |
| CI 組合 | 修正 | 23，601／818，6 | 18，338／633，0 | 4.3／11.2 |
| 同時 | 基準 | 15，595／801，3 | 12，453／577，0 | 7.1／16.1 |
| 同時 | 修正 | 15，538／767，1 | 14，445／697，0 | 6.6／10.2 |

首次接受時，兩版成功的 `_accept` 都是 155 句 SQL。

**判讀**
- 相同的根期限問題在基準也會發生，包含 `_accept` 準備階段的 2 次。沒有本 PR 的修改時它就存在。
- 本次沒有重現與 CI 完全相同的例外文字。本機用盡期限時由程式的檢查先丟出 `NATIVE_PARSER_ROOT_DEADLINE_EXPIRED`，CI 則是資料庫先取消。兩者來自同一份期限，但 CI 當時為何用盡沒有分段紀錄，原因仍為未知。
- 本 PR 的服務端差異只在 `read_visible_listing`，由 Radar 的 history 與 photo 兩個 GET 呼叫。這個測試不呼叫這兩個入口。
- 指定案例在修正版有 3 次未通過，基準為 0 次。3 次都在先後執行的組別，其中 1 次在 `admit`，2 次在更早的上游工作。同時執行的 5 輪兩版皆通過。這裡的樣本不足以比較失敗率。
- 交回原生 parser 原卡 DEV-FIX-B35D37E9077FD32D-DEV（PR #2264）：`admit` 與 `_accept` 在主機壓力 60% 以上時接近或用盡 750 ms。本卡不改其檔案。

新 SHA 的 CI 結果以 PR #2324 的檢查為準。本頁隨該 SHA 提交，無法事先記載。

<details><summary>重跑方式與計時外掛</summary>

兩版以 `git archive <sha>` 取出（略過受保護的 `tests/sources` 與 `docs/evidence`），共用第 2 節 compare.sh 建立的同一種環境。下列檔案存成 `accept_probe.py`，放在 `<probe>` 目錄，在取出的目錄內執行：

```bash
PYTHONPATH="$PWD:<probe>" PYTEST_PLUGINS=accept_probe ACCEPT_PROBE_OUT=<out>.jsonl ACCEPT_PROBE_RUN=<name> \
INTAKE_TEST_DATABASE_URL=<拋棄式 PG> python -m pytest -m requires_live_env --tb=short -q \
  tests/integration/test_native_intake_parser_storage_auth_postgresql.py   # 單案加節點名稱，同時組加 -k unrecognized_observation_code
# CI 組合另加 test_area_planning_draft_postgresql.py、test_operator_intake_workflow_postgresql.py
# 與 -n3 --dist=loadfile --max-worker-restart=0
```

```python
"""pytest plugin: time each statement inside the parser acceptance. Reads only; changes no limit."""
import json
import os
import threading
import time

import pytest

state = threading.local()
node = {"id": None}


def pytest_configure(config):
    from modules.listing.application.native_intake_parser_execution import NativeParserExecutionReads
    from modules.listing.application.native_intake_parser_runs import CanonicalNativeParserRunRepository
    from shared.infrastructure.persistence.postgresql import PostgresEngine

    def timed(cls, name):
        original = getattr(cls, name)

        def call(self, sql, *args, **kwargs):
            log = getattr(state, "log", None)
            if log is None:
                return original(self, sql, *args, **kwargs)
            start = time.perf_counter()
            try:
                return original(self, sql, *args, **kwargs)
            finally:
                log.append(((time.perf_counter() - start) * 1000, " ".join(str(sql).split())[:60]))
        setattr(cls, name, call)

    for name in ("query_one", "query", "execute"):
        timed(PostgresEngine, name)
    cas = CanonicalNativeParserRunRepository.accept

    def run_accept(self, *args, **kwargs):
        start = time.perf_counter()
        try:
            return cas(self, *args, **kwargs)
        finally:
            state.cas = ((start - state.begin) * 1000, (time.perf_counter() - start) * 1000)
    CanonicalNativeParserRunRepository.accept = run_accept
    accept = NativeParserExecutionReads.accept

    def timed_accept(self, *args, **kwargs):
        state.log, state.cas, state.begin, error = [], None, time.perf_counter(), None
        try:
            return accept(self, *args, **kwargs)
        except BaseException as caught:
            error = type(caught).__name__
            raise
        finally:
            total, log = (time.perf_counter() - state.begin) * 1000, state.log
            state.log = None
            slowest = max(log, default=(0, ""))
            with open(os.environ["ACCEPT_PROBE_OUT"], "a", encoding="utf-8") as out:
                out.write(json.dumps({"run": os.environ["ACCEPT_PROBE_RUN"], "node": node["id"],
                    "accept_ms": round(total, 1), "statements": len(log),
                    "sql_ms": round(sum(item[0] for item in log), 1),
                    "before_update_ms": round(state.cas[0], 1) if state.cas else None,
                    "update_ms": round(state.cas[1], 1) if state.cas else None,
                    "slowest_ms": round(slowest[0], 1), "slowest": slowest[1], "error": error}) + "\n")
    NativeParserExecutionReads.accept = timed_accept

    from modules.listing.application import native_intake_parser
    owner = next(value for value in vars(native_intake_parser).values()
        if isinstance(value, type) and "admit" in vars(value) and "_accept" in vars(value))
    admit = owner.admit

    def timed_admit(self, *args, **kwargs):
        start, error = time.perf_counter(), None
        try:
            return admit(self, *args, **kwargs)
        except BaseException as caught:
            error = str(caught)[:60]
            raise
        finally:
            with open(os.environ["ACCEPT_PROBE_OUT"] + ".admit", "a", encoding="utf-8") as out:
                out.write(json.dumps({"run": os.environ["ACCEPT_PROBE_RUN"], "node": node["id"],
                    "admit_ms": round((time.perf_counter() - start) * 1000, 1), "error": error}) + "\n")
    owner.admit = timed_admit


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    node["id"] = item.nodeid.split("::", 1)[1]
```

</details>

### 8. 界線與接回
- 正式 Web proxy 對上游仍用自己的逾時，瀏覽器取消後服務端可能把請求做完。
- 每次 service 呼叫仍在租戶鎖內重載狀態並重建 service。這在 resolver 層，不屬本卡。
- 原生 parser 的期限問題由 DEV-FIX-B35D37E9077FD32D-DEV（PR #2264）處理，本卡未改其檔案，也未放寬期限。
- 完整產品負載由 ODP-P10-GANTT-VIEW-TOGGLE-CONTRAST-261227 在合併後驗證，F11 正式驗收保留。
