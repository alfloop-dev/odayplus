## DEV-FIX-707C73B7A9DFA95F 驗證證據（產品碼 58612a9d7d，基準 b44a0bb8b8）

PR #2324。共用問題 listing-history-read-contention，原卡 ODP-P10-GANTT-VIEW-TOGGLE-CONTRAST-261227。合併後交回原卡同步 dev，並執行正式完整產品 E2E。F11 正式驗收保留。

v26 補件由 Antigravity3 沿 `task/DEV-FIX-707C73B7A9DFA95F` 的 `cf2061f098` 續作 PR #2324（reviewer Codex 不變）。已 fetch 確認 `origin/dev`（`359b6d61e0`）仍為本分支祖先，五個產品與測試檔對 `58612a9d7d` 無差異。本輪只修 `tools.md` 內唯一 `reconcile.py`、內嵌回歸與本頁及 `SHA256SUMS`，未重跑負載或新增工具。詳見第 11 節；第 9 節生成輸出重算逐字相同。

v16 補件由 Pi 依 helper lease generation 1 接回 9af4683eed／PR #2324（原 owner Antigravity、reviewer Codex 不變）。本輪正常 fetch，origin/dev 仍為 359b6d61e0，且為本分支祖先。只改 tools.md 內唯一 reconcile.py 的來源讀取、驗證、內建回歸，並同步本頁與 SHA256SUMS。來源拒絕規則與本輪收據見第 10 節；第 9 節生成輸出經本輪重算逐字相同。

v11 補件由 Pi 依 helper lease generation 1 接回 a864ad55／PR #2324。已 fetch 並確認 origin/dev 359b6d61e0 是本分支祖先（前輪 a2e47860bd 已正常合併），工作樹乾淨。五個產品與測試檔案仍與 58612a9d7d 完全相同；本輪只修正既有 reconcile.py 與證據，不另建產品或統計入口。現行完整逐輪對照見第 9 節。

### 1. 更正與結論
**更正 PR 留言 8284228819。** 該留言第 4 節的三句因果敘述撤回，以本頁為準：

| 原敘述 | 更正 |
|---|---|
| 「差距只來自服務端修正」 | 撤回。該輪兩版的主機壓力相近，但沒有獨占主機，不能排除其他因素。 |
| 「差異來自環境」 | 撤回。沒有資料能指出原因。 |
| 「主機爭用本身就足以造成逾時」 | 撤回。PSI 是整台主機在該輪的觀察值，不能證明延遲的原因。 |

**可以確定的**
- 單筆 history 與照片讀取不再建立全量快照，多餘的全量取件與投影工作已移除；單筆 get_listing 與可見性投影仍存在，不是零耗時。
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
python3 "$NEW/bench/reconcile.py" --self-test                # 現行 13 個回歸方法，含輸出前重複 last_valid、來源 CLI、邊界與失敗類別
python3 "$NEW/bench/reconcile.py" original-requests.csv rebuild-requests.csv # 第 9 節，資料集不合併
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

下表保留接手時的歷史雜湊，不是現行工具的清單。兩份 CSV、三份瀏覽器紀錄仍與原件逐位元相同。v11 修改了 `tools.md` 內唯一的 reconcile.py 與本頁；現行工具雜湊在 tools.md 表頭，交付檔案雜湊以 SHA256SUMS 為準。extract.py 與其他四個工具未改。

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

**還原核對。** 前輪從空目錄還原並用 seed_bench.py 重建的兩份輸入與內容摘要皆符合上表。v11 再從空目錄還原現行五工具；四個未改工具逐位元相同，reconcile.py 核對新雜湊。自測、兩份 CSV 的共同入口對帳及重新匯出／讀回皆 exit 0。另以還原的 seed_bench.py、Python 3.12.14、SQLite 3.53.1 在新空目錄重建輸入，exit 0：DB `cd5a56422cba07c85e6396b10ae8128cd33a1bdceee1724feaaec062e6f9999e`、seed JSON `b1cf68f7381194e9a0b7bd4eeed225b7f47954945d841f5df80805930c9414ee`、內容摘要 `a5ea7a1625ac93d912b057272c913cc80d3cad7a3b840845eedb2716ab4bab5e`，三者全符合前輪值。第 9 節是同一對帳入口的完整輸出。完整 compare.sh 前輪已從空環境實跑，本輪不重跑負載，也不把靜態重算或 seed 重建算成新量測。

### 3. 五秒內完成的 decide

| 組合 | 原始第 1 至 4 輪 | 重建 2 輪 |
|---|---|---|
| 基準，不取消 | 60/60 | 30/30 |
| 基準，會取消 | 30/30 | 未跑 |
| 修正，不取消 | 54/60 | 30/30 |
| 修正，會取消（上線組合） | 30/30 | 30/30 |
| 基準合計 | 90/90 | 30/30 |
| 修正合計 | 84/90 | 60/60 |

兩批分開計算，不合併。所有非取消的客戶端請求皆為 HTTP 200；無服務端受理觀測的請求另列未知，不等於確定未到達。原 CSV 已取整的時間不反推精度；本批 decide 無 5000 ms 臨界值，HTTP 200 且確定小於 5000 ms 的結果仍為 84/90、90/90、30/30，逐筆差異為零。原始 732 筆也與原 JSON 逐鍵核對，180 筆 decide 的分類一致。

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

### 4. 全體請求負載（前輪輸出存檔，現行結果見第 9 節）
以下表格保留前輪摘要供差異核對，不是末次有效請求配對。原欄「未到服務端」一律更正為「未觀測受理／未知」，不能證明未到達。已觀測到的服務端紀錄皆 finished 且 200；取消只結束客戶端等待，不能推論未觀測請求的終態。第 9 節重新按紀錄存在判斷受理，與 finished 分列，且階段中位數明標為全體負載，不充當末次有效對照。快速切換情境合計：

| 批次與組合 | 發出 | 嘗試取消 | 客戶端取消 | 客戶端 200 | 服務端受理且完成 | 未到服務端 |
|---|---|---|---|---|---|---|
| 原始，修正會取消 | 60 | 50 | 50 | 10 | 59 | 1 |
| 原始，基準會取消 | 60 | 50 | 50 | 10 | 52 | 8 |
| 重建，修正會取消 | 60 | 50 | 48 | 12 | 55 | 5 |

重建有兩筆（1-fixed-cancel 的 r2-h1、r3-h2）呼叫了取消但仍收到 200，所以嘗試數與實際取消數分列。這是量測腳本的 Python 客戶端，原因未再追查，不代表瀏覽器行為。

下表階段欄是所有已受理 history 的舊版中位數 ms，非 last_valid。現行入口改用 Decimal，舊表部分末位 0.01 ms 的差異只是顯示取整；不得用兩表顯示值推論原始精度。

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

### 6. 回歸（v11 anchor 48fd39000f59，產品檔未改，本輪實跑）
2027-01-01 17:33Z 實跑：API 33 通過（radar 24，其餘 9，36.64 秒），UI 29 通過（48.03 秒）。略過皆為 0，退出碼皆為 0。由原 shell 的同步退出碼與 JUnit 判定，非輪詢摘要。產品與測試五檔對 58612a9d7d 的 diff 為空。

```bash
MLFLOW_DISABLE_AGENT_HINT=1 uv run --python 3.12 pytest tests/integration/test_listing_platform_observations.py --junitxml="$ORCH_SCRATCH_DIR/api-junit.xml"
cd apps/web && npx vitest run features/operator/network/__tests__/ListingPhotoHistory.test.tsx --reporter=default --reporter=junit --outputFile.junit="$ORCH_SCRATCH_DIR/ui-junit.xml"
```

首次未指定 Python 的 `uv run pytest` 在安裝依賴前 exit 2：系統選到 CPython 3.14，但 pgserver 0.1.4 只有 cp312 wheel，沒有啟動測試。明確用專案既有 Python 3.12 後如上通過；不是產品失敗或放寬斷言。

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

**v11 追查 53168577922/1。** 此 run 的 head 是 a864ad553dfa2fceaa0cd7dc83df029799d97a42；前輪審查時尚在執行，2027-01-01 17:34Z 查得 completed / success。product-db (0/1/2)、product-node、product-api-contract、product-security、orchestrator、product-e2e-acceptance 與 product-e2e-gate 都 success；最後結束的 product-lint-unit (2)（job 164645323614）為 7244 passed、398 subtests passed，exit success。沒有失敗的 CI job／step。容器清理列印的 PG ERROR/FATAL 不是測試失敗收據，不能當成前一輪 fixture 逾時重現。Request automatic dev release after checks 為 skipped，不是失敗。

PR 的 task-review-gate 在 v11 退修後為 failure，是既有獨審未核准的狀態，非 product-db 的彙總失敗；不繞過。新 SHA 推送後仍須跑必要 CI 並送 Codex 獨審；舊 SHA 的 success 不冒充新 SHA 通過。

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

### 9. v11 逐鍵結果（v16 唯一 reconcile.py 重算逐字相同）

配對鍵是資料集、批次（run 前綴）、情境、情境內輪次與請求序號。使用 last_valid 選末次有效 history，再取同輪 `-d`，跨版本要求相同 history 序號。重複完整鍵或多個 last_valid 立即拒絕；缺紀錄與缺對照明列，不跨輪補齊。standalone 本來沒有 history，獨立保留 decide 分母。

- 優先核對重建批次 1 的 base-keep 對 fixed-cancel：r0-h5 至 r4-h5 雙端皆 HTTP 200、服務端 finished=1，逐輪快照為 1→0；同輪 decide 皆 1/1。完整逐輪取件／可見性／組裝和 decide 耗時在下面，不以所有 history 中位數替代。
- 兩份資料共有 1098 筆（732＋366），其中 warm-up 18 筆僅保存、不計正式分母；270 個 decide 與 810 個 history。對照有 180 組（含 60 組 standalone、120 組 last_valid history），無重複鍵、無缺單側請求、無序號錯配。對照分母不跨組相加：同一 decide 可能同時出現在部署組合與控制組。
- 原始批次 3、4 缺 fixed-cancel 與 base-cancel；重建批次 1、2 缺 base-cancel。因此缺少的六個「比較組」明列 MISSING RUN。可比的所有批次與三個情境均列出；不借用其他批次。
- 成功只算 client=http、HTTP 200、未取整 ms <5000。4999.9 通過；5000 與 5000.1 不通過；快速非 200、缺終態、取消均不能當達標。原 CSV 的 5000 若出現會列 unknown-boundary，不反推取整前數字。新 JSON→CSV 保留原始計時並標 timing_precision=raw，受理另存 server_observed。
- 舊 original CSV 有九筆 `not_received` 哨兵與補零欄位，它不是 HTTP 狀態或受理紀錄。已對原 out/、out3/ 共 732 筆 JSON 逐鍵核對：九筆 server 都是 None；180 筆 decide 的 raw/CSV 達標分類全部一致。reconcile.py 只對這個已知缺紀錄編碼保留未知，其他無標頭但有 server 紀錄仍算受理，finished 獨立判斷。
- 九筆原始未知：1-base-cancel r1-h3、r1-h4；2-base-cancel r3-h1、r3-h2、r3-h3、r4-h0、r4-h1、r4-h3；2-fixed-cancel r4-h4。重建五筆未知：1-fixed-cancel r3-h3、r3-h4、r4-h2、r4-h3、r4-h4。都不能報成確定未到達。修正前後受理／完成計數相同，只更正未知語意。
- 既有六筆超限與第 3 節逐筆一致：1-fixed-keep r3-d；4-fixed-keep s1-d、s4-d、o0-d、o1-d、o2-d。原始修正 84/90、基準 90/90、部署組合 30/30 均不變；重建修正 60/60、基準 30/30 亦不變。仍不能宣稱正式超時已消失。
- 自測包含 4999.9／5000／5000.1、快速 503、缺終態、已受理無標頭且未完成、完全缺紀錄、取消、原始缺紀錄哨兵、重複鍵、多 last_valid、跨資料集隔離、缺配對及序號錯配。7 個測試方法全部通過；自測初版缺件訊息斷言曾失敗（預期字串漏寫 decide），已修正斷言並重跑通過，未改產品測試斷言。

以下由空目錄還原的現行工具直接生成，沒有另一套統計實作：

<!-- generated: reconcile.py original-requests.csv rebuild-requests.csv -->
Timing: raw JSON retains unrounded ms; legacy CSV is rounded; HTTP 200 AND <5000ms required.
Server acceptance = observed record; completion = finished; absent record = unknown (NOT proven unreceived).
All-request load below excludes warm-up. Phase medians are LOAD only, not last_valid comparisons.

| dataset | run | scenario | decide pass/issued | decide late/non200/unknown | history issued/attempt/cancel/http200/unknown | history accepted/finished/finished200/unobserved | snapshots | fetch/visibility/assemble medians ms |
|---|---|---|---|---|---|---|---|---|
| original-requests | 1-base-cancel | standalone | 5/5 | 0/0/0 | 0/0/0/0/0 | 0/0/0/0 | 0 | -/-/- |
| original-requests | 1-base-cancel | overlap | 5/5 | 0/0/0 | 15/0/0/15/0 | 15/15/15/0 | 15 | 32.00/140.00/0.75 |
| original-requests | 1-base-cancel | rapid | 5/5 | 0/0/0 | 30/25/25/5/0 | 28/28/28/2 | 28 | 24.00/98.00/0.75 |
| original-requests | 1-base-keep | standalone | 5/5 | 0/0/0 | 0/0/0/0/0 | 0/0/0/0 | 0 | -/-/- |
| original-requests | 1-base-keep | overlap | 5/5 | 0/0/0 | 15/0/0/15/0 | 15/15/15/0 | 15 | 23.00/101.00/0.77 |
| original-requests | 1-base-keep | rapid | 5/5 | 0/0/0 | 30/0/0/30/0 | 30/30/30/0 | 30 | 24.00/91.00/0.74 |
| original-requests | 1-fixed-cancel | standalone | 5/5 | 0/0/0 | 0/0/0/0/0 | 0/0/0/0 | 0 | -/-/- |
| original-requests | 1-fixed-cancel | overlap | 5/5 | 0/0/0 | 15/0/0/15/0 | 15/15/15/0 | 0 | 0.01/0.18/0.70 |
| original-requests | 1-fixed-cancel | rapid | 5/5 | 0/0/0 | 30/25/25/5/0 | 30/30/30/0 | 0 | 0.01/0.19/0.72 |
| original-requests | 1-fixed-keep | standalone | 5/5 | 0/0/0 | 0/0/0/0/0 | 0/0/0/0 | 0 | -/-/- |
| original-requests | 1-fixed-keep | overlap | 5/5 | 0/0/0 | 15/0/0/15/0 | 15/15/15/0 | 0 | 0.01/0.28/1.03 |
| original-requests | 1-fixed-keep | rapid | 4/5 | 1/0/0 | 30/0/0/30/0 | 30/30/30/0 | 0 | 0.02/0.28/1.08 |
| original-requests | 2-base-cancel | standalone | 5/5 | 0/0/0 | 0/0/0/0/0 | 0/0/0/0 | 0 | -/-/- |
| original-requests | 2-base-cancel | overlap | 5/5 | 0/0/0 | 15/0/0/15/0 | 15/15/15/0 | 15 | 24.00/101.00/0.91 |
| original-requests | 2-base-cancel | rapid | 5/5 | 0/0/0 | 30/25/25/5/0 | 24/24/24/6 | 24 | 24.00/113.00/0.93 |
| original-requests | 2-base-keep | standalone | 5/5 | 0/0/0 | 0/0/0/0/0 | 0/0/0/0 | 0 | -/-/- |
| original-requests | 2-base-keep | overlap | 5/5 | 0/0/0 | 15/0/0/15/0 | 15/15/15/0 | 15 | 31.00/143.00/0.79 |
| original-requests | 2-base-keep | rapid | 5/5 | 0/0/0 | 30/0/0/30/0 | 30/30/30/0 | 30 | 25.00/116.00/0.76 |
| original-requests | 2-fixed-cancel | standalone | 5/5 | 0/0/0 | 0/0/0/0/0 | 0/0/0/0 | 0 | -/-/- |
| original-requests | 2-fixed-cancel | overlap | 5/5 | 0/0/0 | 15/0/0/15/0 | 15/15/15/0 | 0 | 0.01/0.23/0.92 |
| original-requests | 2-fixed-cancel | rapid | 5/5 | 0/0/0 | 30/25/25/5/0 | 29/29/29/1 | 0 | 0.02/0.25/0.97 |
| original-requests | 2-fixed-keep | standalone | 5/5 | 0/0/0 | 0/0/0/0/0 | 0/0/0/0 | 0 | -/-/- |
| original-requests | 2-fixed-keep | overlap | 5/5 | 0/0/0 | 15/0/0/15/0 | 15/15/15/0 | 0 | 0.01/0.25/1.03 |
| original-requests | 2-fixed-keep | rapid | 5/5 | 0/0/0 | 30/0/0/30/0 | 30/30/30/0 | 0 | 0.02/0.25/1.08 |
| original-requests | 3-base-keep | standalone | 5/5 | 0/0/0 | 0/0/0/0/0 | 0/0/0/0 | 0 | -/-/- |
| original-requests | 3-base-keep | overlap | 5/5 | 0/0/0 | 15/0/0/15/0 | 15/15/15/0 | 15 | 31.00/141.00/0.93 |
| original-requests | 3-base-keep | rapid | 5/5 | 0/0/0 | 30/0/0/30/0 | 30/30/30/0 | 30 | 31.00/137.00/0.93 |
| original-requests | 3-fixed-keep | standalone | 5/5 | 0/0/0 | 0/0/0/0/0 | 0/0/0/0 | 0 | -/-/- |
| original-requests | 3-fixed-keep | overlap | 5/5 | 0/0/0 | 15/0/0/15/0 | 15/15/15/0 | 0 | 0.01/0.26/0.92 |
| original-requests | 3-fixed-keep | rapid | 5/5 | 0/0/0 | 30/0/0/30/0 | 30/30/30/0 | 0 | 0.02/0.26/0.94 |
| original-requests | 4-base-keep | standalone | 5/5 | 0/0/0 | 0/0/0/0/0 | 0/0/0/0 | 0 | -/-/- |
| original-requests | 4-base-keep | overlap | 5/5 | 0/0/0 | 15/0/0/15/0 | 15/15/15/0 | 15 | 26.00/122.00/0.79 |
| original-requests | 4-base-keep | rapid | 5/5 | 0/0/0 | 30/0/0/30/0 | 30/30/30/0 | 30 | 39.00/163.00/1.00 |
| original-requests | 4-fixed-keep | standalone | 3/5 | 2/0/0 | 0/0/0/0/0 | 0/0/0/0 | 0 | -/-/- |
| original-requests | 4-fixed-keep | overlap | 2/5 | 3/0/0 | 15/0/0/15/0 | 15/15/15/0 | 0 | 0.01/0.27/1.11 |
| original-requests | 4-fixed-keep | rapid | 5/5 | 0/0/0 | 30/0/0/30/0 | 30/30/30/0 | 0 | 0.02/0.25/0.95 |

original-requests totals (pass/issued): base-cancel=30/30, base-keep=60/60, fixed-cancel=30/30, fixed-keep=54/60
- original-requests/1-fixed-keep/r3-d: late; http:200;srv:200/finished=1; client=5822ms, server=5816, load=759, build=991, decide=599
- original-requests/4-fixed-keep/s1-d: late; http:200;srv:200/finished=1; client=6221ms, server=6190, load=1509, build=3701, decide=90
- original-requests/4-fixed-keep/s4-d: late; http:200;srv:200/finished=1; client=8924ms, server=8915, load=1314, build=4658, decide=440
- original-requests/4-fixed-keep/o0-d: late; http:200;srv:200/finished=1; client=13693ms, server=13510, load=2048, build=2909, decide=35
- original-requests/4-fixed-keep/o1-d: late; http:200;srv:200/finished=1; client=11533ms, server=11428, load=434, build=1271, decide=77
- original-requests/4-fixed-keep/o2-d: late; http:200;srv:200/finished=1; client=17228ms, server=16848, load=1300, build=1609, decide=111

| rebuild-requests | 1-base-keep | standalone | 5/5 | 0/0/0 | 0/0/0/0/0 | 0/0/0/0 | 0 | -/-/- |
| rebuild-requests | 1-base-keep | overlap | 5/5 | 0/0/0 | 15/0/0/15/0 | 15/15/15/0 | 15 | 35.86/123.89/0.74 |
| rebuild-requests | 1-base-keep | rapid | 5/5 | 0/0/0 | 30/0/0/30/0 | 30/30/30/0 | 30 | 36.98/145.56/0.94 |
| rebuild-requests | 1-fixed-cancel | standalone | 5/5 | 0/0/0 | 0/0/0/0/0 | 0/0/0/0 | 0 | -/-/- |
| rebuild-requests | 1-fixed-cancel | overlap | 5/5 | 0/0/0 | 15/0/0/15/0 | 15/15/15/0 | 0 | 0.01/0.19/0.67 |
| rebuild-requests | 1-fixed-cancel | rapid | 5/5 | 0/0/0 | 30/25/23/7/0 | 25/25/25/5 | 0 | 0.01/0.22/0.91 |
| rebuild-requests | 1-fixed-keep | standalone | 5/5 | 0/0/0 | 0/0/0/0/0 | 0/0/0/0 | 0 | -/-/- |
| rebuild-requests | 1-fixed-keep | overlap | 5/5 | 0/0/0 | 15/0/0/15/0 | 15/15/15/0 | 0 | 0.01/0.20/0.66 |
| rebuild-requests | 1-fixed-keep | rapid | 5/5 | 0/0/0 | 30/0/0/30/0 | 30/30/30/0 | 0 | 0.02/0.26/0.93 |
| rebuild-requests | 2-base-keep | standalone | 5/5 | 0/0/0 | 0/0/0/0/0 | 0/0/0/0 | 0 | -/-/- |
| rebuild-requests | 2-base-keep | overlap | 5/5 | 0/0/0 | 15/0/0/15/0 | 15/15/15/0 | 15 | 35.46/150.64/0.90 |
| rebuild-requests | 2-base-keep | rapid | 5/5 | 0/0/0 | 30/0/0/30/0 | 30/30/30/0 | 30 | 21.90/87.54/0.68 |
| rebuild-requests | 2-fixed-cancel | standalone | 5/5 | 0/0/0 | 0/0/0/0/0 | 0/0/0/0 | 0 | -/-/- |
| rebuild-requests | 2-fixed-cancel | overlap | 5/5 | 0/0/0 | 15/0/0/15/0 | 15/15/15/0 | 0 | 0.01/0.23/0.89 |
| rebuild-requests | 2-fixed-cancel | rapid | 5/5 | 0/0/0 | 30/25/25/5/0 | 30/30/30/0 | 0 | 0.02/0.22/0.72 |
| rebuild-requests | 2-fixed-keep | standalone | 5/5 | 0/0/0 | 0/0/0/0/0 | 0/0/0/0 | 0 | -/-/- |
| rebuild-requests | 2-fixed-keep | overlap | 5/5 | 0/0/0 | 15/0/0/15/0 | 15/15/15/0 | 0 | 0.01/0.23/0.70 |
| rebuild-requests | 2-fixed-keep | rapid | 5/5 | 0/0/0 | 30/0/0/30/0 | 30/30/30/0 | 0 | 0.01/0.18/0.68 |

rebuild-requests totals (pass/issued): base-keep=30/30, fixed-cancel=30/30, fixed-keep=30/30


## Matched last_valid + same-round decide (no cross-dataset/batch/request pairing)
Each side: history rid; client/server terminal; fetch/visibility/assemble ms; snapshot calls; decide rid; client/server terminal; client/decide-body ms; pass/issued.
Standalone has no history by design. Missing comparison runs are reported, never borrowed from another batch.
| dataset/batch | comparison A:B | scenario/round | A | B | pair |
|---|---|---|---|---|---|
| original-requests/1 | base-keep:fixed-cancel | standalone/0 | no-history; s0-d;http:200;srv:200/finished=1;418/14;1/1(pass) | no-history; s0-d;http:200;srv:200/finished=1;375/17;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-cancel | standalone/1 | no-history; s1-d;http:200;srv:200/finished=1;532/11;1/1(pass) | no-history; s1-d;http:200;srv:200/finished=1;529/13;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-cancel | standalone/2 | no-history; s2-d;http:200;srv:200/finished=1;546/14;1/1(pass) | no-history; s2-d;http:200;srv:200/finished=1;528/202;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-cancel | standalone/3 | no-history; s3-d;http:200;srv:200/finished=1;368/13;1/1(pass) | no-history; s3-d;http:200;srv:200/finished=1;348/13;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-cancel | standalone/4 | no-history; s4-d;http:200;srv:200/finished=1;574/14;1/1(pass) | no-history; s4-d;http:200;srv:200/finished=1;653/12;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-cancel | overlap/0 | o0-h2;http:200;srv:200/finished=1;25/323/0.75;snap=1; o0-d;http:200;srv:200/finished=1;1570/12;1/1(pass) | o0-h2;http:200;srv:200/finished=1;0.01/0.24/0.65;snap=0; o0-d;http:200;srv:200/finished=1;1706/14;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-cancel | overlap/1 | o1-h2;http:200;srv:200/finished=1;20/314/0.72;snap=1; o1-d;http:200;srv:200/finished=1;1420/14;1/1(pass) | o1-h2;http:200;srv:200/finished=1;0.01/0.19/0.94;snap=0; o1-d;http:200;srv:200/finished=1;1280/13;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-cancel | overlap/2 | o2-h2;http:200;srv:200/finished=1;22/78/0.96;snap=1; o2-d;http:200;srv:200/finished=1;1782/24;1/1(pass) | o2-h2;http:200;srv:200/finished=1;0.01/0.17/0.69;snap=0; o2-d;http:200;srv:200/finished=1;1478/13;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-cancel | overlap/3 | o3-h2;http:200;srv:200/finished=1;21/340/0.91;snap=1; o3-d;http:200;srv:200/finished=1;2738/23;1/1(pass) | o3-h2;http:200;srv:200/finished=1;0.01/0.18/0.61;snap=0; o3-d;http:200;srv:200/finished=1;1379/13;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-cancel | overlap/4 | o4-h2;http:200;srv:200/finished=1;272/101/0.92;snap=1; o4-d;http:200;srv:200/finished=1;2377/24;1/1(pass) | o4-h2;http:200;srv:200/finished=1;0.01/0.17/0.71;snap=0; o4-d;http:200;srv:200/finished=1;1280/13;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-cancel | rapid/0 | r0-h5;http:200;srv:200/finished=1;33/138/0.73;snap=1; r0-d;http:200;srv:200/finished=1;3011/23;1/1(pass) | r0-h5;http:200;srv:200/finished=1;0.01/0.19/0.77;snap=0; r0-d;http:200;srv:200/finished=1;1654/13;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-cancel | rapid/1 | r1-h5;http:200;srv:200/finished=1;24/93/0.69;snap=1; r1-d;http:200;srv:200/finished=1;2586/17;1/1(pass) | r1-h5;http:200;srv:200/finished=1;0.01/0.17/0.76;snap=0; r1-d;http:200;srv:200/finished=1;1898/13;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-cancel | rapid/2 | r2-h5;http:200;srv:200/finished=1;22/83/0.74;snap=1; r2-d;http:200;srv:200/finished=1;2291/16;1/1(pass) | r2-h5;http:200;srv:200/finished=1;0.02/0.2/0.93;snap=0; r2-d;http:200;srv:200/finished=1;2174/27;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-cancel | rapid/3 | r3-h5;http:200;srv:200/finished=1;21/87/0.7;snap=1; r3-d;http:200;srv:200/finished=1;2190/15;1/1(pass) | r3-h5;http:200;srv:200/finished=1;0.03/0.25/0.74;snap=0; r3-d;http:200;srv:200/finished=1;1831/15;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-cancel | rapid/4 | r4-h5;http:200;srv:200/finished=1;25/94/0.71;snap=1; r4-d;http:200;srv:200/finished=1;2459/17;1/1(pass) | r4-h5;http:200;srv:200/finished=1;0.03/0.24/0.9;snap=0; r4-d;http:200;srv:200/finished=1;1802/13;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-keep | standalone/0 | no-history; s0-d;http:200;srv:200/finished=1;418/14;1/1(pass) | no-history; s0-d;http:200;srv:200/finished=1;328/13;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-keep | standalone/1 | no-history; s1-d;http:200;srv:200/finished=1;532/11;1/1(pass) | no-history; s1-d;http:200;srv:200/finished=1;567/14;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-keep | standalone/2 | no-history; s2-d;http:200;srv:200/finished=1;546/14;1/1(pass) | no-history; s2-d;http:200;srv:200/finished=1;558/204;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-keep | standalone/3 | no-history; s3-d;http:200;srv:200/finished=1;368/13;1/1(pass) | no-history; s3-d;http:200;srv:200/finished=1;382/13;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-keep | standalone/4 | no-history; s4-d;http:200;srv:200/finished=1;574/14;1/1(pass) | no-history; s4-d;http:200;srv:200/finished=1;676/13;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-keep | overlap/0 | o0-h2;http:200;srv:200/finished=1;25/323/0.75;snap=1; o0-d;http:200;srv:200/finished=1;1570/12;1/1(pass) | o0-h2;http:200;srv:200/finished=1;0.01/0.19/2.66;snap=0; o0-d;http:200;srv:200/finished=1;1736/21;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-keep | overlap/1 | o1-h2;http:200;srv:200/finished=1;20/314/0.72;snap=1; o1-d;http:200;srv:200/finished=1;1420/14;1/1(pass) | o1-h2;http:200;srv:200/finished=1;0.01/0.59/3.05;snap=0; o1-d;http:200;srv:200/finished=1;4810/49;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-keep | overlap/2 | o2-h2;http:200;srv:200/finished=1;22/78/0.96;snap=1; o2-d;http:200;srv:200/finished=1;1782/24;1/1(pass) | o2-h2;http:200;srv:200/finished=1;0.01/1.6/1.01;snap=0; o2-d;http:200;srv:200/finished=1;4097/29;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-keep | overlap/3 | o3-h2;http:200;srv:200/finished=1;21/340/0.91;snap=1; o3-d;http:200;srv:200/finished=1;2738/23;1/1(pass) | o3-h2;http:200;srv:200/finished=1;0.01/0.43/1.09;snap=0; o3-d;http:200;srv:200/finished=1;4172/37;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-keep | overlap/4 | o4-h2;http:200;srv:200/finished=1;272/101/0.92;snap=1; o4-d;http:200;srv:200/finished=1;2377/24;1/1(pass) | o4-h2;http:200;srv:200/finished=1;0.02/1.16/0.96;snap=0; o4-d;http:200;srv:200/finished=1;4789/36;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-keep | rapid/0 | r0-h5;http:200;srv:200/finished=1;33/138/0.73;snap=1; r0-d;http:200;srv:200/finished=1;3011/23;1/1(pass) | r0-h5;http:200;srv:200/finished=1;0.01/0.66/0.98;snap=0; r0-d;http:200;srv:200/finished=1;4039/474;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-keep | rapid/1 | r1-h5;http:200;srv:200/finished=1;24/93/0.69;snap=1; r1-d;http:200;srv:200/finished=1;2586/17;1/1(pass) | r1-h5;http:200;srv:200/finished=1;0.02/2/1.01;snap=0; r1-d;http:200;srv:200/finished=1;4337/65;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-keep | rapid/2 | r2-h5;http:200;srv:200/finished=1;22/83/0.74;snap=1; r2-d;http:200;srv:200/finished=1;2291/16;1/1(pass) | r2-h5;http:200;srv:200/finished=1;0.1/0.32/1.06;snap=0; r2-d;http:200;srv:200/finished=1;3926/36;1/1(pass) | matched |
| original-requests/1 | base-keep:fixed-keep | rapid/3 | r3-h5;http:200;srv:200/finished=1;21/87/0.7;snap=1; r3-d;http:200;srv:200/finished=1;2190/15;1/1(pass) | r3-h5;http:200;srv:200/finished=1;0.02/1.25/1.08;snap=0; r3-d;http:200;srv:200/finished=1;5822/599;0/1(late) | matched |
| original-requests/1 | base-keep:fixed-keep | rapid/4 | r4-h5;http:200;srv:200/finished=1;25/94/0.71;snap=1; r4-d;http:200;srv:200/finished=1;2459/17;1/1(pass) | r4-h5;http:200;srv:200/finished=1;0.02/0.26/1.09;snap=0; r4-d;http:200;srv:200/finished=1;3914/44;1/1(pass) | matched |
| original-requests/1 | base-cancel:fixed-cancel | standalone/0 | no-history; s0-d;http:200;srv:200/finished=1;2840/147;1/1(pass) | no-history; s0-d;http:200;srv:200/finished=1;375/17;1/1(pass) | matched |
| original-requests/1 | base-cancel:fixed-cancel | standalone/1 | no-history; s1-d;http:200;srv:200/finished=1;3003/68;1/1(pass) | no-history; s1-d;http:200;srv:200/finished=1;529/13;1/1(pass) | matched |
| original-requests/1 | base-cancel:fixed-cancel | standalone/2 | no-history; s2-d;http:200;srv:200/finished=1;3858/32;1/1(pass) | no-history; s2-d;http:200;srv:200/finished=1;528/202;1/1(pass) | matched |
| original-requests/1 | base-cancel:fixed-cancel | standalone/3 | no-history; s3-d;http:200;srv:200/finished=1;1173/27;1/1(pass) | no-history; s3-d;http:200;srv:200/finished=1;348/13;1/1(pass) | matched |
| original-requests/1 | base-cancel:fixed-cancel | standalone/4 | no-history; s4-d;http:200;srv:200/finished=1;1678/51;1/1(pass) | no-history; s4-d;http:200;srv:200/finished=1;653/12;1/1(pass) | matched |
| original-requests/1 | base-cancel:fixed-cancel | overlap/0 | o0-h2;http:200;srv:200/finished=1;34/435/0.98;snap=1; o0-d;http:200;srv:200/finished=1;3127/23;1/1(pass) | o0-h2;http:200;srv:200/finished=1;0.01/0.24/0.65;snap=0; o0-d;http:200;srv:200/finished=1;1706/14;1/1(pass) | matched |
| original-requests/1 | base-cancel:fixed-cancel | overlap/1 | o1-h2;http:200;srv:200/finished=1;35/414/0.75;snap=1; o1-d;http:200;srv:200/finished=1;2685/15;1/1(pass) | o1-h2;http:200;srv:200/finished=1;0.01/0.19/0.94;snap=0; o1-d;http:200;srv:200/finished=1;1280/13;1/1(pass) | matched |
| original-requests/1 | base-cancel:fixed-cancel | overlap/2 | o2-h2;http:200;srv:200/finished=1;24/95/0.88;snap=1; o2-d;http:200;srv:200/finished=1;2220/26;1/1(pass) | o2-h2;http:200;srv:200/finished=1;0.01/0.17/0.69;snap=0; o2-d;http:200;srv:200/finished=1;1478/13;1/1(pass) | matched |
| original-requests/1 | base-cancel:fixed-cancel | overlap/3 | o3-h2;http:200;srv:200/finished=1;21/74/0.97;snap=1; o3-d;http:200;srv:200/finished=1;2186/14;1/1(pass) | o3-h2;http:200;srv:200/finished=1;0.01/0.18/0.61;snap=0; o3-d;http:200;srv:200/finished=1;1379/13;1/1(pass) | matched |
| original-requests/1 | base-cancel:fixed-cancel | overlap/4 | o4-h2;http:200;srv:200/finished=1;20/83/0.63;snap=1; o4-d;http:200;srv:200/finished=1;1799/14;1/1(pass) | o4-h2;http:200;srv:200/finished=1;0.01/0.17/0.71;snap=0; o4-d;http:200;srv:200/finished=1;1280/13;1/1(pass) | matched |
| original-requests/1 | base-cancel:fixed-cancel | rapid/0 | r0-h5;http:200;srv:200/finished=1;22/75/0.94;snap=1; r0-d;http:200;srv:200/finished=1;2352/17;1/1(pass) | r0-h5;http:200;srv:200/finished=1;0.01/0.19/0.77;snap=0; r0-d;http:200;srv:200/finished=1;1654/13;1/1(pass) | matched |
| original-requests/1 | base-cancel:fixed-cancel | rapid/1 | r1-h5;http:200;srv:200/finished=1;37/142/0.97;snap=1; r1-d;http:200;srv:200/finished=1;2183/17;1/1(pass) | r1-h5;http:200;srv:200/finished=1;0.01/0.17/0.76;snap=0; r1-d;http:200;srv:200/finished=1;1898/13;1/1(pass) | matched |
| original-requests/1 | base-cancel:fixed-cancel | rapid/2 | r2-h5;http:200;srv:200/finished=1;25/93/0.76;snap=1; r2-d;http:200;srv:200/finished=1;2871/16;1/1(pass) | r2-h5;http:200;srv:200/finished=1;0.02/0.2/0.93;snap=0; r2-d;http:200;srv:200/finished=1;2174/27;1/1(pass) | matched |
| original-requests/1 | base-cancel:fixed-cancel | rapid/3 | r3-h5;http:200;srv:200/finished=1;22/86/0.71;snap=1; r3-d;http:200;srv:200/finished=1;2544/16;1/1(pass) | r3-h5;http:200;srv:200/finished=1;0.03/0.25/0.74;snap=0; r3-d;http:200;srv:200/finished=1;1831/15;1/1(pass) | matched |
| original-requests/1 | base-cancel:fixed-cancel | rapid/4 | r4-h5;http:200;srv:200/finished=1;21/78/0.75;snap=1; r4-d;http:200;srv:200/finished=1;2210/14;1/1(pass) | r4-h5;http:200;srv:200/finished=1;0.03/0.24/0.9;snap=0; r4-d;http:200;srv:200/finished=1;1802/13;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-cancel | standalone/0 | no-history; s0-d;http:200;srv:200/finished=1;408/14;1/1(pass) | no-history; s0-d;http:200;srv:200/finished=1;543/26;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-cancel | standalone/1 | no-history; s1-d;http:200;srv:200/finished=1;728/19;1/1(pass) | no-history; s1-d;http:200;srv:200/finished=1;705/14;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-cancel | standalone/2 | no-history; s2-d;http:200;srv:200/finished=1;632/19;1/1(pass) | no-history; s2-d;http:200;srv:200/finished=1;870/267;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-cancel | standalone/3 | no-history; s3-d;http:200;srv:200/finished=1;463/14;1/1(pass) | no-history; s3-d;http:200;srv:200/finished=1;587/22;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-cancel | standalone/4 | no-history; s4-d;http:200;srv:200/finished=1;748/23;1/1(pass) | no-history; s4-d;http:200;srv:200/finished=1;846/19;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-cancel | overlap/0 | o0-h2;http:200;srv:200/finished=1;36/445/0.98;snap=1; o0-d;http:200;srv:200/finished=1;2537/24;1/1(pass) | o0-h2;http:200;srv:200/finished=1;0/0.16/1.02;snap=0; o0-d;http:200;srv:200/finished=1;2430/25;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-cancel | overlap/1 | o1-h2;http:200;srv:200/finished=1;40/143/0.7;snap=1; o1-d;http:200;srv:200/finished=1;1933/15;1/1(pass) | o1-h2;http:200;srv:200/finished=1;0.01/0.25/0.67;snap=0; o1-d;http:200;srv:200/finished=1;1981/14;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-cancel | overlap/2 | o2-h2;http:200;srv:200/finished=1;31/85/0.89;snap=1; o2-d;http:200;srv:200/finished=1;1794/19;1/1(pass) | o2-h2;http:200;srv:200/finished=1;0.01/0.19/0.89;snap=0; o2-d;http:200;srv:200/finished=1;1481/15;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-cancel | overlap/3 | o3-h2;http:200;srv:200/finished=1;22/116/0.72;snap=1; o3-d;http:200;srv:200/finished=1;2313/14;1/1(pass) | o3-h2;http:200;srv:200/finished=1;0.02/0.24/0.94;snap=0; o3-d;http:200;srv:200/finished=1;2010/19;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-cancel | overlap/4 | o4-h2;http:200;srv:200/finished=1;21/118/0.79;snap=1; o4-d;http:200;srv:200/finished=1;2176/15;1/1(pass) | o4-h2;http:200;srv:200/finished=1;0.01/0.21/0.68;snap=0; o4-d;http:200;srv:200/finished=1;2026/206;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-cancel | rapid/0 | r0-h5;http:200;srv:200/finished=1;22/96/0.68;snap=1; r0-d;http:200;srv:200/finished=1;2459/19;1/1(pass) | r0-h5;http:200;srv:200/finished=1;0.01/0.36/0.91;snap=0; r0-d;http:200;srv:200/finished=1;1898/20;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-cancel | rapid/1 | r1-h5;http:200;srv:200/finished=1;33/114/0.76;snap=1; r1-d;http:200;srv:200/finished=1;2719/20;1/1(pass) | r1-h5;http:200;srv:200/finished=1;0.01/0.22/1.29;snap=0; r1-d;http:200;srv:200/finished=1;2806/22;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-cancel | rapid/2 | r2-h5;http:200;srv:200/finished=1;39/113/0.75;snap=1; r2-d;http:200;srv:200/finished=1;2654/14;1/1(pass) | r2-h5;http:200;srv:200/finished=1;0.03/0.22/0.97;snap=0; r2-d;http:200;srv:200/finished=1;2528/24;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-cancel | rapid/3 | r3-h5;http:200;srv:200/finished=1;40/343/1;snap=1; r3-d;http:200;srv:200/finished=1;2964/34;1/1(pass) | r3-h5;http:200;srv:200/finished=1;0.04/0.22/1.09;snap=0; r3-d;http:200;srv:200/finished=1;2546/27;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-cancel | rapid/4 | r4-h5;http:200;srv:200/finished=1;38/158/0.74;snap=1; r4-d;http:200;srv:200/finished=1;3759/23;1/1(pass) | r4-h5;http:200;srv:200/finished=1;0.04/0.28/0.98;snap=0; r4-d;http:200;srv:200/finished=1;2664/27;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-keep | standalone/0 | no-history; s0-d;http:200;srv:200/finished=1;408/14;1/1(pass) | no-history; s0-d;http:200;srv:200/finished=1;983/25;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-keep | standalone/1 | no-history; s1-d;http:200;srv:200/finished=1;728/19;1/1(pass) | no-history; s1-d;http:200;srv:200/finished=1;1902/29;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-keep | standalone/2 | no-history; s2-d;http:200;srv:200/finished=1;632/19;1/1(pass) | no-history; s2-d;http:200;srv:200/finished=1;1536/554;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-keep | standalone/3 | no-history; s3-d;http:200;srv:200/finished=1;463/14;1/1(pass) | no-history; s3-d;http:200;srv:200/finished=1;694/29;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-keep | standalone/4 | no-history; s4-d;http:200;srv:200/finished=1;748/23;1/1(pass) | no-history; s4-d;http:200;srv:200/finished=1;1018/24;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-keep | overlap/0 | o0-h2;http:200;srv:200/finished=1;36/445/0.98;snap=1; o0-d;http:200;srv:200/finished=1;2537/24;1/1(pass) | o0-h2;http:200;srv:200/finished=1;0.01/0.25/1.03;snap=0; o0-d;http:200;srv:200/finished=1;1879/19;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-keep | overlap/1 | o1-h2;http:200;srv:200/finished=1;40/143/0.7;snap=1; o1-d;http:200;srv:200/finished=1;1933/15;1/1(pass) | o1-h2;http:200;srv:200/finished=1;0.01/0.24/1.1;snap=0; o1-d;http:200;srv:200/finished=1;2740/420;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-keep | overlap/2 | o2-h2;http:200;srv:200/finished=1;31/85/0.89;snap=1; o2-d;http:200;srv:200/finished=1;1794/19;1/1(pass) | o2-h2;http:200;srv:200/finished=1;0.01/0.25/2.05;snap=0; o2-d;http:200;srv:200/finished=1;3258/23;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-keep | overlap/3 | o3-h2;http:200;srv:200/finished=1;22/116/0.72;snap=1; o3-d;http:200;srv:200/finished=1;2313/14;1/1(pass) | o3-h2;http:200;srv:200/finished=1;0.02/0.23/0.95;snap=0; o3-d;http:200;srv:200/finished=1;3121/24;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-keep | overlap/4 | o4-h2;http:200;srv:200/finished=1;21/118/0.79;snap=1; o4-d;http:200;srv:200/finished=1;2176/15;1/1(pass) | o4-h2;http:200;srv:200/finished=1;0.02/0.24/1.04;snap=0; o4-d;http:200;srv:200/finished=1;3340/24;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-keep | rapid/0 | r0-h5;http:200;srv:200/finished=1;22/96/0.68;snap=1; r0-d;http:200;srv:200/finished=1;2459/19;1/1(pass) | r0-h5;http:200;srv:200/finished=1;0.01/0.25/1.27;snap=0; r0-d;http:200;srv:200/finished=1;3838/64;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-keep | rapid/1 | r1-h5;http:200;srv:200/finished=1;33/114/0.76;snap=1; r1-d;http:200;srv:200/finished=1;2719/20;1/1(pass) | r1-h5;http:200;srv:200/finished=1;0.02/0.24/0.98;snap=0; r1-d;http:200;srv:200/finished=1;3686/35;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-keep | rapid/2 | r2-h5;http:200;srv:200/finished=1;39/113/0.75;snap=1; r2-d;http:200;srv:200/finished=1;2654/14;1/1(pass) | r2-h5;http:200;srv:200/finished=1;0.02/0.24/0.98;snap=0; r2-d;http:200;srv:200/finished=1;3846/39;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-keep | rapid/3 | r3-h5;http:200;srv:200/finished=1;40/343/1;snap=1; r3-d;http:200;srv:200/finished=1;2964/34;1/1(pass) | r3-h5;http:200;srv:200/finished=1;0.03/0.23/3.06;snap=0; r3-d;http:200;srv:200/finished=1;4129/42;1/1(pass) | matched |
| original-requests/2 | base-keep:fixed-keep | rapid/4 | r4-h5;http:200;srv:200/finished=1;38/158/0.74;snap=1; r4-d;http:200;srv:200/finished=1;3759/23;1/1(pass) | r4-h5;http:200;srv:200/finished=1;0.03/0.23/2.93;snap=0; r4-d;http:200;srv:200/finished=1;4206/45;1/1(pass) | matched |
| original-requests/2 | base-cancel:fixed-cancel | standalone/0 | no-history; s0-d;http:200;srv:200/finished=1;356/13;1/1(pass) | no-history; s0-d;http:200;srv:200/finished=1;543/26;1/1(pass) | matched |
| original-requests/2 | base-cancel:fixed-cancel | standalone/1 | no-history; s1-d;http:200;srv:200/finished=1;640/16;1/1(pass) | no-history; s1-d;http:200;srv:200/finished=1;705/14;1/1(pass) | matched |
| original-requests/2 | base-cancel:fixed-cancel | standalone/2 | no-history; s2-d;http:200;srv:200/finished=1;682/13;1/1(pass) | no-history; s2-d;http:200;srv:200/finished=1;870/267;1/1(pass) | matched |
| original-requests/2 | base-cancel:fixed-cancel | standalone/3 | no-history; s3-d;http:200;srv:200/finished=1;465/14;1/1(pass) | no-history; s3-d;http:200;srv:200/finished=1;587/22;1/1(pass) | matched |
| original-requests/2 | base-cancel:fixed-cancel | standalone/4 | no-history; s4-d;http:200;srv:200/finished=1;625/16;1/1(pass) | no-history; s4-d;http:200;srv:200/finished=1;846/19;1/1(pass) | matched |
| original-requests/2 | base-cancel:fixed-cancel | overlap/0 | o0-h2;http:200;srv:200/finished=1;22/152/0.84;snap=1; o0-d;http:200;srv:200/finished=1;2047/24;1/1(pass) | o0-h2;http:200;srv:200/finished=1;0/0.16/1.02;snap=0; o0-d;http:200;srv:200/finished=1;2430/25;1/1(pass) | matched |
| original-requests/2 | base-cancel:fixed-cancel | overlap/1 | o1-h2;http:200;srv:200/finished=1;28/83/0.99;snap=1; o1-d;http:200;srv:200/finished=1;2233/25;1/1(pass) | o1-h2;http:200;srv:200/finished=1;0.01/0.25/0.67;snap=0; o1-d;http:200;srv:200/finished=1;1981/14;1/1(pass) | matched |
| original-requests/2 | base-cancel:fixed-cancel | overlap/2 | o2-h2;http:200;srv:200/finished=1;23/107/0.64;snap=1; o2-d;http:200;srv:200/finished=1;1881/14;1/1(pass) | o2-h2;http:200;srv:200/finished=1;0.01/0.19/0.89;snap=0; o2-d;http:200;srv:200/finished=1;1481/15;1/1(pass) | matched |
| original-requests/2 | base-cancel:fixed-cancel | overlap/3 | o3-h2;http:200;srv:200/finished=1;20/117/0.91;snap=1; o3-d;http:200;srv:200/finished=1;2552/27;1/1(pass) | o3-h2;http:200;srv:200/finished=1;0.02/0.24/0.94;snap=0; o3-d;http:200;srv:200/finished=1;2010/19;1/1(pass) | matched |
| original-requests/2 | base-cancel:fixed-cancel | overlap/4 | o4-h2;http:200;srv:200/finished=1;25/81/0.93;snap=1; o4-d;http:200;srv:200/finished=1;2011/25;1/1(pass) | o4-h2;http:200;srv:200/finished=1;0.01/0.21/0.68;snap=0; o4-d;http:200;srv:200/finished=1;2026/206;1/1(pass) | matched |
| original-requests/2 | base-cancel:fixed-cancel | rapid/0 | r0-h5;http:200;srv:200/finished=1;22/87/0.65;snap=1; r0-d;http:200;srv:200/finished=1;2507/16;1/1(pass) | r0-h5;http:200;srv:200/finished=1;0.01/0.36/0.91;snap=0; r0-d;http:200;srv:200/finished=1;1898/20;1/1(pass) | matched |
| original-requests/2 | base-cancel:fixed-cancel | rapid/1 | r1-h5;http:200;srv:200/finished=1;21/291/0.69;snap=1; r1-d;http:200;srv:200/finished=1;2480/14;1/1(pass) | r1-h5;http:200;srv:200/finished=1;0.01/0.22/1.29;snap=0; r1-d;http:200;srv:200/finished=1;2806/22;1/1(pass) | matched |
| original-requests/2 | base-cancel:fixed-cancel | rapid/2 | r2-h5;http:200;srv:200/finished=1;24/109/0.81;snap=1; r2-d;http:200;srv:200/finished=1;2553/25;1/1(pass) | r2-h5;http:200;srv:200/finished=1;0.03/0.22/0.97;snap=0; r2-d;http:200;srv:200/finished=1;2528/24;1/1(pass) | matched |
| original-requests/2 | base-cancel:fixed-cancel | rapid/3 | r3-h5;http:200;srv:200/finished=1;41/177/0.95;snap=1; r3-d;http:200;srv:200/finished=1;3036/28;1/1(pass) | r3-h5;http:200;srv:200/finished=1;0.04/0.22/1.09;snap=0; r3-d;http:200;srv:200/finished=1;2546/27;1/1(pass) | matched |
| original-requests/2 | base-cancel:fixed-cancel | rapid/4 | r4-h5;http:200;srv:200/finished=1;549/263/0.95;snap=1; r4-d;http:200;srv:200/finished=1;3843/29;1/1(pass) | r4-h5;http:200;srv:200/finished=1;0.04/0.28/0.98;snap=0; r4-d;http:200;srv:200/finished=1;2664/27;1/1(pass) | matched |
| original-requests/3 | base-keep:fixed-cancel | ALL | - | - | MISSING RUN 3-fixed-cancel |
| original-requests/3 | base-keep:fixed-keep | standalone/0 | no-history; s0-d;http:200;srv:200/finished=1;500/20;1/1(pass) | no-history; s0-d;http:200;srv:200/finished=1;416/15;1/1(pass) | matched |
| original-requests/3 | base-keep:fixed-keep | standalone/1 | no-history; s1-d;http:200;srv:200/finished=1;820/20;1/1(pass) | no-history; s1-d;http:200;srv:200/finished=1;678/20;1/1(pass) | matched |
| original-requests/3 | base-keep:fixed-keep | standalone/2 | no-history; s2-d;http:200;srv:200/finished=1;821/21;1/1(pass) | no-history; s2-d;http:200;srv:200/finished=1;774/228;1/1(pass) | matched |
| original-requests/3 | base-keep:fixed-keep | standalone/3 | no-history; s3-d;http:200;srv:200/finished=1;453/15;1/1(pass) | no-history; s3-d;http:200;srv:200/finished=1;506/17;1/1(pass) | matched |
| original-requests/3 | base-keep:fixed-keep | standalone/4 | no-history; s4-d;http:200;srv:200/finished=1;823/21;1/1(pass) | no-history; s4-d;http:200;srv:200/finished=1;706/15;1/1(pass) | matched |
| original-requests/3 | base-keep:fixed-keep | overlap/0 | o0-h2;http:200;srv:200/finished=1;35/123/1.05;snap=1; o0-d;http:200;srv:200/finished=1;2585/21;1/1(pass) | o0-h2;http:200;srv:200/finished=1;0/0.41/0.92;snap=0; o0-d;http:200;srv:200/finished=1;2152/21;1/1(pass) | matched |
| original-requests/3 | base-keep:fixed-keep | overlap/1 | o1-h2;http:200;srv:200/finished=1;37/115/0.93;snap=1; o1-d;http:200;srv:200/finished=1;2364/19;1/1(pass) | o1-h2;http:200;srv:200/finished=1;0.01/0.27/0.92;snap=0; o1-d;http:200;srv:200/finished=1;2151/22;1/1(pass) | matched |
| original-requests/3 | base-keep:fixed-keep | overlap/2 | o2-h2;http:200;srv:200/finished=1;39/145/1.12;snap=1; o2-d;http:200;srv:200/finished=1;1976/20;1/1(pass) | o2-h2;http:200;srv:200/finished=1;0.01/0.23/0.9;snap=0; o2-d;http:200;srv:200/finished=1;1954/15;1/1(pass) | matched |
| original-requests/3 | base-keep:fixed-keep | overlap/3 | o3-h2;http:200;srv:200/finished=1;29/367/0.93;snap=1; o3-d;http:200;srv:200/finished=1;2750/23;1/1(pass) | o3-h2;http:200;srv:200/finished=1;0.02/0.25/0.95;snap=0; o3-d;http:200;srv:200/finished=1;2184/16;1/1(pass) | matched |
| original-requests/3 | base-keep:fixed-keep | overlap/4 | o4-h2;http:200;srv:200/finished=1;30/357/0.93;snap=1; o4-d;http:200;srv:200/finished=1;2574/21;1/1(pass) | o4-h2;http:200;srv:200/finished=1;0.02/0.26/1.03;snap=0; o4-d;http:200;srv:200/finished=1;1524/21;1/1(pass) | matched |
| original-requests/3 | base-keep:fixed-keep | rapid/0 | r0-h5;http:200;srv:200/finished=1;32/380/1.15;snap=1; r0-d;http:200;srv:200/finished=1;3027/19;1/1(pass) | r0-h5;http:200;srv:200/finished=1;0.01/0.24/0.9;snap=0; r0-d;http:200;srv:200/finished=1;2504/20;1/1(pass) | matched |
| original-requests/3 | base-keep:fixed-keep | rapid/1 | r1-h5;http:200;srv:200/finished=1;30/100/0.7;snap=1; r1-d;http:200;srv:200/finished=1;3030/21;1/1(pass) | r1-h5;http:200;srv:200/finished=1;0.01/0.29/0.69;snap=0; r1-d;http:200;srv:200/finished=1;2280/24;1/1(pass) | matched |
| original-requests/3 | base-keep:fixed-keep | rapid/2 | r2-h5;http:200;srv:200/finished=1;34/142/0.82;snap=1; r2-d;http:200;srv:200/finished=1;3117/16;1/1(pass) | r2-h5;http:200;srv:200/finished=1;0.02/0.28/0.68;snap=0; r2-d;http:200;srv:200/finished=1;2099/20;1/1(pass) | matched |
| original-requests/3 | base-keep:fixed-keep | rapid/3 | r3-h5;http:200;srv:200/finished=1;39/146/0.99;snap=1; r3-d;http:200;srv:200/finished=1;3302/22;1/1(pass) | r3-h5;http:200;srv:200/finished=1;0.03/0.29/1;snap=0; r3-d;http:200;srv:200/finished=1;2161/25;1/1(pass) | matched |
| original-requests/3 | base-keep:fixed-keep | rapid/4 | r4-h5;http:200;srv:200/finished=1;43/123/1.01;snap=1; r4-d;http:200;srv:200/finished=1;3441/20;1/1(pass) | r4-h5;http:200;srv:200/finished=1;0.03/0.19/0.7;snap=0; r4-d;http:200;srv:200/finished=1;2406/24;1/1(pass) | matched |
| original-requests/3 | base-cancel:fixed-cancel | ALL | - | - | MISSING RUN 3-base-cancel,3-fixed-cancel |
| original-requests/4 | base-keep:fixed-cancel | ALL | - | - | MISSING RUN 4-fixed-cancel |
| original-requests/4 | base-keep:fixed-keep | standalone/0 | no-history; s0-d;http:200;srv:200/finished=1;519/22;1/1(pass) | no-history; s0-d;http:200;srv:200/finished=1;4319/98;1/1(pass) | matched |
| original-requests/4 | base-keep:fixed-keep | standalone/1 | no-history; s1-d;http:200;srv:200/finished=1;650/14;1/1(pass) | no-history; s1-d;http:200;srv:200/finished=1;6221/90;0/1(late) | matched |
| original-requests/4 | base-keep:fixed-keep | standalone/2 | no-history; s2-d;http:200;srv:200/finished=1;756/18;1/1(pass) | no-history; s2-d;http:200;srv:200/finished=1;2520/491;1/1(pass) | matched |
| original-requests/4 | base-keep:fixed-keep | standalone/3 | no-history; s3-d;http:200;srv:200/finished=1;448/16;1/1(pass) | no-history; s3-d;http:200;srv:200/finished=1;1886/95;1/1(pass) | matched |
| original-requests/4 | base-keep:fixed-keep | standalone/4 | no-history; s4-d;http:200;srv:200/finished=1;773/22;1/1(pass) | no-history; s4-d;http:200;srv:200/finished=1;8924/440;0/1(late) | matched |
| original-requests/4 | base-keep:fixed-keep | overlap/0 | o0-h2;http:200;srv:200/finished=1;30/122/0.67;snap=1; o0-d;http:200;srv:200/finished=1;2467/17;1/1(pass) | o0-h2;http:200;srv:200/finished=1;0.01/0.26/4.77;snap=0; o0-d;http:200;srv:200/finished=1;13693/35;0/1(late) | matched |
| original-requests/4 | base-keep:fixed-keep | overlap/1 | o1-h2;http:200;srv:200/finished=1;25/110/0.65;snap=1; o1-d;http:200;srv:200/finished=1;1433/14;1/1(pass) | o1-h2;http:200;srv:200/finished=1;0.03/0.27/0.94;snap=0; o1-d;http:200;srv:200/finished=1;11533/77;0/1(late) | matched |
| original-requests/4 | base-keep:fixed-keep | overlap/2 | o2-h2;http:200;srv:200/finished=1;26/97/0.79;snap=1; o2-d;http:200;srv:200/finished=1;1797/16;1/1(pass) | o2-h2;http:200;srv:200/finished=1;0.1/0.84/1.11;snap=0; o2-d;http:200;srv:200/finished=1;17228/111;0/1(late) | matched |
| original-requests/4 | base-keep:fixed-keep | overlap/3 | o3-h2;http:200;srv:200/finished=1;37/119/0.97;snap=1; o3-d;http:200;srv:200/finished=1;2585/22;1/1(pass) | o3-h2;http:200;srv:200/finished=1;0.03/0.24/1;snap=0; o3-d;http:200;srv:200/finished=1;3743/27;1/1(pass) | matched |
| original-requests/4 | base-keep:fixed-keep | overlap/4 | o4-h2;http:200;srv:200/finished=1;28/135/0.75;snap=1; o4-d;http:200;srv:200/finished=1;2334/24;1/1(pass) | o4-h2;http:200;srv:200/finished=1;0.02/0.24/0.9;snap=0; o4-d;http:200;srv:200/finished=1;2723/30;1/1(pass) | matched |
| original-requests/4 | base-keep:fixed-keep | rapid/0 | r0-h5;http:200;srv:200/finished=1;42/224/1.15;snap=1; r0-d;http:200;srv:200/finished=1;3886/42;1/1(pass) | r0-h5;http:200;srv:200/finished=1;0.01/0.25/0.91;snap=0; r0-d;http:200;srv:200/finished=1;2655/21;1/1(pass) | matched |
| original-requests/4 | base-keep:fixed-keep | rapid/1 | r1-h5;http:200;srv:200/finished=1;37/156/1.03;snap=1; r1-d;http:200;srv:200/finished=1;3715/18;1/1(pass) | r1-h5;http:200;srv:200/finished=1;0.01/0.34/1.1;snap=0; r1-d;http:200;srv:200/finished=1;2497/22;1/1(pass) | matched |
| original-requests/4 | base-keep:fixed-keep | rapid/2 | r2-h5;http:200;srv:200/finished=1;36/156/3.76;snap=1; r2-d;http:200;srv:200/finished=1;3218/26;1/1(pass) | r2-h5;http:200;srv:200/finished=1;0.02/0.18/0.93;snap=0; r2-d;http:200;srv:200/finished=1;2020/23;1/1(pass) | matched |
| original-requests/4 | base-keep:fixed-keep | rapid/3 | r3-h5;http:200;srv:200/finished=1;38/522/1.05;snap=1; r3-d;http:200;srv:200/finished=1;4111/36;1/1(pass) | r3-h5;http:200;srv:200/finished=1;0.02/0.22/1;snap=0; r3-d;http:200;srv:200/finished=1;2808/23;1/1(pass) | matched |
| original-requests/4 | base-keep:fixed-keep | rapid/4 | r4-h5;http:200;srv:200/finished=1;42/190/1.01;snap=1; r4-d;http:200;srv:200/finished=1;4138/28;1/1(pass) | r4-h5;http:200;srv:200/finished=1;0.03/0.22/0.64;snap=0; r4-d;http:200;srv:200/finished=1;2600/23;1/1(pass) | matched |
| original-requests/4 | base-cancel:fixed-cancel | ALL | - | - | MISSING RUN 4-base-cancel,4-fixed-cancel |
| rebuild-requests/1 | base-keep:fixed-cancel | standalone/0 | no-history; s0-d;http:200;srv:200/finished=1;413/20;1/1(pass) | no-history; s0-d;http:200;srv:200/finished=1;335/12;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-cancel | standalone/1 | no-history; s1-d;http:200;srv:200/finished=1;582/15;1/1(pass) | no-history; s1-d;http:200;srv:200/finished=1;534/13;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-cancel | standalone/2 | no-history; s2-d;http:200;srv:200/finished=1;556/11;1/1(pass) | no-history; s2-d;http:200;srv:200/finished=1;543/201;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-cancel | standalone/3 | no-history; s3-d;http:200;srv:200/finished=1;357/14;1/1(pass) | no-history; s3-d;http:200;srv:200/finished=1;356/14;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-cancel | standalone/4 | no-history; s4-d;http:200;srv:200/finished=1;669/17;1/1(pass) | no-history; s4-d;http:200;srv:200/finished=1;553/16;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-cancel | overlap/0 | o0-h2;http:200;srv:200/finished=1;22.96/88.79/0.67;snap=1; o0-d;http:200;srv:200/finished=1;1847/21;1/1(pass) | o0-h2;http:200;srv:200/finished=1;0.01/0.17/0.72;snap=0; o0-d;http:200;srv:200/finished=1;1326/18;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-cancel | overlap/1 | o1-h2;http:200;srv:200/finished=1;214.02/84.44/1.07;snap=1; o1-d;http:200;srv:200/finished=1;2282/14;1/1(pass) | o1-h2;http:200;srv:200/finished=1;0.01/0.17/0.66;snap=0; o1-d;http:200;srv:200/finished=1;1578/11;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-cancel | overlap/2 | o2-h2;http:200;srv:200/finished=1;35.01/123.89/0.67;snap=1; o2-d;http:200;srv:200/finished=1;2428/14;1/1(pass) | o2-h2;http:200;srv:200/finished=1;0.01/0.24/0.78;snap=0; o2-d;http:200;srv:200/finished=1;1664/16;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-cancel | overlap/3 | o3-h2;http:200;srv:200/finished=1;40.01/182.58/0.63;snap=1; o3-d;http:200;srv:200/finished=1;2693/15;1/1(pass) | o3-h2;http:200;srv:200/finished=1;0.02/0.34/0.65;snap=0; o3-d;http:200;srv:200/finished=1;1846/17;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-cancel | overlap/4 | o4-h2;http:200;srv:200/finished=1;37.03/113.94/0.95;snap=1; o4-d;http:200;srv:200/finished=1;2270/13;1/1(pass) | o4-h2;http:200;srv:200/finished=1;0.01/0.16/0.63;snap=0; o4-d;http:200;srv:200/finished=1;1111/13;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-cancel | rapid/0 | r0-h5;http:200;srv:200/finished=1;34.47/139.81/0.83;snap=1; r0-d;http:200;srv:200/finished=1;2954/15;1/1(pass) | r0-h5;http:200;srv:200/finished=1;0.01/0.16/0.67;snap=0; r0-d;http:200;srv:200/finished=1;1522/207;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-cancel | rapid/1 | r1-h5;http:200;srv:200/finished=1;70.16/120.85/0.95;snap=1; r1-d;http:200;srv:200/finished=1;3300/25;1/1(pass) | r1-h5;http:200;srv:200/finished=1;0.01/0.17/0.62;snap=0; r1-d;http:200;srv:200/finished=1;2114/19;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-cancel | rapid/2 | r2-h5;http:200;srv:200/finished=1;31.93/139.4/0.91;snap=1; r2-d;http:200;srv:200/finished=1;3845/27;1/1(pass) | r2-h5;http:200;srv:200/finished=1;0.02/0.25/0.94;snap=0; r2-d;http:200;srv:200/finished=1;2247/22;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-cancel | rapid/3 | r3-h5;http:200;srv:200/finished=1;45.49/155.52/1.19;snap=1; r3-d;http:200;srv:200/finished=1;3858/26;1/1(pass) | r3-h5;http:200;srv:200/finished=1;0.04/0.25/0.94;snap=0; r3-d;http:200;srv:200/finished=1;2129/23;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-cancel | rapid/4 | r4-h5;http:200;srv:200/finished=1;39.01/151.68/1.01;snap=1; r4-d;http:200;srv:200/finished=1;3526/22;1/1(pass) | r4-h5;http:200;srv:200/finished=1;0.03/0.22/1.07;snap=0; r4-d;http:200;srv:200/finished=1;1865/310;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-keep | standalone/0 | no-history; s0-d;http:200;srv:200/finished=1;413/20;1/1(pass) | no-history; s0-d;http:200;srv:200/finished=1;356/15;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-keep | standalone/1 | no-history; s1-d;http:200;srv:200/finished=1;582/15;1/1(pass) | no-history; s1-d;http:200;srv:200/finished=1;590/14;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-keep | standalone/2 | no-history; s2-d;http:200;srv:200/finished=1;556/11;1/1(pass) | no-history; s2-d;http:200;srv:200/finished=1;779/281;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-keep | standalone/3 | no-history; s3-d;http:200;srv:200/finished=1;357/14;1/1(pass) | no-history; s3-d;http:200;srv:200/finished=1;387/13;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-keep | standalone/4 | no-history; s4-d;http:200;srv:200/finished=1;669/17;1/1(pass) | no-history; s4-d;http:200;srv:200/finished=1;549/12;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-keep | overlap/0 | o0-h2;http:200;srv:200/finished=1;22.96/88.79/0.67;snap=1; o0-d;http:200;srv:200/finished=1;1847/21;1/1(pass) | o0-h2;http:200;srv:200/finished=1;0.01/0.2/0.63;snap=0; o0-d;http:200;srv:200/finished=1;1560/14;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-keep | overlap/1 | o1-h2;http:200;srv:200/finished=1;214.02/84.44/1.07;snap=1; o1-d;http:200;srv:200/finished=1;2282/14;1/1(pass) | o1-h2;http:200;srv:200/finished=1;0.01/0.17/0.65;snap=0; o1-d;http:200;srv:200/finished=1;1547/14;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-keep | overlap/2 | o2-h2;http:200;srv:200/finished=1;35.01/123.89/0.67;snap=1; o2-d;http:200;srv:200/finished=1;2428/14;1/1(pass) | o2-h2;http:200;srv:200/finished=1;0.01/0.18/0.64;snap=0; o2-d;http:200;srv:200/finished=1;1578/19;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-keep | overlap/3 | o3-h2;http:200;srv:200/finished=1;40.01/182.58/0.63;snap=1; o3-d;http:200;srv:200/finished=1;2693/15;1/1(pass) | o3-h2;http:200;srv:200/finished=1;0.01/0.17/0.62;snap=0; o3-d;http:200;srv:200/finished=1;1897/15;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-keep | overlap/4 | o4-h2;http:200;srv:200/finished=1;37.03/113.94/0.95;snap=1; o4-d;http:200;srv:200/finished=1;2270/13;1/1(pass) | o4-h2;http:200;srv:200/finished=1;0.02/0.21/0.69;snap=0; o4-d;http:200;srv:200/finished=1;1416/15;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-keep | rapid/0 | r0-h5;http:200;srv:200/finished=1;34.47/139.81/0.83;snap=1; r0-d;http:200;srv:200/finished=1;2954/15;1/1(pass) | r0-h5;http:200;srv:200/finished=1;0.01/0.18/0.67;snap=0; r0-d;http:200;srv:200/finished=1;1667/12;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-keep | rapid/1 | r1-h5;http:200;srv:200/finished=1;70.16/120.85/0.95;snap=1; r1-d;http:200;srv:200/finished=1;3300/25;1/1(pass) | r1-h5;http:200;srv:200/finished=1;0.04/0.26/0.96;snap=0; r1-d;http:200;srv:200/finished=1;2317/15;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-keep | rapid/2 | r2-h5;http:200;srv:200/finished=1;31.93/139.4/0.91;snap=1; r2-d;http:200;srv:200/finished=1;3845/27;1/1(pass) | r2-h5;http:200;srv:200/finished=1;0.02/0.24/1.02;snap=0; r2-d;http:200;srv:200/finished=1;3119/24;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-keep | rapid/3 | r3-h5;http:200;srv:200/finished=1;45.49/155.52/1.19;snap=1; r3-d;http:200;srv:200/finished=1;3858/26;1/1(pass) | r3-h5;http:200;srv:200/finished=1;0.02/0.24/0.92;snap=0; r3-d;http:200;srv:200/finished=1;2495/23;1/1(pass) | matched |
| rebuild-requests/1 | base-keep:fixed-keep | rapid/4 | r4-h5;http:200;srv:200/finished=1;39.01/151.68/1.01;snap=1; r4-d;http:200;srv:200/finished=1;3526/22;1/1(pass) | r4-h5;http:200;srv:200/finished=1;0.03/0.2/0.93;snap=0; r4-d;http:200;srv:200/finished=1;2556/36;1/1(pass) | matched |
| rebuild-requests/1 | base-cancel:fixed-cancel | ALL | - | - | MISSING RUN 1-base-cancel |
| rebuild-requests/2 | base-keep:fixed-cancel | standalone/0 | no-history; s0-d;http:200;srv:200/finished=1;346/14;1/1(pass) | no-history; s0-d;http:200;srv:200/finished=1;419/19;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-cancel | standalone/1 | no-history; s1-d;http:200;srv:200/finished=1;607/20;1/1(pass) | no-history; s1-d;http:200;srv:200/finished=1;611/13;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-cancel | standalone/2 | no-history; s2-d;http:200;srv:200/finished=1;548/196;1/1(pass) | no-history; s2-d;http:200;srv:200/finished=1;692/238;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-cancel | standalone/3 | no-history; s3-d;http:200;srv:200/finished=1;442/23;1/1(pass) | no-history; s3-d;http:200;srv:200/finished=1;486/15;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-cancel | standalone/4 | no-history; s4-d;http:200;srv:200/finished=1;712/13;1/1(pass) | no-history; s4-d;http:200;srv:200/finished=1;707/21;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-cancel | overlap/0 | o0-h2;http:200;srv:200/finished=1;39.51/150.64/0.67;snap=1; o0-d;http:200;srv:200/finished=1;2979/19;1/1(pass) | o0-h2;http:200;srv:200/finished=1;0.01/0.26/0.93;snap=0; o0-d;http:200;srv:200/finished=1;2392/23;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-cancel | overlap/1 | o1-h2;http:200;srv:200/finished=1;36.56/157.61/0.93;snap=1; o1-d;http:200;srv:200/finished=1;2535/24;1/1(pass) | o1-h2;http:200;srv:200/finished=1;0.01/0.25/0.87;snap=0; o1-d;http:200;srv:200/finished=1;1560/13;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-cancel | overlap/2 | o2-h2;http:200;srv:200/finished=1;28.43/110.06/0.92;snap=1; o2-d;http:200;srv:200/finished=1;2041/24;1/1(pass) | o2-h2;http:200;srv:200/finished=1;0.01/0.16/0.89;snap=0; o2-d;http:200;srv:200/finished=1;1463/19;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-cancel | overlap/3 | o3-h2;http:200;srv:200/finished=1;30.75/382.08/0.69;snap=1; o3-d;http:200;srv:200/finished=1;2634/27;1/1(pass) | o3-h2;http:200;srv:200/finished=1;0.02/0.22/0.7;snap=0; o3-d;http:200;srv:200/finished=1;1956/22;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-cancel | overlap/4 | o4-h2;http:200;srv:200/finished=1;32.21/91.24/0.67;snap=1; o4-d;http:200;srv:200/finished=1;1839/16;1/1(pass) | o4-h2;http:200;srv:200/finished=1;0.02/0.17/0.75;snap=0; o4-d;http:200;srv:200/finished=1;1601/23;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-cancel | rapid/0 | r0-h5;http:200;srv:200/finished=1;21.5/122.56/0.67;snap=1; r0-d;http:200;srv:200/finished=1;2474/15;1/1(pass) | r0-h5;http:200;srv:200/finished=1;0.01/0.29/0.64;snap=0; r0-d;http:200;srv:200/finished=1;2061/14;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-cancel | rapid/1 | r1-h5;http:200;srv:200/finished=1;20.79/78.7/0.67;snap=1; r1-d;http:200;srv:200/finished=1;2369/14;1/1(pass) | r1-h5;http:200;srv:200/finished=1;0.04/0.25/0.67;snap=0; r1-d;http:200;srv:200/finished=1;1805/18;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-cancel | rapid/2 | r2-h5;http:200;srv:200/finished=1;20.42/77.03/0.67;snap=1; r2-d;http:200;srv:200/finished=1;2232/15;1/1(pass) | r2-h5;http:200;srv:200/finished=1;0.02/0.17/0.73;snap=0; r2-d;http:200;srv:200/finished=1;1851/15;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-cancel | rapid/3 | r3-h5;http:200;srv:200/finished=1;20.93/82.0/0.7;snap=1; r3-d;http:200;srv:200/finished=1;2267/15;1/1(pass) | r3-h5;http:200;srv:200/finished=1;0.02/0.16/0.68;snap=0; r3-d;http:200;srv:200/finished=1;1580/12;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-cancel | rapid/4 | r4-h5;http:200;srv:200/finished=1;27.44/75.37/0.76;snap=1; r4-d;http:200;srv:200/finished=1;2221/15;1/1(pass) | r4-h5;http:200;srv:200/finished=1;0.02/0.36/0.83;snap=0; r4-d;http:200;srv:200/finished=1;2400/15;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-keep | standalone/0 | no-history; s0-d;http:200;srv:200/finished=1;346/14;1/1(pass) | no-history; s0-d;http:200;srv:200/finished=1;546/21;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-keep | standalone/1 | no-history; s1-d;http:200;srv:200/finished=1;607/20;1/1(pass) | no-history; s1-d;http:200;srv:200/finished=1;907/21;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-keep | standalone/2 | no-history; s2-d;http:200;srv:200/finished=1;548/196;1/1(pass) | no-history; s2-d;http:200;srv:200/finished=1;788/240;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-keep | standalone/3 | no-history; s3-d;http:200;srv:200/finished=1;442/23;1/1(pass) | no-history; s3-d;http:200;srv:200/finished=1;518/19;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-keep | standalone/4 | no-history; s4-d;http:200;srv:200/finished=1;712/13;1/1(pass) | no-history; s4-d;http:200;srv:200/finished=1;787/23;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-keep | overlap/0 | o0-h2;http:200;srv:200/finished=1;39.51/150.64/0.67;snap=1; o0-d;http:200;srv:200/finished=1;2979/19;1/1(pass) | o0-h2;http:200;srv:200/finished=1;0.01/0.23/0.85;snap=0; o0-d;http:200;srv:200/finished=1;2025/14;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-keep | overlap/1 | o1-h2;http:200;srv:200/finished=1;36.56/157.61/0.93;snap=1; o1-d;http:200;srv:200/finished=1;2535/24;1/1(pass) | o1-h2;http:200;srv:200/finished=1;0.01/0.18/0.65;snap=0; o1-d;http:200;srv:200/finished=1;1668/12;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-keep | overlap/2 | o2-h2;http:200;srv:200/finished=1;28.43/110.06/0.92;snap=1; o2-d;http:200;srv:200/finished=1;2041/24;1/1(pass) | o2-h2;http:200;srv:200/finished=1;0.01/0.23/0.65;snap=0; o2-d;http:200;srv:200/finished=1;1592/21;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-keep | overlap/3 | o3-h2;http:200;srv:200/finished=1;30.75/382.08/0.69;snap=1; o3-d;http:200;srv:200/finished=1;2634/27;1/1(pass) | o3-h2;http:200;srv:200/finished=1;0.01/0.18/0.62;snap=0; o3-d;http:200;srv:200/finished=1;1591/14;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-keep | overlap/4 | o4-h2;http:200;srv:200/finished=1;32.21/91.24/0.67;snap=1; o4-d;http:200;srv:200/finished=1;1839/16;1/1(pass) | o4-h2;http:200;srv:200/finished=1;0.02/0.23/0.66;snap=0; o4-d;http:200;srv:200/finished=1;1513/18;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-keep | rapid/0 | r0-h5;http:200;srv:200/finished=1;21.5/122.56/0.67;snap=1; r0-d;http:200;srv:200/finished=1;2474/15;1/1(pass) | r0-h5;http:200;srv:200/finished=1;0.01/0.19/0.65;snap=0; r0-d;http:200;srv:200/finished=1;1648/13;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-keep | rapid/1 | r1-h5;http:200;srv:200/finished=1;20.79/78.7/0.67;snap=1; r1-d;http:200;srv:200/finished=1;2369/14;1/1(pass) | r1-h5;http:200;srv:200/finished=1;0.01/0.2/0.63;snap=0; r1-d;http:200;srv:200/finished=1;1596/12;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-keep | rapid/2 | r2-h5;http:200;srv:200/finished=1;20.42/77.03/0.67;snap=1; r2-d;http:200;srv:200/finished=1;2232/15;1/1(pass) | r2-h5;http:200;srv:200/finished=1;0.02/0.51/0.8;snap=0; r2-d;http:200;srv:200/finished=1;1626/13;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-keep | rapid/3 | r3-h5;http:200;srv:200/finished=1;20.93/82.0/0.7;snap=1; r3-d;http:200;srv:200/finished=1;2267/15;1/1(pass) | r3-h5;http:200;srv:200/finished=1;0.02/0.21/0.74;snap=0; r3-d;http:200;srv:200/finished=1;1849/12;1/1(pass) | matched |
| rebuild-requests/2 | base-keep:fixed-keep | rapid/4 | r4-h5;http:200;srv:200/finished=1;27.44/75.37/0.76;snap=1; r4-d;http:200;srv:200/finished=1;2221/15;1/1(pass) | r4-h5;http:200;srv:200/finished=1;0.03/0.17/0.68;snap=0; r4-d;http:200;srv:200/finished=1;1638/17;1/1(pass) | matched |
| rebuild-requests/2 | base-cancel:fixed-cancel | ALL | - | - | MISSING RUN 2-base-cancel |

### 10. v16 來源隔離、空輸入與完整清單（2027-01-01 19:10–19:14Z）

**修正方式。** 在既有 reconcile.py 的 main 接回 read_sources，取代原先直接向 records 累加的讀法，不新增第二套量測／對帳工具。每個 CLI 來源先獨立讀取、確認有請求並驗證原有鍵，再檢查 dataset 標籤的來源唯一性；所有來源通過前不寫 CSV 或報表。

- 採取「明確拒絕歧義」而非自動改標籤。不同來源即使請求鍵互補，只要 dataset 相同，就列出兩個來源絕對路徑、ambiguous dataset，exit 2。無標籤 CSV 的檔名與 JSON 目錄末段僅保留為顯示名稱，不能據此合併。CSV 匯出保留標籤，分別匯出重讀仍拒絕碰撞。
- 每個來源必須有請求；空目錄、零請求 JSON、空 CSV、僅表頭 CSV 明列 missing requests 與路徑、exit 2。有效來源前後混入空來源也拒絕；同一目錄有有效 JSON，不能掩蓋另一個零請求 JSON。
- 單一來源內可有多個 dataset；完整單一匯出重讀的原有配對不變。刻意拆成同標籤的兩個輸入後，工具不猜測它們是否本來同源；應保留原完整來源，不能用同標籤當成合併證據。重複 request key、多個 last_valid、未取整時間、HTTP 終態、受理／finished／未知分類的既有規則未改。

**空目錄還原與自測。** 以第 2 節的原 extract.py 還原五工具、核對表頭雜湊。reconcile.py 現行 SHA256 為 `00272a87101169455fee223142ef7af0c5520c57613617cc696b8a44b655c1be`；其餘四工具和 extract.py 未改。11 個內建方法通過，exit 0（8.985 秒）。新增四個方法都經真實 subprocess CLI 取得 returncode，不以輸出猜測完成：

| 內建方法 | 覆蓋 |
|---|---|
| test_cli_complementary_csv_sources_and_export | 同名有／無 dataset CSV、互補鍵、單獨讀、合讀、分別匯出再合讀、拒絕時不建立 CSV |
| test_cli_same_named_json_directories_and_export | 兩個 out 目錄、單獨讀、合讀、各自匯出重讀 |
| test_cli_empty_sources_alone_and_mixed | 空目錄、零請求 JSON、僅表頭／空 CSV，單獨或在有效來源前後；同目錄有效檔不能掩蓋零請求檔 |
| test_cli_single_source_pairing_and_duplicate_keys | 同來源 15 組配對及匯出重讀不變、同來源重複鍵仍拒絕 |

**指定留存反例實跑。** 從未改的 rebuild-requests.csv 篩選 1-base-keep 與 1-fixed-cancel，各 61 筆，保留原表頭，分別寫入全新隔離目錄 a/out.csv、b/out.csv；沒有修改資料集標籤或補請求。JSON 格式案例用這兩組既有列轉為 bench2 requests 結構，各置於 a/out、b/out 的對應 run JSON。這只是格式／來源回歸 fixture，不是新量測，也沒有從取整 CSV 恢復原始時間精度。

| 正式 CLI 輸入 | returncode | matched | 結果 |
|---|---|---|---|
| a/out.csv、b/out.csv 各自讀取及各自匯出 | 各 0 | 各 0 | 缺比較 run 明列，不借另一來源 |
| 兩份 out.csv 合讀 | 2 | 0 | ambiguous dataset 'out'，列出兩份路徑 |
| 各自匯出的 export.csv 合讀 | 2 | 0 | ambiguous dataset 'out'，原標籤不能繞過 |
| a/out、b/out JSON 目錄各自讀取及各自匯出 | 各 0 | 各 0 | 無跨來源配對 |
| 兩個 out JSON 目錄合讀 | 2 | 0 | ambiguous dataset 'out' |
| JSON 各自匯出 CSV 再合讀 | 2 | 0 | ambiguous dataset 'out' |
| 空目錄／零請求 JSON／僅表頭 CSV，單獨或混在有效 CSV 前後（9 次） | 全為 2 | 0 | missing requests 指出缺件，stdout 空白 |
| original-requests.csv ＋ rebuild-requests.csv | 0 | 180 | 1098 筆，120 組 history、60 組 standalone |
| 以上兩份完整匯出成一份 joined.csv 再讀取 | 0 | 180 | 報表逐字相同 |

第 9 節完整報表仍逐字相同；原始基準 90/90、修正 84/90、部署組合 30/30，六筆 late 原樣保留。兩份原 CSV 與三份瀏覽器原件雜湊未變。v11 與本輪修正都是重算留存資料，不把靜態重算當新併發量測。

**本輪 API／UI 實跑。** anchor `57aeb2cd527f`，五個產品與測試檔對 58612a9d7d 的 diff 仍為空。以第 6 節原命令執行，API 33 passed、skipped 0、61.97 秒、exit 0；UI 29 passed、skipped 0、21.08 秒、exit 0。以同步 shell 原退出碼及 JUnit 判定；API 僅有既有 StarletteDeprecationWarning，未放寬斷言或期限。收據為本次 task scratch 的 api.log、api-junit.xml、ui.log、ui-junit.xml；本頁保留命令與結果，不將暫存當成唯一交付。

**舊版唯一失敗檢查已定位。** 2027-01-01 19:08Z 對 PR #2324 的 head `9af4683eed96129a8ba6e61a0306c3e4b65511a7` 查詢 statusCheckRollup：唯一 state=FAILURE 是 `task-review-gate`，即第四輪獨審退修，不是 CI job／step 失敗。CI [53175016948/1](https://github.com/alfloop-dev/odayplus/actions/runs/53175016948/attempts/1) 的 product、orchestrator、product-e2e-acceptance（job 164665840191）、product-e2e-gate（job 164673624872）等全部 success；Request automatic dev release after checks 為 skipped。第四輪獨審已核對其正式 Playwright 130 passed、exit 0，含 :342、:1029。此項與第 7 節舊 PG 準備逾時分開，不把獨審 failure 當 product-db 彙總失敗，也不繞過獨審 gate。新版必要 CI 必須由本輪最終提交觸發並在 PR 的同 head 查驗，舊 SHA 成功不替代新 SHA；同版 CI 收據以 canonical task note／PR checks 記錄。

**交審完整清單。**

| 驗收／前輪問題 | 本輪對照與界線 |
|---|---|
| 1：history／photo 可見性與零全量快照；第一輪的重複規則及假陽性資料 | 五檔未改；API 33 實跑，持久租戶／範圍、角色／所有權、遮罩、撤回、內容摘要、版本不可用與零快照測試仍通過（第 6 節） |
| 2：被取代 history 請求實際取消、身份與過期保護 | UI 29 實跑，切換物件／讀取者、重試、卸載及舊結果保護仍通過；不宣稱會停止上游已受理工作 |
| 3：完整 seed、分母與因果更正、最後有效同輪配對、精度／終態／受理、來源隔離及空輸入 | 原重建入口、原件、逐輪階段與取消／未知分母保留；新 CLI 來源反例逐項通過；第 9 節 180 組未變，六筆 late 不改成功 |
| 4：API／UI 回歸、兩案瀏覽器原件、必要 CI 與 Codex 獨審 | 本輪回歸如上；瀏覽器歷史原件、exit 0 及舊 CI 130 通過保留；新 head 必要 CI／獨審另查，未完成前不宣稱驗收完成或 done |
| 合併後完整產品負載與 F11 | 仍交甘特圖原卡同步 dev、同 SHA 兩寬度正式完整 E2E 及獨審；F11 人工遠端視覺驗收保留，不以隔離對照替代 |

前四輪退修與隔離量測限制全部保留，不更改外部留言、原卡或 parser 原卡。沿原 PR #2324 送新 SHA 交 Codex，請第一輪列完整驗收清單及同類問題。

### 11. v26 輸出前重複 `last_valid` 拒絕與正式 CLI 回歸（2027-01-01 20:26–20:30Z）

**退修前重現（`cf2061f098` 原 `reconcile.py`，SHA256 `00272a87101169455fee223142ef7af0c5520c57613617cc696b8a44b655c1be`）。** 以同一個 `1-fixed-cancel.json` 的 `r0-h4`、`r0-h5` 同時標記 `"last_valid": true`，在隔離暫存目錄執行正式 CLI 並帶 `--csv`：

| 情境 | returncode | stdout 行數 | CSV 是否建立 | CSV 資料列數 | stderr |
|---|---|---|---|---|---|
| 僅 `1-fixed-cancel.json`（無對照 run） | 0 | 21 | 是 | 2 | 空 |
| `1-fixed-cancel.json` + `1-base-keep.json`（有對照 run） | 1 | 31 | 是 | 3 | `ValueError: multiple last_valid: [('1-fixed-cancel', 'r0-h4'), ('1-fixed-cancel', 'r0-h5')]` |

**根因與修正。** 原 `validate`（`tools.md:589`）只檢查請求鍵唯一性，未驗證同輪 `last_valid` 唯一性；`render`（`tools.md:703`）遇到缺少對照 run 直接跳過，導致 `select_history` 未被呼叫；`main`（`tools.md:955`）又在 `render` 前就寫出 CSV。已在唯一既有 `reconcile.py` 完成最小修正，不另建工具、不改產品與其他四個工具：

- `validate(records)` 逐筆呼叫 `accepted(r)` 檢查相容性，並將 history（`"-h" in r["rid"]`）依 `(dataset, run, scenario_prefix, round_)` 分組，直接重用 `select_history(rows)` 拒絕任何同輪重複 `last_valid`，不再依賴配對渲染。
- `select_history(rows)` 錯誤訊息補帶 `dataset`（仍含 `multiple last_valid`），便於多來源定位。
- `main()` 將 `render(records)` 緩衝於 `io.StringIO()`；`read_sources` 與 `render` 皆成功後才寫入 `args.csv` 與 stdout，拒絕時 exit 2、stdout 空白、不建立新 CSV 且不覆寫既有目標檔。

**空目錄還原、自測與重現反例重驗。** `extract.py` 雜湊仍為 `1520c98a287c8c0af02d4728648186d7e95bd7e3f7c2d8a786b91ec6f0e7b250`；五個工具於新目錄還原通過。`reconcile.py` 現行 SHA256 為 `10f913995183512bf3d6c59098661dd9b47078a1ef41717b2b820be034b077cd`，其餘四個工具雜湊不變。`reconcile.py --self-test` 13 個方法全部通過（18.136 秒，exit 0）。

| 覆蓋項目 | 結果 |
|---|---|
| 原重現情境（無對照／有對照）×（不存在 CSV／既有哨兵 CSV） | 4 次皆 exit 2、stderr 指出 `multiple last_valid`、stdout 長度 0、新檔未建立、既有哨兵內容逐字不變 |
| `test_cli_duplicate_last_valid_rejected_before_output` | JSON 目錄、CSV（`COLUMNS` 與 `LEGACY_COLUMNS`）、有無對照 run、混合多來源（JSON+JSON、CSV+CSV、JSON+CSV 雙向順序），皆測不存在與既有哨兵 CSV，全數通過 |
| `test_cli_valid_missing_comparison_and_cross_round_isolation` | 正常缺對照 run（`r0-h5`、`r1-h5`、`o0-h2` 各標 `last_valid=1`）exit 0、列出 `MISSING RUN 1-base-keep`、匯出重讀 stdout 逐字相同 |
| 既有 `validate`／`select_history` 與來源隔離／空來源／精度／未知與失敗分母回歸 | 全部維持通過（13/13），跨輪／跨情境／跨 run／跨 dataset 獨立不互相衝突 |

**留存資料對帳核對。** 以還原的現行 `reconcile.py` 執行 `original-requests.csv rebuild-requests.csv --csv joined.csv`，輸出與第 9 節逐位元相同（0 diff）；`joined.csv` 共 1098 筆、180 組 `matched` 配對，匯出重讀 stdout 亦逐位元相同。原始基準 90/90、修正 84/90、部署組合 30/30，重建批次分列（基準 30/30、修正 60/60、部署組合 30/30）。未重跑負載量測。

**產品回歸實跑（anchor `b30ca621f025`）。** 五個產品與測試檔對 `58612a9d7d` 的 diff 仍為空。以第 6 節原命令同步實跑：
- API：`tests/integration/test_listing_platform_observations.py` — `33 passed, 1 warning in 38.35s`，JUnit `tests=33 failures=0 errors=0 skipped=0`，`exit 0`（僅既有 `StarletteDeprecationWarning`）。
- UI：`features/operator/network/__tests__/ListingPhotoHistory.test.tsx` — `29 passed (29)`，10.03s，JUnit `tests=29 failures=0 errors=0 skipped=0`，`exit 0`。

**原 PR #2324 剩餘失敗檢查查明。** 對 `cf2061f098f1e0eeb2084836b835cc84f288cc32` 查詢 `gh pr view 2324` 與 `gh pr checks 2324`：共 35 項檢查，33 項 `SUCCESS`、1 項 `SKIPPED`（`Request automatic dev release after checks`）、唯一 1 項 `FAILURE` 為 `task-review-gate`（v26 獨審退修狀態）。CI run [53186487682/1](https://github.com/alfloop-dev/odayplus/actions/runs/53186487682) 已 `completed / success`（含 `product`、`orchestrator`、`product-e2e-gate`、`product-e2e-acceptance`）。不得沿用舊簽核或舊 SHA 的 CI 成功作為新提交通過依據；本輪最終 SHA 推送後仍須完成新 CI 與 Codex 同分支獨審。

**七份交付檔雜湊。** 本頁更新後重新產生並執行 `sha256sum -c SHA256SUMS` 全數通過；五份未改動證據檔（`ci-342-1029.json`、`original-requests.csv`、`playwright-342-1029.json`、`playwright-terminal.txt`、`rebuild-requests.csv`）維持原雜湊。
