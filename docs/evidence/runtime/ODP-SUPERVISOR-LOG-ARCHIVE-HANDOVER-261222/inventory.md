# 舊版執行目錄活動記錄封存盤點

- 接回原卡：`ODP-SUPERVISOR-LOG-ARCHIVE-HANDOVER-261222`，對應其驗收第 1 項（先唯讀盤點）
- 本次：`ODP-SUPERVISOR-LOG-ARCHIVE-HANDOVER-261222-DEV-2`，負責人 Claude，獨審 Antigravity2
- 本次執行時間：2026-12-24T23:57:00Z 至 23:58:49Z；候選版本查核：2026-12-25T00:01:29Z 至 00:01:33Z
- 現役版本：`374675f0725af8f1dbdddc30cdeadb8b2ad448c0`；本分支起點：`441fef2f7d`
- 前次：`ODP-SUPERVISOR-LOG-ARCHIVE-HANDOVER-261222-DEV`，2026-12-22T19:06:29Z 至 19:07:16Z，PR #2051。前次輸出見 `git show 6c5c030872:<本檔路徑>`
- 範圍：只修改本文件。未改程式、設定、服務或現場記錄，也未改 #1950 的分支。

## 結論

1. **現存的執行目錄沒有漏接的封存檔。** 73 個執行目錄中 44 個仍在，都沒有 `.orchestrator/logs/activity-log-archive`，也沒有 `.gz`、`.rotating` 殘檔或相關連結。
2. **沒有找到「新版讀不到，而看板仍在使用」的記錄。** 現役版本與 #1950 候選都只讀共用的 `ai-activity-log.jsonl`，不讀任何封存。
3. **#1950 候選 `b6e73e1c` 合併後不會開始讀取封存。** 它與現役版本的記錄讀取、輪替程式相同，因此沒有「它要讀卻讀不到」的執行目錄封存。
4. **有 16 筆事件只留在 6 個舊目錄的本地 `ai-activity-log.jsonl`，與前次相同。** 涉及的卡片都不在現行看板上。
5. **共用記錄本身缺一段：2026-08-27T01:54:02Z 至 08-29T04:43:02Z，約 51 小時。** 原因仍未知，是否與封存交接有關也未知。在現存的執行目錄中找不到這段內容，也無法排除封存已隨不存在的目錄遺失。
6. **29 個目錄已不存在，內容仍標為未知。**

給原卡的建議：不加換版程式，並可解除對 `ODP-SUPERVISOR-REVIEW-RECOVERY-261214` 的相依，因為候選不讀封存，它是否合併都不影響上述結果。這不代表過去的換版從未遺失封存，第 5、6 項仍是未知。是否另外保存那 16 筆，由原卡或 Supervisor 決定。

第 3 項只對 `b6e73e1c` 成立。#1950 若再更新，需重跑「候選版本查核」。

## 原卡結案對照

由原卡 `ODP-SUPERVISOR-LOG-ARCHIVE-HANDOVER-261222` 送審，負責人 Claude，獨審 Antigravity2。

| 驗收 | 結果 |
|---|---|
| 1. 唯讀盤點；若沒有缺漏，附證據結案，不加程式 | 沒有找到新版讀不到且看板仍在使用的記錄，依此項結案。未改任何程式 |
| 2. 若需要修正，先確認舊監看程式已退出再交接 | 不適用，因為沒有需要交接的封存。本卡沒有實作或驗證換版交接 |
| 3. 不掃描不明目錄、不信任同名檔、不增加永久雙讀 | 只查換版紀錄列出的目錄；以內容雜湊比對；沒有新增讀取路徑 |
| 4. 阻擋項附可重現的輸出，由獨立帳號審查 | 沒有阻擋項。重跑指令與輸出見下文 |

送審前於 2026-12-25T01:09:04Z 至 01:11:08Z 以同一程式重跑，exit 0。與文末「完整輸出」（2026-12-24T23:57:00Z 那次）相比：

- 目錄仍是 73 個、44 個仍在，封存目錄與殘檔仍是無。共用封存仍是 54 份，雜湊不變。16 筆事件、51 小時缺口與 41 張卡也不變。
- 不同處只有現用記錄增加（1081 筆變 1357 筆）、現役目錄的事件數與項目數增加、沒有時間的分支次序，以及執行時間。文末輸出因此不更換。
- 2026-12-25T01:11:09Z 查核：#1950 head 仍是 `b6e73e1c`，現役版本仍是 `374675f0725a`。`origin/dev`（`2e90a2071d`）相對現役版本，沒有新增符合「候選版本查核」樣式的非測試程式行。
- 同時看板有 10 張卡、1 筆未結交接，所需事件在現用記錄內。

結案不代表過去從未遺失封存：51 小時缺口與 29 個已不存在的目錄仍是未知。

## 與 12/22 結果的差異

| 項目 | 12/22 | 本次 |
|---|---|---|
| 執行目錄 | 72 個，43 個仍在，29 個不存在 | 73 個，44 個仍在，29 個不存在 |
| 執行目錄內的封存、殘檔、相關連結 | 無 | 無 |
| 共用封存 | 52 份 | 54 份，原 52 份雜湊不變 |
| 銜接點 | 52 個，1 個不同 | 54 個，仍是同 1 個不同 |
| 只在舊目錄的事件 | 16 筆 | 同樣 16 筆，檔案雜湊不變 |
| 51 小時缺口與 41 張卡 | 未知 | 未變，仍未知 |
| 輪替常數 | 71 個版本相同 | 72 個版本相同 |
| 設定檔覆寫 50 MiB 門檻 | 40 份皆無 | 42 份皆無 |

### 2026-12-22T19:07:16Z 之後新增的執行目錄

只有 1 個：

| 目錄 | 分支建立 | 事件 | 封存目錄 | 本地獨有事件 |
|---|---|---|---|---|
| `/home/lupin/oday-plus-supervisor-runtime-374675f0725a`（現役） | 2026-12-24T17:27:12Z | 125 筆，17:35:22Z 至 23:56:25Z | 不存在 | 0 筆（本地 7 筆皆為版本庫內建） |

- 前次的現役目錄 `e4d8c52d165e` 已換下。它的封存目錄同樣不存在，本地獨有事件為 0 筆。
- 新增的 2 份共用封存是 `2026-12-23T1104Z` 與 `2026-12-24T2343Z`，都由 `ai_status.py` 的 5 MiB 輪替產生，且與前後銜接。
- 其餘舊目錄的「列出項目數」增加 1 或 3，全部是 12/24 產生的 `__pycache__/*.pyc`，不是記錄或封存。
- 輸出 B、C 中沒有時間的 4 個分支次序不固定，屬程式排序的並列情形，不是差異。

## 兩處封存不是同一份記錄

| 位置 | 寫入程式 | 觸發門檻 | 現場狀態 |
|---|---|---|---|
| `<看板根目錄>/archive/logs/ai-activity-log.jsonl-*.gz` | `scripts/ai_status.py:2113` `maybe_rotate_activity_log` | 5 MiB，保留最後 1000 筆 | 54 份 |
| `<執行目錄>/.orchestrator/logs/activity-log-archive/*.jsonl.gz` | `.orchestrator/common.py:1345` `_rotate_activity_log_if_needed` | 50 MiB，整檔移走 | 現存目錄皆無 |

- 兩支程式輪替同一個現用記錄，但寫到不同位置。行號以現役版本為準。
- 盤點到的 72 個版本，輪替常數完全相同（輸出 C）。
- 現存 42 份設定檔都沒有覆寫 50 MiB 門檻。
- 54 份封存解壓後為 5,242,965 至 6,618,861 位元組。在這 54 份封存與現用記錄涵蓋的期間，5 MiB 的輪替每次都先發生，記錄未接近 50 MiB。缺口期間的記錄大小未知。
- `common.py` 的 `ROOT` 由檔案實際位置算出。44 個現存目錄的實際 `ROOT` 都等於自身路徑，沒有連結轉向。
- `/home/lupin/oday-plus-supervisor-runtime-current` 是連結，`readlink -f` 的結果是 `/home/lupin/oday-plus-supervisor-runtime-374675f0725a`，也就是現役目錄（2026-12-24T23:58:50Z 查核）。它不是另一個執行目錄，所以不計入 73 個。

## 如何確認沒有其他輪替

`ai_status.py` 輪替後會留下最後 1000 筆，所以下一份封存的開頭應與前一份的結尾逐位元組相同。`common.py` 則會移走整個檔案，這個銜接就會斷。

54 份封存加上現用記錄共有 54 個銜接點，53 個相同，1 個不同（即結論第 5 項）。第一份封存從版本庫內建的 2026-06-27 種子事件開始。

### 缺少的 51 小時

- 期間 Supervisor 有在執行：`supervisor-watchdog-restart-20260827T*.log` 與 `20260828T*.log` 都有心跳。
- 分支 `57da84e8c097`、`9840082623c7`、`dae3b0cc7dd8` 沒有任何事件，目錄也已不在，可能就在這段期間使用，但未能證實。
- `a31301a59f75` 目錄仍在，其中沒有封存，本地記錄也只有內建的 7 筆。
- 看板目錄的 git reflog 已查不到當時的操作，所以不推定原因。
- `common.py` 整檔移走會造成同樣的無重疊斷點。上述三個目錄都已不在，因此不能排除，也不能證實。
- 至少涉及 41 張卡（輸出 F），其中沒有任何一張在現行看板上。

以下只是線索，不足以判定原因：

- 看板版本庫有分支 `rescue/canonical-dev-pre-recovery-20260828T0428Z`，指向 `7c96d2fe1a82`。名稱顯示看板目錄當時可能做過復原，時間落在缺口內。
- 缺口後最早帶有執行目錄 `log_path` 的事件（2026-08-29T16:28:45Z 起，輸出 B）指向 `/tmp/odayplus-canonical-origin-dev-20260828T0428Z`，時間標記與上述分支相同。該目錄已不在。
- 前次獨審 Claude2 另查過各 ref、reflog、stash 內的 `ai-activity-log.jsonl` 與 docs-site 鏡像：4 個大型 blob 都只涵蓋 2026-12-10 至 12-12，沒有缺口內容。這項是審查者的結果，本卡未重跑。

## 看板實際讀取什麼

現役版本與 #1950 候選 `b6e73e1c7c1d173d9845824f9be7aa177874c380` 的讀取點一一對應，全部只讀現用記錄：

| 用途 | 現役 `374675f0` | 候選 `b6e73e1c` | 讀取範圍 |
|---|---|---|---|
| 任務簡報的近期事件 | `.orchestrator/common.py:1697` | `.orchestrator/common.py:1707` | 現用記錄，從檔尾往回最多 16 MiB |
| `load_logs` 本體 | `scripts/ai_status.py:1386` | `scripts/ai_status.py:2968` | 現用記錄全檔 |
| 產生 `current-work.md` | `scripts/ai_status.py:6384` | `scripts/ai_status.py:8006` | 經 `load_logs` |
| 移除證據基準的稽核 | `scripts/ai_status.py:7022` | `scripts/ai_status.py:8761` | 經 `load_logs(strict=True)` |
| 改派時判斷舊交接 | `scripts/ai_status.py:8234` | `scripts/ai_status.py:9996` | 經 `load_logs` |
| 網頁鏡像 | `scripts/ai_status.py:6353` | `scripts/ai_status.py:7975` | 現用記錄，只取檔尾 |

候選中提到封存的程式只負責寫入：

- `.orchestrator/common.py:1362-1376`：寫到執行目錄的 `activity-log-archive`
- `scripts/ai_status.py:3713-3730`：寫到看板根目錄的 `archive/logs`
- `scripts/orchestrator/rollout_supervisor_runtime.py`：沒有任何活動記錄或封存的讀寫，換版時也不交接封存

候選的 `load_logs`、`maybe_rotate_activity_log`、`append_log` 與現役版本逐字相同；`common.py` 只多了停用設定鍵的處理。#1950 較早的提交曾有讀取舊封存的程式，已由 `a8fbe967e3` 移除，不在候選內。

候選仍保留 `common.py` 的 50 MiB 輪替，寫入位置也未改。目前 5 MiB 的輪替會先發生；若日後不再如此，封存仍可能留在執行目錄。

### 候選版本查核

```bash
C=b6e73e1c7c1d173d9845824f9be7aa177874c380
B=374675f0725af8f1dbdddc30cdeadb8b2ad448c0
P='gzip|\.gz|\.rotating|activity-log-archive|ACTIVITY_LOG_ARCHIVE_SUBDIR|archive" / "logs"|"activity_log"|LOG_FILE|load_logs\('
for f in .orchestrator/common.py scripts/ai_status.py scripts/orchestrator/rollout_supervisor_runtime.py; do
  echo "== $f 命中 $(git show $C:$f | grep -cE "$P")"; git show $C:$f | grep -nE "$P"
done
echo "== 候選相對現役版本新增的非測試程式行"
git diff $(git merge-base $B $C) $C -- .orchestrator scripts ':!*test_*' | grep -E '^\+' | grep -cE "$P"
echo "== 全部非測試 Python/Shell 中的封存用語"
git grep -nE 'gzip\.|activity-log-archive|archive" / "logs"|jsonl\.gz|\.rotating' $C -- .orchestrator scripts delivery_toolchain ':!*test_*' | cut -d: -f2-
```

```text
== .orchestrator/common.py 命中 10
4:import gzip
1343:ACTIVITY_LOG_ARCHIVE_SUBDIR = Path(".orchestrator") / "logs" / "activity-log-archive"
1362:    archive_dir = ROOT / ACTIVITY_LOG_ARCHIVE_SUBDIR
1365:    archive_path = archive_dir / f"{log_path.stem}-{stamp}.jsonl.gz"
1368:        archive_path = archive_dir / f"{log_path.stem}-{stamp}-{counter}.jsonl.gz"
1370:    rotating_path = log_path.with_suffix(log_path.suffix + ".rotating")
1376:        with rotating_path.open("rb") as src, gzip.open(archive_path, "wb") as dst:
1391:    log_path = config_path(config, "activity_log")
1615:    for key in ("status_file", "current_work", "activity_log", "dashboard"):
1707:        path = config_path(config, "activity_log")
== scripts/ai_status.py 命中 18
5:import gzip
115:LOG_FILE = STATUS_ROOT / "ai-activity-log.jsonl"
2960:def load_logs(*, strict: bool = False) -> list[dict[str, Any]]:
2961:    if not LOG_FILE.exists():
2968:        raw_lines = LOG_FILE.read_text(encoding="utf-8").splitlines()
3027:                "activity_log": str(LOG_FILE),
3698:    Returns the gzipped archive path on rotation, None when no rotation happened.
3702:    log_path = path if path is not None else LOG_FILE
3713:    archive_dir = log_path.parent / "archive" / "logs"
3719:    archive_path = archive_dir / f"{log_path.name}-{timestamp}.gz"
3730:        with gzip.open(archive_path, "wb") as dst:
3745:    with LOG_FILE.open("a", encoding="utf-8") as handle:
7959:        LOG_FILE,
7975:        if source == LOG_FILE:
8006:    logs = load_logs()
8761:        log_entries = load_logs(strict=True)
9996:            logs = load_logs()
13597:        ("canonical log", LOG_FILE),
== scripts/orchestrator/rollout_supervisor_runtime.py 命中 0
== 候選相對現役版本新增的非測試程式行
0
== 全部非測試 Python/Shell 中的封存用語
.orchestrator/common.py:1343:ACTIVITY_LOG_ARCHIVE_SUBDIR = Path(".orchestrator") / "logs" / "activity-log-archive"
.orchestrator/common.py:1365:    archive_path = archive_dir / f"{log_path.stem}-{stamp}.jsonl.gz"
.orchestrator/common.py:1368:        archive_path = archive_dir / f"{log_path.stem}-{stamp}-{counter}.jsonl.gz"
.orchestrator/common.py:1370:    rotating_path = log_path.with_suffix(log_path.suffix + ".rotating")
.orchestrator/common.py:1376:        with rotating_path.open("rb") as src, gzip.open(archive_path, "wb") as dst:
scripts/ai_status.py:3713:    archive_dir = log_path.parent / "archive" / "logs"
scripts/ai_status.py:3730:        with gzip.open(archive_path, "wb") as dst:
```

### 看板未結交接所需的事件

改派時會用現用記錄證明未結的交接。查核時看板有 12 張卡、3 筆未結交接，所需事件都在現用記錄內。這是當時的狀態，重跑時卡號會不同。執行方式：`python3 -I handoff.py /home/lupin/odayplus`。

```python
import json, sys
B = sys.argv[1]
d = json.load(open(f"{B}/ai-status.json"))
rows = [json.loads(l) for l in open(f"{B}/ai-activity-log.jsonl")]
seen = {(e.get("task_id"), e.get("ts")) for e in rows}
opened = [h for h in d.get("handoffs", []) if h.get("status") != "done"]
print("看板卡片", len(d["tasks"]), "未結交接", len(opened), "現用記錄最早", rows[0]["ts"])
for h in opened: print(h["task_id"], h["created_at"], "事件在現用記錄:", (h["task_id"], h["created_at"]) in seen)
```

```text
看板卡片 12 未結交接 3 現用記錄最早 2026-12-24T18:56:02Z
DEV-FIX-12E2AFB1B00D44E3 2026-12-24T22:39:24Z 事件在現用記錄: True
ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-9 2026-12-24T23:35:12Z 事件在現用記錄: True
ODP-INTAKE-MIGRATION-CUTOVER-RETIRE-261221-DEV-7 2026-12-24T23:38:33Z 事件在現用記錄: True
```

現用記錄最早一筆是 2026-12-24T18:56:02Z。那 16 筆最晚是 2026-11-23，就算當時寫進共用記錄，現在也已輪替出去，兩個版本同樣讀不到。

## 只在舊目錄的 16 筆事件

| 目錄 | 筆數 | 時間 | 卡號 | 卡片現況 |
|---|---|---|---|---|
| `ba58ed672396` | 1 | 2026-09-06T03:34:30Z | `ODP-DRIFT-DEP-REMOVE-002` | 已封存，done |
| `19167c10b8c6` | 11 | 2026-09-07T13:14:12Z 至 14:57:54Z | `ODP-X-003`、`ODP-X-011` 至 `ODP-X-014`；另 1 筆無卡號 | 看板與卡片封存皆無 |
| `b66d18130f3b` | 1 | 2026-09-13T00:06:13Z | `ODP-STAGING-SQL-BINDING-REMEDIATION-001` | 已封存，done |
| `6140d0ef633c` | 1 | 2026-10-02T17:10:59Z | 無 | 不適用 |
| `c0c8c8226aca` | 1 | 2026-10-20T13:10:59Z | `ODP-INTAKE-MIGRATION-CONNECTION-CLEANUP-261020` | 已封存，done |
| `0dd5a3b43d44` | 1 | 2026-11-23T05:46:47Z | `ODP-STAGING-RECOVERY-NOCLOBBER-261123` | 已封存，done |

`ODP-X-*` 卡號出現在該版本的 `.orchestrator/test_role_provider_policy.py`，研判是測試寫入的假卡。檔案雜湊見輸出 E。

## 執行目錄的來源

沒有單一的換版清單，因此合併兩種紀錄，並未掃描紀錄以外的目錄：

- `runtime-live-*` 分支：由 `rollout_supervisor_runtime.py` 建立，共 69 個
- 共用記錄內事件的 `log_path`：當時實際執行的 `ROOT`

合計 73 個：71 個版本目錄、看板根目錄，以及一個 `/tmp` 下的暫時目錄。

## 限制

- 已不存在的 29 個目錄無法證明沒有本地事件。銜接檢查只能證明共用記錄在缺口以外沒有被整檔移走。
- `ai_status.py` 輪替時先讀整檔再改寫，兩步之間由其他程序寫入的事件可能遺失，本盤點無法偵測。
- 分支建立時間顯示 `-` 者，是 reflog 查不到紀錄。
- `4b1dce35bb42` 與 `0a8befbfc0a2` 的分支後來移到其他提交，因此版本欄與目錄名不同；輸出 C 兩個版本都有核對。
- 輸出 F 的卡號取自卡片封存時間戳與 Supervisor 執行記錄，只是下限。

## 重跑方式

連結與線索的查核指令（不在下方程式內）：

```bash
readlink -f /home/lupin/oday-plus-supervisor-runtime-current
git -C /home/lupin/odayplus rev-parse rescue/canonical-dev-pre-recovery-20260828T0428Z
stat /tmp/odayplus-canonical-origin-dev-20260828T0428Z   # 不存在
```

將下方程式存成 `inventory.py`，在新的空白目錄解壓。程式不寫入看板或執行目錄。

```bash
T=$(mktemp -d)
python3 -I inventory.py /home/lupin/odayplus "$T"
rm -rf "$T"
```

現用記錄會持續增加，所以它的筆數與雜湊每次不同；程式只核對盤點開始時既有的位元組。之後若再換版或輪替，目錄數與封存份數也會增加。

程式 SHA-256：`bc621f9d4d680317ca59564a37b04bec9e38ad9f6335d68862225cc5e0c808cd`

```python
"""唯讀盤點 Supervisor 活動記錄封存。用法: python3 -I inventory.py <共用看板根目錄> <新的空白目錄>"""
import collections, glob, gzip, hashlib, json, os, re, shutil, stat, subprocess, sys
from datetime import datetime, timezone

BOARD, TMP = sys.argv[1], sys.argv[2]
PARENT = os.path.dirname(BOARD)
SUB = ".orchestrator/logs/activity-log-archive"
assert not os.listdir(TMP), "暫存目錄必須是空的"
now = lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def git(*a):
    r = subprocess.run(["git", "--no-optional-locks", "-C", BOARD, *a], capture_output=True)
    return r.stdout if r.returncode == 0 else None

def sha(path, limit=None):
    h, left = hashlib.sha256(), limit
    with open(path, "rb") as f:
        while left is None or left:
            b = f.read(1 << 20 if left is None else min(left, 1 << 20))
            if not b: break
            h.update(b); left = None if left is None else left - len(b)
    return h.hexdigest()

def kind(path):
    try: st = os.lstat(path)
    except FileNotFoundError: return "不存在"
    except OSError as e: return f"未知({e.strerror})"
    if stat.S_ISLNK(st.st_mode): return f"連結->{os.readlink(path)} => {os.path.realpath(path)}"
    return "實體目錄" if stat.S_ISDIR(st.st_mode) else f"檔案 {st.st_size}"

def hits(root, subs):
    """不跟隨連結，實際列出子樹內的封存、輪替殘檔與連結；讀取失敗要回報。"""
    out, errs, seen = [], [], 0
    for s in subs:
        base = os.path.join(root, s)
        if not os.path.lexists(base): continue
        for d, ds, fs in os.walk(base, onerror=lambda e: errs.append(str(e.filename))):
            for n in ds + fs:
                seen += 1
                p = os.path.join(d, n)
                if os.path.islink(p) or n.endswith((".gz", ".rotating")) or "activity-log" in n:
                    out.append(os.path.relpath(p, root) + " " + kind(p))
    return out, errs, seen

print("## start", now(), "script_sha256", sha(sys.argv[0]), "python", sys.version.split()[0])

# 1. 共用看板封存：雜湊、筆數、時間範圍；解壓到新的空白目錄
paths = sorted(glob.glob(f"{BOARD}/archive/logs/ai-activity-log.jsonl-*.gz"))
live = f"{BOARD}/ai-activity-log.jsonl"
live_size = os.stat(live).st_size
before = {p: sha(p) for p in paths}
live_before = sha(live, live_size)
roots, first, last, breaks, stamps = collections.Counter(), {}, {}, [], set()
prev, union, tasks = None, set(), set()
print("\n## A 共用看板記錄 (檔名|gz大小|gz sha256|解壓大小|解壓 sha256|筆數|無法解析|最早|最晚|與前一份尾端1000筆相同)")
for p in paths + [live]:
    raw = os.path.join(TMP, os.path.basename(p) + ".raw")
    if p == live:
        with open(p, "rb") as s, open(raw, "wb") as d: d.write(s.read(live_size))
    else:
        with gzip.open(p, "rb") as s, open(raw, "wb") as d: shutil.copyfileobj(s, d)
    lines = open(raw, "rb").read().splitlines()
    bad, ts = 0, []
    for l in lines:
        union.add(hashlib.sha256(l).digest())
        try: e = json.loads(l)
        except ValueError: bad += 1; continue
        if e.get("ts"): ts.append(e["ts"]); stamps.add(e["ts"])
        if e.get("task_id"): tasks.add(e["task_id"])
        lp = str(e.get("log_path") or "")
        if "/.orchestrator/logs/" in lp:
            r = lp.split("/.orchestrator/logs/")[0]; roots[r] += 1
            first[r] = min(first.get(r, e["ts"]), e["ts"]); last[r] = max(last.get(r, e["ts"]), e["ts"])
    same = "第一份" if prev is None else str(lines[:1000] == prev[-1000:] and len(prev) >= 1000)
    print("|".join(map(str, [os.path.basename(p), "-" if p == live else os.stat(p).st_size,
        live_before if p == live else before[p], os.stat(raw).st_size, sha(raw), len(lines), bad, min(ts), max(ts), same])))
    if same == "False": breaks.append((json.loads(prev[-1])["ts"], json.loads(lines[0])["ts"]))
    prev = lines
print("去重後筆數", len(union), "卡號數", len(tasks))
P = lambda t: datetime.fromisoformat(t.replace("Z", "+00:00"))
sl = sorted(t for t in stamps if t > "2026-08-20")
print("前後兩份不銜接的區間", breaks)
print("2026-08-20 起間隔超過 60 分鐘", [(a, b, round((P(b) - P(a)).total_seconds() / 60)) for a, b in zip(sl, sl[1:]) if (P(b) - P(a)).total_seconds() > 3600])

# 2. 由換版紀錄取得執行目錄：runtime-live-* 分支(換版工具建立) 與事件的 log_path(實際執行 ROOT)
refs = {}
for l in git("for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads/runtime-live-*").decode().split("\n"):
    if l:
        n, full = l.split(); refs[f"{PARENT}/oday-plus-supervisor-runtime-{n[len('runtime-live-'):]}"] = full
def created(r):
    b = git("reflog", "show", "--date=iso-strict-local", "--format=%gd", f"runtime-live-{r[-12:]}") if r in refs else None
    m = re.findall(r"@\{(.+?)\}", (b or b"").decode()); return m[-1] if m else "-"
def const(sha_, f, pats):
    t = (git("show", f"{sha_}:{f}") or b"").decode()
    return [(m.group(1) if (m := re.search(q, t, re.M)) else "無") for q in pats]
extra = {}
allroots = sorted(set(refs) | set(roots), key=lambda r: first.get(r) or created(r))
print("\n## B 執行目錄 (路徑|版本|紀錄來源|分支建立|事件數|首筆|末筆|目錄|實際 ROOT|封存目錄|命中|列出項目數|讀取失敗|本地活動記錄: 筆數/內建檔以外/其中看板沒有)")
for r in allroots:
    m = re.search(r"-([0-9a-f]{12})$", r)
    full = refs.get(r) or ((git("rev-parse", m.group(1) + "^{commit}") or b"?").decode().strip() if m else None)
    k = kind(r); src = "+".join([x for x, y in (("分支", r in refs), ("事件", r in roots)) if y])
    real = found = local = "-"; errs, seen = [], 0
    if k == "實體目錄":
        real = os.path.dirname(os.path.dirname(os.path.realpath(f"{r}/.orchestrator/common.py")))
        found, errs, seen = hits(r, [".orchestrator/logs", "archive"] if r == BOARD else [".orchestrator", "archive"])
        found += [n for n in sorted(os.listdir(r)) if n.endswith((".rotating", ".jsonl.gz"))]
        if r == BOARD: found = [x for x in found if not x.startswith("archive/logs/ai-activity-log.jsonl-")]
        if r != BOARD:
            head = subprocess.run(["git", "--no-optional-locks", "-C", r, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
            if head != full: full = f"{full}(HEAD={head})"
            blob = git("show", f"{head}:ai-activity-log.jsonl")
            try: ll = open(f"{r}/ai-activity-log.jsonl", "rb").read().splitlines()
            except OSError as e: local = f"未知({e.strerror})"
            else:
                add = [l for l in ll if l not in set((blob or b"").splitlines())]
                miss = [json.loads(l) for l in add if hashlib.sha256(l).digest() not in union]
                local = f"{len(ll)}/{len(add)}/{len(miss)}"
                if miss: extra[r] = (sha(f"{r}/ai-activity-log.jsonl"), miss)
    print("|".join(map(str, [r, full or "-", src, created(r), roots[r], first.get(r, "-"), last.get(r, "-"), k,
        "同路徑" if real == r else real, kind(f"{r}/{SUB}") if k == "實體目錄" else "未知", found or "無" if k == "實體目錄" else "未知", seen, errs or "無", local])))

# 3. 各版本的輪替程式
print("\n## C 輪替程式依版本分組 (common 目錄|common 門檻|common ROOT|ai_status 門檻|ai_status 保留筆數|ai_status 目錄|版本數|版本)")
groups = collections.defaultdict(list)
for r in allroots:
    m = re.search(r"-([0-9a-f]{12})$", r)
    if not m: continue
    for v in {m.group(1), refs.get(r, m.group(1))[:12]}: groups[tuple(const(v, ".orchestrator/common.py", [r"^ACTIVITY_LOG_ARCHIVE_SUBDIR = (.+)$", r"^ACTIVITY_LOG_ROTATE_BYTES_DEFAULT = (.+?)(?:\s+#.*)?$", r"^\s+archive_dir = (.+)$"])
        + const(v, "scripts/ai_status.py", [r"^LOG_ROTATE_MAX_BYTES = (.+)$", r"^LOG_ROTATE_KEEP_LINES = (.+)$", r"^\s+archive_dir = (log_path.+)$"]))].append(v)
for g, v in groups.items(): print("|".join(g), len(dict.fromkeys(v)), ",".join(dict.fromkeys(v)), sep="|")
cfg = sorted(glob.glob(f"{BOARD}/.orchestrator/config*.json*"))
print("設定檔", len(cfg), "份，含 activity_log_rotate_bytes 者", sum(b"activity_log_rotate_bytes" in open(c, "rb").read() for c in cfg))

# 4. 看板沒有的事件，以及它們的卡片現況
board = {t["id"]: t.get("status") for t in json.load(open(f"{BOARD}/ai-status.json"))["tasks"]}
def card(i):
    if i in board: return f"看板中:{board[i]}"
    try: d = json.load(open(f"{BOARD}/ai-task-archive/tasks/{i}.json"))
    except FileNotFoundError: return "看板與卡片封存皆無"
    return "已封存:" + str((d.get("task") or d).get("status"))
print("\n## E 只存在舊目錄本地活動記錄的事件 (目錄|檔案 sha256|時間|類型|卡號|卡片現況)")
for r, (h, ev) in extra.items():
    for e in ev: print(r[-12:], h, e.get("ts"), e.get("type"), e.get("task_id") or "-", card(e["task_id"]) if e.get("task_id") else "-", sep="|")
print("\n## F 不銜接區間的受影響卡號 (來源: 卡片封存時間戳、supervisor 執行記錄的 active workers；僅為下限)")
for a, b in breaks:
    ids = collections.defaultdict(set)
    inside = lambda text: any(a < t < b for t in re.findall(r"20\d\d-\d\d-\d\dT\d\d:\d\d:\d\dZ", text))
    for p in glob.glob(f"{BOARD}/ai-task-archive/tasks/*.json"):
        if inside(open(p).read()): ids[os.path.basename(p)[:-5]].add("卡片封存")
    for t in json.load(open(f"{BOARD}/ai-status.json"))["tasks"]:
        if inside(json.dumps(t)): ids[t["id"]].add("看板")
    for p in glob.glob(f"{BOARD}/.orchestrator/logs/supervisor-watchdog-restart-*.log"):
        cur = ""
        for l in open(p, errors="replace"):
            m = re.search(r"utc=(\S+?Z)", l); cur = m.group(1) if m else cur
            if "active workers:" in l and a < cur < b:
                for i in re.findall(r":([A-Z][A-Z0-9-]+)\(", l): ids[i].add("執行記錄")
    print(a, b, len(ids), "張")
    for i in sorted(ids): print(i, "+".join(sorted(ids[i])), card(i), sep="|")

# 5. 原檔不變
print("\n## D 盤點後")
print("gz 雜湊不變", all(sha(p) == before[p] for p in paths), len(paths), "份")
print("舊目錄本地記錄雜湊不變", all(sha(f"{r}/ai-activity-log.jsonl") == h for r, (h, _) in extra.items()), len(extra), "份")
print("現用記錄前", live_size, "位元組不變", sha(live, live_size) == live_before)
print("新增 gz", sorted(set(glob.glob(f"{BOARD}/archive/logs/ai-activity-log.jsonl-*.gz")) - set(paths)) or "無")
print("## end", now())
```

## 完整輸出

```text
## start 2026-12-24T23:57:00Z script_sha256 bc621f9d4d680317ca59564a37b04bec9e38ad9f6335d68862225cc5e0c808cd python 3.12.3

## A 共用看板記錄 (檔名|gz大小|gz sha256|解壓大小|解壓 sha256|筆數|無法解析|最早|最晚|與前一份尾端1000筆相同)
ai-activity-log.jsonl-2026-08-20T2048Z.gz|404399|f0431c32604a4c1a6b5a46ab596b42374153714e0c3bf76795fc83dce8fd8786|5259052|cb555a2201302dd60ee4f349426537562129631bbd893de7a18b1695f1759108|10027|0|2026-06-27T05:29:06Z|2026-08-20T20:48:14Z|第一份
ai-activity-log.jsonl-2026-08-22T0402Z.gz|550476|42f54db8b30d05015be4c9c5cb02207f71209cf7dbd6655851878e79f4d35213|5247899|21d00647a0dda19e7436db849306a92f8245db27251a2b45d52aea2a252f448c|7789|0|2026-08-20T14:10:24Z|2026-08-22T04:02:43Z|True
ai-activity-log.jsonl-2026-08-24T0417Z.gz|484812|7c6e1f0ff9814524ad03544d031b49e1d4fa189b3387456ed1ceb705c1cfd9ab|5244278|a2afcfa7d5e438d5c6030c3706d3e985f15c672524cf78f0b5a4643edbcc2550|7379|0|2026-08-21T20:01:01Z|2026-08-24T04:17:11Z|True
ai-activity-log.jsonl-2026-08-27T0154Z.gz|379150|02e5c1e67423198b907535c2caf14ed34025742eeba2c81691f99145e055c64e|5251125|612ed24aba6da62f09357ccd2de1be20c1c765f7b045bb5653cfacc22cd18757|7956|0|2026-08-23T19:41:01Z|2026-08-27T01:54:02Z|True
ai-activity-log.jsonl-2026-09-01T0752Z.gz|347866|cf7d1528673b34e1735cae359f91c877bdf801a7c8c809283733327f6dfdecb7|5248451|7df0a06a2572032a4943e42252cb35c748938cf9d59e539514ec245ade92cca2|9547|0|2026-08-29T04:43:02Z|2026-09-01T07:52:26Z|False
ai-activity-log.jsonl-2026-09-03T0233Z.gz|508005|dc985bca947bb4c58579294d9c711311776585145c95569daba1a4c11f5069bb|5364636|7604065e7164598cc9adb24802a5046e78ee559bb88ded06ac663abe3512abe2|8788|0|2026-09-01T02:42:18Z|2026-09-03T02:33:01Z|True
ai-activity-log.jsonl-2026-09-04T0655Z.gz|510053|fe5fedbf4fa5e76c1ed5d0006517651c8be249d5b783edda1210aebec01a5720|5248762|5026ba8f68ca313d75d39bae0f582d358771ccdb673ccfb50dfb8be3e8388cba|8141|0|2026-09-02T17:25:20Z|2026-09-04T06:55:02Z|True
ai-activity-log.jsonl-2026-09-06T0301Z.gz|544492|2f6e07c71af917d782b206d218eeac28c55ecd3001ca050c002d554e72d57a6c|5245050|82f30569ff9aab158933ada16316fb4fe284f4180562b03367b3af12686cf4ec|8587|0|2026-09-04T03:42:29Z|2026-09-06T03:01:01Z|True
ai-activity-log.jsonl-2026-09-06T1514Z.gz|314198|8dfa261bca8270d87a1781997aeb33ca095ec8f25a57af859f31d6cf5e171bd7|5294842|21e9a12e60f1a476f0052921bdb239a6e8dae754108feba82b821e4120fde533|5019|0|2026-09-05T21:36:18Z|2026-09-06T15:13:02Z|True
ai-activity-log.jsonl-2026-09-07T1317Z.gz|247317|bc7a9dc63e65e3322e51a8e9e4501ad3eb75ec9b6957c6ee75e899beff1f5163|5320010|2917f238d2cf0f5180aa8857630546dc0a2076f59528ebdc75a16040d5fb9954|4666|0|2026-09-06T11:01:40Z|2026-09-07T13:17:35Z|True
ai-activity-log.jsonl-2026-09-10T1610Z.gz|585893|8be952a8644a846bb0e7db1a519a7faad9386cb35859529db855df198aeb6f50|5243923|845428d065d38a22823acb0ce4de1ba26d9a8cd15a15f473846eb7b5e780cfb2|6565|0|2026-09-07T02:45:15Z|2026-09-10T16:10:21Z|True
ai-activity-log.jsonl-2026-09-12T1626Z.gz|652559|51e14d0848880a08af8791d759dbe1d1941990f412793883db14b812c41be5fb|5252357|79cce349119ee733cedb6a0debb6a4bdf48525365dfe3ee322b2c93202b28b8a|5549|0|2026-09-09T20:36:44Z|2026-09-12T16:26:47Z|True
ai-activity-log.jsonl-2026-09-15T0330Z.gz|619561|6baaeb6b69f6636361f3771964a08a32cf25a0965fd3ec642398f97c302db3f0|5243131|61e74087c44adce930d6c2b827a6ff743a9a68f48a7f59702be080d242fae0e5|6326|0|2026-09-12T09:02:30Z|2026-09-15T03:30:17Z|True
ai-activity-log.jsonl-2026-09-18T0053Z.gz|528283|996fcc56398f76d57260ff337a8a02184789c1d4059366d7100593b6287d19a6|5244959|1b325fe64d70181528ec4a70ed9054790e5e44bf8ec576912953e3c30d539a33|7858|0|2026-09-14T19:49:02Z|2026-09-18T00:53:01Z|True
ai-activity-log.jsonl-2026-09-20T1334Z.gz|442232|78e1698fd913289da09173b647654bf13131aedec016b75f8b19bb9ef1cd2723|5311696|f57618ae5cffc18268e6b3cf89c26183655500ddda809a20d7000f0fc37a1f59|7538|0|2026-09-17T09:52:01Z|2026-09-20T13:34:32Z|True
ai-activity-log.jsonl-2026-09-23T0354Z.gz|552128|6bae3b6fe3a2230703138dad12247ee534d8bbd642389a950162db07288deea1|5254260|04fbc756babc2caf55ff852f5da112ea2a5d5a2febc282e1ebeacc75a18bc973|7664|0|2026-09-20T05:41:52Z|2026-09-23T03:54:32Z|True
ai-activity-log.jsonl-2026-09-25T0542Z.gz|378208|cb0508a9c62a64962a714820098a327d1f0ad5bf29d967e1738aef21707f7392|5244320|dfaf03e9d8695480fc292f18f03f9ea698fcfaebf1c6401a36a77f49e12c318f|7245|0|2026-09-22T19:10:02Z|2026-09-25T05:42:01Z|True
ai-activity-log.jsonl-2026-09-27T0434Z.gz|252311|37e0c68a555418121cb25eda8d67bbf91c195d1da28109bbc9f24cc057099035|5332214|c2049935c0fb46f77bda271d9e2b76d94c236d0cd60490cc92282bbed7bd90e4|6627|0|2026-09-24T23:20:02Z|2026-09-27T04:34:01Z|True
ai-activity-log.jsonl-2026-09-30T2319Z.gz|411581|6e15bda39e3fa44ac6a99ee701fa732d98787337ce6b5c81db81957f45b993b8|5423025|3748ad5d8420db360c7917416ae85a6bf0c36e139ab48b3168af3e7b55e60ff4|8439|0|2026-09-26T18:21:14Z|2026-09-30T23:19:01Z|True
ai-activity-log.jsonl-2026-10-03T2351Z.gz|504662|f3d33f304bf3af40f66538144341cc24fee34ff562308f0273fcbb5b4047d264|5309896|d622322cc3b23a7290b19773516f96105a883d23793fb36ad63c1c40fb9b21d8|8220|0|2026-09-30T07:14:05Z|2026-10-03T23:51:02Z|True
ai-activity-log.jsonl-2026-10-08T0201Z.gz|446557|83c71e86db7a647f5f5ddf5aec943de2424f7cda8ad35c6c89be437aeeb1239c|5266088|4a9c89697c27e61aa737c5e275f5b6b399bc54b95baef8258e79002348671015|8691|0|2026-10-03T13:32:36Z|2026-10-08T02:01:01Z|True
ai-activity-log.jsonl-2026-10-10T2251Z.gz|561384|a99c556c4620e0624fb5f679d48c477fbf7c5c08c6228cdf1fcea6d412817b24|5334869|0738ce5597299f73eff55a95ecb112cc4c3e48ed0b59018f84a80c5250138f52|8193|0|2026-10-07T13:04:17Z|2026-10-10T22:51:01Z|True
ai-activity-log.jsonl-2026-10-15T0505Z.gz|444816|63857733831d7ec80fdc0769a6d4b5b950d32c6ed0c6002b50fa71c5a649c87c|5244758|fa6ef8fa795f536996d60cfe3f430e57b1b7765c74c3c4f05961e15aeaea6d49|8426|0|2026-10-10T12:12:02Z|2026-10-15T05:04:02Z|True
ai-activity-log.jsonl-2026-10-18T1818Z.gz|501896|e053347446a5a75c21a67e4f0c774caa8fae73f3e5203d61d1237ba8a45fe943|5249507|b0c9181fe9ee860fced17d1f1f7507e0f7a7e96ef3417ba972adca758bfd8dc1|8187|0|2026-10-14T15:41:01Z|2026-10-18T18:18:01Z|True
ai-activity-log.jsonl-2026-10-21T0348Z.gz|554234|ab591c1fb06d2caed181d7fcc84f835b3d6e898138cf2344f8a524f049c2f7b4|5244233|7264cc6f69cc7898645c72b5b51182b165d715fbb85a95d095db494fb05df893|8825|0|2026-10-18T14:55:02Z|2026-10-21T03:48:01Z|True
ai-activity-log.jsonl-2026-10-23T1855Z.gz|552747|8a7540786cb7342d89fc31c6af7b04efa427ba48046f5e4287bdd9f667e33a7c|5245941|bb7b529eb33576ed5e6228a24d266ec48ba0fc0e309a1d70767057c0e6c9fcb8|8577|0|2026-10-20T15:48:01Z|2026-10-23T18:55:39Z|True
ai-activity-log.jsonl-2026-10-25T2035Z.gz|633290|9f70acf50df59a2f486b0ef9968f86d90bab1a5e2eda12371b95742867931cc6|5246675|1f30b545ffd200ba830ee38327338db1e514c7577167c29de3dfc193a835832a|8460|0|2026-10-23T13:30:02Z|2026-10-25T20:35:02Z|True
ai-activity-log.jsonl-2026-10-29T0109Z.gz|686265|bb45e0b839867853ed1ded0464e398e042f9cedc4102c72de0dbdd0386ad23a2|5699949|8c98119596d9572f91fe880b56be45eb281e16619f492f25c3eccae04b5f778e|8228|0|2026-10-25T12:10:02Z|2026-10-29T01:09:01Z|True
ai-activity-log.jsonl-2026-10-31T2329Z.gz|724412|ea5233bd6420e3b60837a21c2505bd40ab8317434da57705c3275fb9e21a14f1|6538084|2f59da13d88f0111dbe18801ec0604ed3cf28fdbc1bd62ba149d0367dee0aef1|14611|0|2026-10-28T09:56:07Z|2026-10-31T23:29:03Z|True
ai-activity-log.jsonl-2026-11-05T1648Z.gz|513967|d8d0036d268931196b8be20564c20d0c08a124bdc72df4beeb67d8c20b7f82f7|6618861|b9dac706f924f946f96321870aac6f46bb13a26da9c76b43e0c40100b91da14a|15118|0|2026-10-31T19:54:38Z|2026-11-05T16:48:37Z|True
ai-activity-log.jsonl-2026-11-07T1431Z.gz|1006305|7adc6680f9210ce156781868fb4a08677b1a219df3f6e1fb6a42907fc360cf35|5304458|b683ac555b48fc1977899a8361fea4b5148138e1ecf864846380f8c169733391|5569|0|2026-11-05T01:51:01Z|2026-11-07T14:31:02Z|True
ai-activity-log.jsonl-2026-11-10T1158Z.gz|779127|ac5f3e8c074f33997424993130e31dfcb62db107f0fef07e018e3f83b7eca300|6273650|0655a2670ba61eed752376a6823d39c9161148c376c09302e3ba51c50111d8cd|7219|0|2026-11-07T07:35:07Z|2026-11-10T11:58:02Z|True
ai-activity-log.jsonl-2026-11-12T2315Z.gz|561621|5a258ea34d473571465aeb3d368f9c4f4ac6f9fbbf1c6e1efb97d0cc49cbfd36|5270303|f38d58b18b9bf5bd3e8a6d8f5baf060a4fc13ed68073ab137072627c3a7a0244|7459|0|2026-11-10T06:18:46Z|2026-11-12T23:15:02Z|True
ai-activity-log.jsonl-2026-11-15T1728Z.gz|682430|6b7442b24dd9f05c624c341a42562c183dde09013ea05e25044a5f4d0d59baf6|5245156|3f3adbb950667df6047b6289570d47423c585c4617b102b890ec086e6a9cbb37|7375|0|2026-11-12T12:59:27Z|2026-11-15T17:28:29Z|True
ai-activity-log.jsonl-2026-11-19T0022Z.gz|323390|608fc827feb8002b17928af11a33ab3d36d4445fc0705ea316e0ff9cfe177a16|5353040|a367b10c313bddd8b929fb41d27b5d3879644ebdd5863022cb341d2f3f7aa0a7|8290|0|2026-11-15T03:42:02Z|2026-11-19T00:22:02Z|True
ai-activity-log.jsonl-2026-11-23T0006Z.gz|333437|3629f73013b8598909067565abff46271e554868b0c57addae802b41c53f6915|5246370|2b21207309847a4c604c1a7aecf21cfc08cefc0377c98c11c940e4b5e6670bfb|9151|0|2026-11-18T09:34:02Z|2026-11-23T00:06:02Z|True
ai-activity-log.jsonl-2026-11-23T2347Z.gz|314400|31c784358b295dd7b74aa1ea950bac4d7918bcf175258476061b71a3a0ca9d9c|5247305|d745f2057c31da99324e6593862726da41baa80ab7639205c990d34f3583b131|6540|0|2026-11-22T17:15:02Z|2026-11-23T23:47:10Z|True
ai-activity-log.jsonl-2026-11-26T0112Z.gz|291145|9104d6bd9fe5402bd6eeabb1ebdb3be560f560d6132824b6135898ae60c1dbe9|5429204|f826e5ead55fd792fe2ebbf9aa47c518fcc682361ccc28fdf8ea6e1b87e795a4|6880|0|2026-11-23T19:38:14Z|2026-11-26T01:12:01Z|True
ai-activity-log.jsonl-2026-11-30T0524Z.gz|396030|ee86ab7ada5b421d6b266518b4167af7506b7cb10e079d58ceb9883e44795da9|5296023|7f40975a00e233de12d7f323f0f6f344b58407bd435ff946fb991da37469d7f8|8825|0|2026-11-25T10:58:01Z|2026-11-30T05:24:02Z|True
ai-activity-log.jsonl-2026-12-02T0608Z.gz|584782|09be4729f236367fc046a0135e762354ed5d0e8f73688a569b746a8274313e56|5258044|0d55cc3951e72489a2ff0cfbb584e7c772e6fc8f796eb3784aaa33f4152cfce1|7978|0|2026-11-29T14:08:02Z|2026-12-02T06:08:01Z|True
ai-activity-log.jsonl-2026-12-04T1447Z.gz|617881|d6ef7525c307aba454efa8160cc551fff6219113281a7ebc5fa04104a644d810|5246340|17b25250c8fe93d52bb75cae4c255df721e92a4d5a7fa0b92721ab036f26c306|7969|0|2026-12-01T22:13:02Z|2026-12-04T14:47:02Z|True
ai-activity-log.jsonl-2026-12-07T2334Z.gz|253204|7eb17c30a4008c736147268aef3dad490f141b30884cb37b2b13bee6bda959d4|5456767|959c731e9180cd3107dc576542e3be2e846e62f4d449d8d0b6b3f46ea4f5b363|9538|0|2026-12-04T05:12:48Z|2026-12-07T23:34:44Z|True
ai-activity-log.jsonl-2026-12-10T0615Z.gz|424920|95d13d6e6e20cde6a976f2190c1677d68ae47f9085014fc2e03aff554067a49c|5673139|ac6126d1d3e39436dd80aa2ab3cd177a1171ce41dbb51b0bb19d0276cb941543|9622|0|2026-12-07T13:59:01Z|2026-12-10T06:15:01Z|True
ai-activity-log.jsonl-2026-12-12T0406Z.gz|289623|9317d6d0111b80e959a5fc31bbeb2c8da73d5aa422e75f999d50f8ef3a1e32bb|5247087|e998d1e60140c7c0797730ed2a2c9ce629e8314fae2f212daf68a00eae8c5a70|8420|0|2026-12-10T02:20:59Z|2026-12-12T04:06:37Z|True
ai-activity-log.jsonl-2026-12-13T1841Z.gz|539041|fbb165836fbeb51927414c5ae667010bd4f14d33f7c1bc5326d2c97f3006c3b8|5243627|f6b425a1c1afe9605afdb69af6cbbbce53f79845aa6b3cd31f39dfdff7b4f748|7940|0|2026-12-12T02:09:01Z|2026-12-13T18:41:07Z|True
ai-activity-log.jsonl-2026-12-14T1245Z.gz|541640|29a2c967aee547d68b2295a0236c43538ad121ed051c07ab6f5f635695a73baf|5246986|98fc255172ee5d4516035e702d016e799a84597af8345877bcfe347a22f10874|7761|0|2026-12-13T16:36:02Z|2026-12-14T12:45:41Z|True
ai-activity-log.jsonl-2026-12-15T0453Z.gz|584223|f91749d83e24756abd9e16daf2c56b440bec7ec8b1e58fe5d038b76a3f27fc10|5248934|71a5e0cde4661c144cdc830e283219abb4d0de04f055812bb8bd7e6c1552dbb7|6806|0|2026-12-14T08:14:20Z|2026-12-15T04:53:39Z|True
ai-activity-log.jsonl-2026-12-15T2010Z.gz|696546|08443239d09ee588a9fab39f4527629fdb774dd8cdee6e729a7d4ed3cc838512|5251511|3584ab80b5f57b63fcd980149dbdd294ee41173e83c5030e7b8412b5cfe87691|6598|0|2026-12-15T01:15:02Z|2026-12-15T20:10:03Z|True
ai-activity-log.jsonl-2026-12-16T1627Z.gz|537235|1d0366c1031e817a021ef3524a5cc04dcd29406844dd04e812d7b28a2d57d664|5284394|969da569c4372ba3c4a3ca887cf852904cfd7028f71d06201a2f1d51eab2767b|6476|0|2026-12-15T17:23:03Z|2026-12-16T16:27:02Z|True
ai-activity-log.jsonl-2026-12-19T2346Z.gz|356183|f104e758bec5c572ac0412d3e665e2ec953cb2e9e92bb9887900864528288c77|5243243|5922addd583c613f695e4234edde32758ecde11e771f5f81fa5f63cdeaea82e7|10530|0|2026-12-16T12:34:17Z|2026-12-19T23:46:02Z|True
ai-activity-log.jsonl-2026-12-21T0826Z.gz|669225|31bd6b25f1c21ef21d40399f37de63f6b97b9052f65ad5ad6c6908dddd9f4baa|5242965|9403d842c448624cfc1e2178e99578b0fe61afc61bba205311fcedc123d754f7|6600|0|2026-12-19T15:05:36Z|2026-12-21T08:26:23Z|True
ai-activity-log.jsonl-2026-12-22T0732Z.gz|821662|c7a7e747233bff6bcdda48bb12b26882f5a76fdcd46023595c0f21a767b2767b|5258133|cf906aae5f8f655bfc7ebf8604a2f5c262264cf731efa071312a70842ca5790a|5553|0|2026-12-21T03:14:54Z|2026-12-22T07:32:43Z|True
ai-activity-log.jsonl-2026-12-23T1104Z.gz|726517|ee087de480d3a09bb0be8c0356cfa64b09db3e3492a85358153da7c4d96dddb5|5243695|ed8af54b41ca23a16312286d5dcf94dca57eee525e5ac5d6fdbd17d586c54a13|6088|0|2026-12-22T01:30:21Z|2026-12-23T11:04:11Z|True
ai-activity-log.jsonl-2026-12-24T2343Z.gz|741286|f082ee5f2b91399a3549cc4b75cbbc7e7813f53d82e61d292400cdbdbba2b8ea|5244013|23a2ee2adf3d6675ba9a94575a06cc648cb3215fbac4d164b44137ee32cd8988|6567|0|2026-12-23T04:48:14Z|2026-12-24T23:42:58Z|True
ai-activity-log.jsonl|-|16c710588e04e81330b64190ac93bc680bb89af193b59fbfc3426dd0119bc52d|1045827|16c710588e04e81330b64190ac93bc680bb89af193b59fbfc3426dd0119bc52d|1081|0|2026-12-24T18:56:02Z|2026-12-24T23:56:51Z|True
去重後筆數 376893 卡號數 1207
前後兩份不銜接的區間 [('2026-08-27T01:54:02Z', '2026-08-29T04:43:02Z')]
2026-08-20 起間隔超過 60 分鐘 [('2026-08-27T01:54:02Z', '2026-08-29T04:43:02Z', 3049), ('2026-09-07T13:26:43Z', '2026-09-07T14:52:38Z', 86), ('2026-09-08T22:21:08Z', '2026-09-08T23:21:18Z', 60), ('2026-09-11T05:29:56Z', '2026-09-11T06:30:12Z', 60), ('2026-09-11T06:30:12Z', '2026-09-11T07:30:40Z', 60), ('2026-09-11T07:30:40Z', '2026-09-11T08:31:01Z', 60), ('2026-09-11T08:31:01Z', '2026-09-11T09:31:27Z', 60), ('2026-09-11T09:31:27Z', '2026-09-11T10:31:46Z', 60), ('2026-09-12T11:03:46Z', '2026-09-12T12:10:48Z', 67), ('2026-09-12T12:10:48Z', '2026-09-12T13:14:28Z', 64), ('2026-09-12T22:14:12Z', '2026-09-12T23:15:25Z', 61), ('2026-09-13T01:31:21Z', '2026-09-13T02:38:25Z', 67), ('2026-09-13T02:38:25Z', '2026-09-13T03:38:49Z', 60), ('2026-09-13T04:31:04Z', '2026-09-13T05:41:10Z', 70), ('2026-11-24T23:30:30Z', '2026-11-25T01:01:03Z', 91), ('2026-12-03T05:23:01Z', '2026-12-03T06:41:02Z', 78)]

## B 執行目錄 (路徑|版本|紀錄來源|分支建立|事件數|首筆|末筆|目錄|實際 ROOT|封存目錄|命中|列出項目數|讀取失敗|本地活動記錄: 筆數/內建檔以外/其中看板沒有)
/home/lupin/oday-plus-supervisor-runtime-a31301a59f75|a31301a59f75af61b78b7095ff75df3c60ac4fb1|分支|-|0|-|-|實體目錄|同路徑|不存在|無|214|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-dae3b0cc7dd8|dae3b0cc7dd8c58afe55e1a11859d88d88b19ee6|分支|-|0|-|-|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-9840082623c7|9840082623c7f4c570ca1fcc1f3c39dbebf02f58|分支|-|0|-|-|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-57da84e8c097|57da84e8c09746c4297cabf7121db70a6840b5c7|分支|-|0|-|-|不存在|-|未知|未知|0|無|-
/home/lupin/odayplus|-|事件|-|1501|2026-08-17T13:20:00Z|2026-12-24T17:27:25Z|實體目錄|同路徑|不存在|無|1447|無|-
/home/lupin/oday-plus-supervisor-runtime-c045f5f992a5|c045f5f992a550046fc1082deb0b4fd077348b94|分支+事件|-|85|2026-08-22T15:52:27Z|2026-08-23T05:38:10Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-74404172b9e4|74404172b9e4b60cbc1adfb2e43a6999ce020a6a|分支+事件|-|45|2026-08-23T05:59:11Z|2026-08-23T14:44:34Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-33d506310b17|33d506310b17d650c17ceecfa45bd8938ef15119|分支+事件|-|24|2026-08-23T14:52:29Z|2026-08-23T18:25:07Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-5fffc84e147f|5fffc84e147fbfe079e0a3c5355602aad761b42a|分支+事件|-|112|2026-08-23T18:37:40Z|2026-08-24T05:53:48Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-0dc5cebc90cf|0dc5cebc90cf3a55c0e2805459bcdda19f9c4e36|分支+事件|-|153|2026-08-24T11:42:15Z|2026-08-26T01:17:16Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-8c72b54a9fb2|8c72b54a9fb2a0853ac17b89e51f30ef5eb969f3|分支+事件|-|7|2026-08-26T03:31:11Z|2026-08-26T03:57:05Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-fe698e88d916|fe698e88d91678b18cfd5356a9c10be08dfa5186|分支+事件|-|7|2026-08-27T01:04:15Z|2026-08-27T01:49:45Z|不存在|-|未知|未知|0|無|-
/tmp/odayplus-canonical-origin-dev-20260828T0428Z|-|事件|-|6|2026-08-29T16:28:45Z|2026-08-29T17:50:34Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-8e98e998868d|8e98e998868d8b2fe54ca8a3d7fb0e526316f428|分支+事件|-|69|2026-08-30T07:17:49Z|2026-08-30T19:25:08Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-6d55a2207266|6d55a2207266be6f9a85694926fad93f12aadc6a|分支+事件|-|24|2026-08-31T00:47:09Z|2026-08-31T05:47:27Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-e74becd8cfe6|e74becd8cfe6e87af93c61197a400c00f002f763|分支+事件|-|51|2026-08-31T06:01:45Z|2026-08-31T18:13:22Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-4b1dce35bb42|d38506a4ae75d1891824d5f5b006a03d532712b1|分支+事件|-|215|2026-09-01T05:41:38Z|2026-09-01T17:10:32Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-d38506a4ae75|d38506a4ae75d1891824d5f5b006a03d532712b1|分支+事件|-|629|2026-09-01T17:16:08Z|2026-09-04T11:53:24Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-9ed831d242e5|9ed831d242e541d97838d5b070551329f92b7e27|分支+事件|-|14|2026-09-04T12:06:21Z|2026-09-04T12:51:23Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-6dee9bfd811d|6dee9bfd811d32a30979010bcba1b6ae0998138b|分支+事件|-|42|2026-09-04T12:54:23Z|2026-09-05T01:46:54Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-04e1572f802a|04e1572f802a54c2646ba678fe2975226dfbd7c4|分支+事件|-|89|2026-09-05T03:31:09Z|2026-09-06T02:16:55Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-62dfc845925e|62dfc845925ed1b90bf06c0cbb490a0b82ed9b3a|分支+事件|-|21|2026-09-06T02:21:41Z|2026-09-06T03:17:34Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-ba58ed672396|ba58ed6723960244d567c5314bfc200ffdf7bae8|分支+事件|-|18|2026-09-06T03:29:55Z|2026-09-06T05:58:06Z|實體目錄|同路徑|不存在|無|220|無|8/1/1
/home/lupin/oday-plus-supervisor-runtime-64f3b2399442|64f3b2399442e8cd7531284d1e7a3e33bcc3ca9a|分支+事件|-|556|2026-09-06T06:08:05Z|2026-09-07T05:15:59Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-19167c10b8c6|19167c10b8c6978fb4aea934bc6a668dc926b74e|分支+事件|-|9|2026-09-07T13:17:35Z|2026-09-07T15:54:29Z|實體目錄|同路徑|不存在|無|217|無|18/11/11
/home/lupin/oday-plus-supervisor-runtime-0a8befbfc0a2|bbddc6d036ec4cc7a2995a1f4322b9a777f3a9a1|分支+事件|-|34|2026-09-07T15:59:37Z|2026-09-08T06:05:16Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-367fa6aa7e86|367fa6aa7e8627762ff33ea35b57b25a9d5d1b14|分支+事件|-|36|2026-09-08T07:03:29Z|2026-09-08T15:04:01Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-9048161e058b|9048161e058becff5a53593a773d3c42238213fb|分支+事件|-|69|2026-09-08T15:21:40Z|2026-09-08T20:35:46Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-ef76cf6d295c|ef76cf6d295ce7a8a470fe6e5f0eab20a0439169|分支+事件|-|112|2026-09-08T22:08:41Z|2026-09-09T16:18:18Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-50581b3b180a|50581b3b180aedaf76fbe4aaffb3bf7e2d120050|分支+事件|-|112|2026-09-09T16:29:12Z|2026-09-10T16:37:42Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-b66d18130f3b|b66d18130f3bac78cf5af32b1c7000933e5d931d|分支+事件|-|564|2026-09-10T16:48:26Z|2026-09-13T15:40:28Z|實體目錄|同路徑|不存在|無|777|無|8/1/1
/home/lupin/oday-plus-supervisor-runtime-8beb382949f0|8beb382949f05b36d2f94353827ab20fbe24e46d|分支+事件|-|177|2026-09-13T16:00:52Z|2026-09-16T01:38:02Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-803f3aa9dbf5|803f3aa9dbf5d8fe74879d0dd4512d03cf75d4f5|分支+事件|2026-09-16T09:07:06+00:00|56|2026-09-16T14:54:58Z|2026-09-18T02:53:33Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-b095935e079f|b095935e079f518dcdbb3fe94db899cd76d89710|分支+事件|2026-09-18T11:27:08+00:00|165|2026-09-19T14:10:01Z|2026-09-20T02:24:27Z|不存在|-|未知|未知|0|無|-
/home/lupin/oday-plus-supervisor-runtime-213cdd17a026|213cdd17a0261b87def427115cb31cf61c9a237a|事件|-|273|2026-09-20T02:36:20Z|2026-09-23T14:32:32Z|實體目錄|同路徑|不存在|無|512|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-43d2fe8ca8e0|43d2fe8ca8e04b35a5049802169a01a5bc958678|分支+事件|2026-09-23T14:35:00+00:00|584|2026-09-23T14:39:42Z|2026-09-27T05:43:08Z|實體目錄|同路徑|不存在|無|745|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-af923aa58d33|af923aa58d33da4971e09f6e87ea2d1a026f6580|分支+事件|2026-09-27T08:15:33+00:00|117|2026-09-27T08:20:48Z|2026-09-29T15:43:30Z|實體目錄|同路徑|不存在|無|369|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-a631b8c793b2|a631b8c793b27842f28f54f663a33b4af49ee824|分支+事件|2026-09-30T00:12:39+00:00|78|2026-09-30T00:31:50Z|2026-10-02T16:29:37Z|實體目錄|同路徑|不存在|無|293|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-6140d0ef633c|6140d0ef633cbf94522c171d9927103ab200257f|分支+事件|2026-10-02T16:30:58+00:00|94|2026-10-02T16:41:56Z|2026-10-03T14:46:05Z|實體目錄|同路徑|不存在|無|313|無|8/1/1
/home/lupin/oday-plus-supervisor-runtime-66665090a9a3|66665090a9a329877e1a88d80883a8eca1818f09|事件|-|78|2026-10-03T14:59:47Z|2026-10-04T12:59:46Z|實體目錄|同路徑|不存在|無|279|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-fb131cfd85dd|fb131cfd85ddbcaee6b74ba8d51fea17aac1a259|分支+事件|2026-10-04T13:00:48+00:00|344|2026-10-04T13:05:27Z|2026-10-15T01:34:16Z|實體目錄|同路徑|不存在|無|563|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-c0c8c8226aca|c0c8c8226acaab3cbe8bb76e79f01e5e6694abb3|分支+事件|2026-10-15T01:48:16+00:00|497|2026-10-15T01:52:49Z|2026-10-25T21:57:41Z|實體目錄|同路徑|不存在|無|843|無|8/1/1
/home/lupin/oday-plus-supervisor-runtime-f0bda65fe5b0|f0bda65fe5b085f4c890daae5f09e8d45f65e43b|分支+事件|2026-10-25T22:01:03+00:00|6|2026-10-25T22:05:21Z|2026-10-25T22:40:01Z|實體目錄|同路徑|不存在|無|214|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-f92559a12d5b|f92559a12d5bc98e72cb0a70b5e9722ae1f2e7b3|分支+事件|2026-10-25T22:54:43+00:00|282|2026-10-25T22:57:39Z|2026-11-03T14:29:55Z|實體目錄|同路徑|不存在|無|634|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-239d13450453|239d13450453202c9a62e67a6108ce59ff2ac58c|分支+事件|2026-11-03T14:46:51+00:00|25|2026-11-04T01:00:08Z|2026-11-06T04:50:13Z|實體目錄|同路徑|不存在|無|240|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-c4f5771ff3e0|c4f5771ff3e047dd4c0983d52ed92ed5a65579ba|分支+事件|2026-11-06T11:20:33+00:00|21|2026-11-06T12:19:28Z|2026-11-07T07:28:33Z|實體目錄|同路徑|不存在|無|236|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-435ca68ba14b|435ca68ba14b041f19c182c67b550fd36332cccb|分支+事件|2026-11-07T07:27:55+00:00|35|2026-11-07T07:32:17Z|2026-11-07T09:22:20Z|實體目錄|同路徑|不存在|無|198|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-e14e8b33a88f|e14e8b33a88fb41717469d50bfbbf4581477cf69|分支+事件|2026-11-07T09:22:05+00:00|22|2026-11-07T09:35:52Z|2026-11-07T12:34:18Z|實體目錄|同路徑|不存在|無|222|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-28881624b834|28881624b834fd711e98b29726497107485b0961|分支+事件|2026-11-07T12:38:37+00:00|390|2026-11-07T13:14:56Z|2026-11-13T05:30:16Z|實體目錄|同路徑|不存在|無|610|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-3edcb471b156|3edcb471b156197367f3dc240c7415042f291185|分支+事件|2026-11-13T06:48:39+00:00|12|2026-11-13T07:06:44Z|2026-11-13T10:21:45Z|實體目錄|同路徑|不存在|無|226|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-502898d3fc63|502898d3fc636cb32fa03bcbd9290b22203c68e1|分支+事件|2026-11-13T10:27:28+00:00|279|2026-11-13T10:39:05Z|2026-11-22T12:31:56Z|實體目錄|同路徑|不存在|無|621|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-0dd5a3b43d44|0dd5a3b43d440833036b5136659578eb8471ae98|分支+事件|2026-11-22T12:33:58+00:00|66|2026-11-22T12:34:18Z|2026-11-23T13:43:53Z|實體目錄|同路徑|不存在|無|305|無|8/1/1
/home/lupin/oday-plus-supervisor-runtime-d3fbac2bc830|d3fbac2bc830285475635e9fc7403eee159471eb|分支+事件|2026-11-23T14:35:26+00:00|393|2026-11-23T14:41:14Z|2026-11-24T08:14:41Z|實體目錄|同路徑|不存在|無|627|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-8e5020a29bad|8e5020a29bad92300cce2fe7262e496fb31370b5|分支+事件|2026-11-24T08:17:02+00:00|373|2026-11-24T08:23:09Z|2026-12-02T05:05:34Z|實體目錄|同路徑|不存在|無|692|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-995e41fb0ee9|995e41fb0ee90f663b458d5552f1a0cde8c57f29|分支+事件|2026-12-02T06:06:33+00:00|571|2026-12-02T07:25:55Z|2026-12-12T05:20:43Z|實體目錄|同路徑|不存在|無|984|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-38c20080af09|38c20080af0910f7fc4571f93c3041235c61a3b6|分支+事件|2026-12-12T05:23:23+00:00|6|2026-12-12T05:27:40Z|2026-12-12T05:44:51Z|實體目錄|同路徑|不存在|無|182|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-8a87d15798ea|8a87d15798eacdbfe22690f5b2a3eef260e9ab75|分支+事件|2026-12-12T05:52:32+00:00|7|2026-12-12T06:54:59Z|2026-12-12T11:34:26Z|實體目錄|同路徑|不存在|無|216|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-e87b814085c2|e87b814085c2428cdd2306dfb8d39b534b451518|分支+事件|2026-12-12T11:52:15+00:00|6|2026-12-12T11:56:26Z|2026-12-12T12:48:48Z|實體目錄|同路徑|不存在|無|180|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-56f859d4c638|56f859d4c638e9059b8950362440b49492458af0|分支+事件|2026-12-12T12:52:08+00:00|49|2026-12-12T13:26:15Z|2026-12-12T19:24:17Z|實體目錄|同路徑|不存在|無|240|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-a4fc5a9365e1|a4fc5a9365e1da07bbb948523c98b8cc5effc9bc|分支+事件|2026-12-12T19:25:08+00:00|51|2026-12-12T19:32:03Z|2026-12-13T01:25:09Z|實體目錄|同路徑|不存在|無|276|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-69eef24c4158|69eef24c4158b4e06b04a3d1b7eb9c212f72269f|分支+事件|2026-12-13T01:58:51+00:00|101|2026-12-13T02:02:43Z|2026-12-14T02:06:33Z|實體目錄|同路徑|不存在|無|331|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-ca9025f9bf26|ca9025f9bf260e425388a106322a136e8ff8125b|分支+事件|2026-12-14T02:07:13+00:00|188|2026-12-14T02:09:51Z|2026-12-14T12:00:50Z|實體目錄|同路徑|不存在|無|379|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-baa326580ee7|baa326580ee7f0f94516288109b99fc2acba3ecb|分支+事件|2026-12-14T12:06:18+00:00|764|2026-12-14T12:11:38Z|2026-12-16T14:06:41Z|實體目錄|同路徑|不存在|無|986|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-ccb32ded0eb3|ccb32ded0eb30579b79775b3b348883c7e6206ab|分支+事件|2026-12-16T14:14:31+00:00|6|2026-12-16T14:19:15Z|2026-12-16T14:21:18Z|實體目錄|同路徑|不存在|無|209|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-8b6b33a4e0b2|8b6b33a4e0b23d138a59e371eb82ec0929ed5288|分支+事件|2026-12-16T14:23:52+00:00|54|2026-12-16T15:01:26Z|2026-12-18T21:29:41Z|實體目錄|同路徑|不存在|無|276|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-12a60e908f2c|12a60e908f2cd2db1ca421a062eb572e6eef794e|分支+事件|2026-12-18T22:40:45+00:00|22|2026-12-19T23:44:41Z|2026-12-20T02:17:03Z|實體目錄|同路徑|不存在|無|230|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-0fc104797403|0fc104797403ce65dcccdd057d67f69689f1ae32|分支+事件|2026-12-20T02:33:04+00:00|40|2026-12-20T02:37:17Z|2026-12-20T11:42:31Z|實體目錄|同路徑|不存在|無|252|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-1e1a353a11ed|1e1a353a11ed363c81ba49dbb0f7ba8f0b1ea69b|分支+事件|2026-12-20T11:58:42+00:00|329|2026-12-20T12:04:58Z|2026-12-21T15:01:49Z|實體目錄|同路徑|不存在|無|531|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-9bae299388c8|9bae299388c8f3b3a7827be72a225082f80bd662|分支+事件|2026-12-21T15:09:27+00:00|19|2026-12-21T15:20:10Z|2026-12-21T16:02:42Z|實體目錄|同路徑|不存在|無|245|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-855e9ed02352|855e9ed0235249d32f3210237ead7a553d38923e|分支+事件|2026-12-21T16:17:03+00:00|262|2026-12-21T16:28:09Z|2026-12-22T15:31:07Z|實體目錄|同路徑|不存在|無|467|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-8707ca19a98b|8707ca19a98ba6b8e25c376810aa0163bc7e76d0|分支+事件|2026-12-22T15:33:34+00:00|10|2026-12-22T15:39:54Z|2026-12-22T16:11:11Z|實體目錄|同路徑|不存在|無|191|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-e4d8c52d165e|e4d8c52d165eab13688e57c76ccfda57d2b9dd8e|分支+事件|2026-12-22T16:14:06+00:00|313|2026-12-22T16:20:01Z|2026-12-24T17:08:15Z|實體目錄|同路徑|不存在|無|577|無|7/0/0
/home/lupin/oday-plus-supervisor-runtime-374675f0725a|374675f0725af8f1dbdddc30cdeadb8b2ad448c0|分支+事件|2026-12-24T17:27:12+00:00|125|2026-12-24T17:35:22Z|2026-12-24T23:56:25Z|實體目錄|同路徑|不存在|無|300|無|7/0/0

## C 輪替程式依版本分組 (common 目錄|common 門檻|common ROOT|ai_status 門檻|ai_status 保留筆數|ai_status 目錄|版本數|版本)
Path(".orchestrator") / "logs" / "activity-log-archive"|50 * 1024 * 1024|ROOT / ACTIVITY_LOG_ARCHIVE_SUBDIR|int(os.environ.get("AI_STATUS_LOG_ROTATE_MAX_BYTES", str(5 * 1024 * 1024)))|int(os.environ.get("AI_STATUS_LOG_ROTATE_KEEP_LINES", "1000"))|log_path.parent / "archive" / "logs"|72|a31301a59f75,dae3b0cc7dd8,9840082623c7,57da84e8c097,c045f5f992a5,74404172b9e4,33d506310b17,5fffc84e147f,0dc5cebc90cf,8c72b54a9fb2,fe698e88d916,8e98e998868d,6d55a2207266,e74becd8cfe6,d38506a4ae75,4b1dce35bb42,9ed831d242e5,6dee9bfd811d,04e1572f802a,62dfc845925e,ba58ed672396,64f3b2399442,19167c10b8c6,bbddc6d036ec,0a8befbfc0a2,367fa6aa7e86,9048161e058b,ef76cf6d295c,50581b3b180a,b66d18130f3b,8beb382949f0,803f3aa9dbf5,b095935e079f,213cdd17a026,43d2fe8ca8e0,af923aa58d33,a631b8c793b2,6140d0ef633c,66665090a9a3,fb131cfd85dd,c0c8c8226aca,f0bda65fe5b0,f92559a12d5b,239d13450453,c4f5771ff3e0,435ca68ba14b,e14e8b33a88f,28881624b834,3edcb471b156,502898d3fc63,0dd5a3b43d44,d3fbac2bc830,8e5020a29bad,995e41fb0ee9,38c20080af09,8a87d15798ea,e87b814085c2,56f859d4c638,a4fc5a9365e1,69eef24c4158,ca9025f9bf26,baa326580ee7,ccb32ded0eb3,8b6b33a4e0b2,12a60e908f2c,0fc104797403,1e1a353a11ed,9bae299388c8,855e9ed02352,8707ca19a98b,e4d8c52d165e,374675f0725a
設定檔 42 份，含 activity_log_rotate_bytes 者 0

## E 只存在舊目錄本地活動記錄的事件 (目錄|檔案 sha256|時間|類型|卡號|卡片現況)
ba58ed672396|3e73b3f4e22252b002f53d93b00395c4a6a2278e8323c23065c6595f4d73d19e|2026-09-06T03:34:30Z|worker_worktree_allocated|ODP-DRIFT-DEP-REMOVE-002|已封存:done
19167c10b8c6|3a8316d9f49644280b23142382ca3eb5989681781a604164ba3983d011d7111d|2026-09-07T13:14:12Z|supervisor_restart_attempted|-|-
19167c10b8c6|3a8316d9f49644280b23142382ca3eb5989681781a604164ba3983d011d7111d|2026-09-07T14:57:41Z|assign|ODP-X-003|看板與卡片封存皆無
19167c10b8c6|3a8316d9f49644280b23142382ca3eb5989681781a604164ba3983d011d7111d|2026-09-07T14:57:41Z|assign|ODP-X-014|看板與卡片封存皆無
19167c10b8c6|3a8316d9f49644280b23142382ca3eb5989681781a604164ba3983d011d7111d|2026-09-07T14:57:41Z|assign|ODP-X-011|看板與卡片封存皆無
19167c10b8c6|3a8316d9f49644280b23142382ca3eb5989681781a604164ba3983d011d7111d|2026-09-07T14:57:41Z|assign|ODP-X-012|看板與卡片封存皆無
19167c10b8c6|3a8316d9f49644280b23142382ca3eb5989681781a604164ba3983d011d7111d|2026-09-07T14:57:41Z|assign|ODP-X-013|看板與卡片封存皆無
19167c10b8c6|3a8316d9f49644280b23142382ca3eb5989681781a604164ba3983d011d7111d|2026-09-07T14:57:54Z|assign|ODP-X-003|看板與卡片封存皆無
19167c10b8c6|3a8316d9f49644280b23142382ca3eb5989681781a604164ba3983d011d7111d|2026-09-07T14:57:54Z|assign|ODP-X-014|看板與卡片封存皆無
19167c10b8c6|3a8316d9f49644280b23142382ca3eb5989681781a604164ba3983d011d7111d|2026-09-07T14:57:54Z|assign|ODP-X-011|看板與卡片封存皆無
19167c10b8c6|3a8316d9f49644280b23142382ca3eb5989681781a604164ba3983d011d7111d|2026-09-07T14:57:54Z|assign|ODP-X-012|看板與卡片封存皆無
19167c10b8c6|3a8316d9f49644280b23142382ca3eb5989681781a604164ba3983d011d7111d|2026-09-07T14:57:54Z|assign|ODP-X-013|看板與卡片封存皆無
b66d18130f3b|11d2aa3ddec6387aa1b822fd38230b56f7d40bd7ac37aef1679b475546df244a|2026-09-13T00:06:13Z|wake_queued|ODP-STAGING-SQL-BINDING-REMEDIATION-001|已封存:done
6140d0ef633c|4ab8a461ef85377746289ad0d9d52c07a7e30d386c1a8f3956346cb317c1af85|2026-10-02T17:10:59Z|watchdog_probe|-|-
c0c8c8226aca|6f219db2323bbcecf2821da1865a26ec6e4aac4f5b5834f662a5b86afd1cfac8|2026-10-20T13:10:59Z|dispatch_blocked_worktree_base|ODP-INTAKE-MIGRATION-CONNECTION-CLEANUP-261020|已封存:done
0dd5a3b43d44|9d9561ea775edc8127c77db582dcafa9c86cf2d7a0040f6f96f4ca4c165ad260|2026-11-23T05:46:47Z|wake_queued|ODP-STAGING-RECOVERY-NOCLOBBER-261123|已封存:done

## F 不銜接區間的受影響卡號 (來源: 卡片封存時間戳、supervisor 執行記錄的 active workers；僅為下限)
2026-08-27T01:54:02Z 2026-08-29T04:43:02Z 41 張
DPF-EMGI-EVIDENCE-REGEN-001|執行記錄|看板與卡片封存皆無
DPF-EMGI-MASKED-RELEASE-SNAPSHO-SIDECAR-C4E84D0D|執行記錄|已封存:done
DPF-EMGI-MASKED-RELEASE-SNAPSHOT-001|卡片封存+執行記錄|已封存:done
DPF-EMGI-RETAINED-RAW-SNAPSHOT-BOOTSTRAP-001|執行記錄|看板與卡片封存皆無
ODP-AUDIT-EVIDENCE-EXPIRY-CLOCK-001|執行記錄|看板與卡片封存皆無
ODP-CONTROL-PLANE-DIRTY-AI-STATUS-001|執行記錄|看板與卡片封存皆無
ODP-DELIVERY-SUBJECT-LINT-001|執行記錄|看板與卡片封存皆無
ODP-DEV-LIVE-ROLLOUT-REMEDIATION-001|卡片封存|已封存:done
ODP-EPHEMERAL-STAGING-ROLLOUT-0-SIDECAR-C1E25549|執行記錄|已封存:done
ODP-EPHEMERAL-STAGING-ROLLOUT-001-SIDECAR-BLOCKED-TASK-DIAGNOSTICS|執行記錄|看板與卡片封存皆無
ODP-FOUNDATION-BLOCKER-DIAG-001|執行記錄|看板與卡片封存皆無
ODP-GITHUB-GCP-ENV-BOOTSTRAP-001|卡片封存|已封存:done
ODP-GITHUB-GCP-ENV-LIVE-DRIFT-REMEDIATION-001|執行記錄|看板與卡片封存皆無
ODP-ORCH-DEAD-RUNNER-SETTLEMENT-001|執行記錄|看板與卡片封存皆無
ODP-POSTDEPLOY-WATCH-CLOSEOUT-001|卡片封存|已封存:done
ODP-RELEASE-ROLLBACK-DATA-HANDOFF-001|卡片封存+執行記錄|已封存:done
ODP-RUNTIME-PYTHON-LOCKED-DEPS-001|執行記錄|看板與卡片封存皆無
ODP-RUNTIME-RELEASE-API-INVOCATION-BOUNDARY-001|執行記錄|看板與卡片封存皆無
ODP-RUNTIME-RELEASE-STAGING-LIFECYCLE-INTEGRATION-001|卡片封存+執行記錄|已封存:done
ODP-STAGING-FOUNDATION-IAC-REME-SIDECAR-D7ED3693|執行記錄|已封存:done
ODP-STAGING-FOUNDATION-IAC-REMEDIATION-001|卡片封存+執行記錄|已封存:done
ODP-STAGING-FOUNDATION-IAC-REMEDIATION-001-SIDECAR-BLOCKED-TASK-DIAGNOSTICS|執行記錄|看板與卡片封存皆無
ODP-SURVEY-WORKFLOW-CLOCK-001|執行記錄|看板與卡片封存皆無
OPS-AGY-HARD-TIMEOUT-2H-001|執行記錄|看板與卡片封存皆無
OPS-CAPACITY-ACTIVE-LANE-TRUTH-001|執行記錄|看板與卡片封存皆無
OPS-CAPACITY-RUNNABLE-TRUTH-001|執行記錄|看板與卡片封存皆無
OPS-CI-CONTROL-PLANE-SCOPE-001|執行記錄|看板與卡片封存皆無
OPS-REVIEW-CHURN-NO-BOUNCE-001|執行記錄|看板與卡片封存皆無
OPS-REVIEW-PR-BODY-PRESERVE-001|執行記錄|看板與卡片封存皆無
OPS-WORKER-NO-ROOT-SCAN-001|執行記錄|看板與卡片封存皆無
ORCH-AGY-COOLDOWN-DURABLE-STATE-001|執行記錄|看板與卡片封存皆無
ORCH-AGY-LOGICAL-PROVIDER-AUTHORITY-001|執行記錄|看板與卡片封存皆無
ORCH-AGY-MODEL-RISK-PRECEDENCE-001|執行記錄|看板與卡片封存皆無
ORCH-CAPACITY-PROVIDER-TRUTH-001|執行記錄|看板與卡片封存皆無
ORCH-DISPATCH-RETRY-AUTHORITY-001|執行記錄|看板與卡片封存皆無
ORCH-PREEMPT-SAFE-BOUNDARY-001|執行記錄|看板與卡片封存皆無
ORCH-PROVIDER-QUOTA-POLL-ORDER-001|執行記錄|看板與卡片封存皆無
ORCH-PROVIDER-QUOTA-SIGNAL-AUTHORITY-001|執行記錄|看板與卡片封存皆無
ORCH-PROVIDER-QUOTA-SIGNAL-AUTHORITY-001-SIDECAR-BLOCKED-TASK-DIAGNOSTICS|執行記錄|看板與卡片封存皆無
ORCH-REVIEW-CHURN-DEFERRED-REASSIGN-001|執行記錄|看板與卡片封存皆無
ORCH-SIDECAR-ID-BOUND-001|執行記錄|看板與卡片封存皆無

## D 盤點後
gz 雜湊不變 True 54 份
舊目錄本地記錄雜湊不變 True 6 份
現用記錄前 1045827 位元組不變 True
新增 gz 無
## end 2026-12-24T23:58:49Z
```
