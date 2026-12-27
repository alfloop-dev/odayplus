# 步驟 58：同一營業日多次中斷的單日復原

> 資料標示：**SIMULATED**。所有測試資料都是合成資料，不是實際事故。
> 狀態：**只有離線驗證**。新版工具未合併、未在 GitHub 或 dev 執行；本卡沒有連線 dev、沒有寫入，也沒有觸發任何 workflow。
> 實際寫入仍須由蔡尚志或 Ops 另行核准，本文件不構成核准。

接回 `ODP-PRODUCTION-MODEL-REGISTRY-001`，接續已結案的 `DEV-FIX-35F18D56DDCF5DD4`（#2148、#2170）。操作方式見[操作手冊](../ODP-DEV-ORDER-RUN-SETTLEMENT-261223/README.md)第 5 節停止方法第 5、6 點。

## 1. 交付內容

| 項目 | 值 |
|---|---|
| 工具提交 | `56a871f2133eb7b93b24ec77fe1afab87ba0253c`（第二版；第一版 `7d8177d9ced7131169ce3873398eaa8bdbe9b113` 經獨審退回，見第 2 節） |
| 工具分支 | `fix/seed-dev-orders-reread-daily-recovery-261227`；2026-12-27T00:48:02Z 讀回的遠端 SHA 相同 |
| 工具基準 | `seed-dev-data-backfill` 的 `2a4a388bb41fd2c2cdaa8020bb5bb7bcb0addb1b`（#2170 的合併提交） |
| 工具差異 | 只有 `.github/scripts/seed_dev_orders_reread_driver.py` 與 `tests/integration/test_seed_dev_orders_reread.py` |
| 測試疊加的 `dev` 程式 | `0d737a2b7736e4e7506a3420e7e971cdac879d35`（疊加的程式與第一版所用的 `6141dc09a9` 相同） |
| 工具 PR | 未開立，由 Ops 依原流程另開；`seed-dev-data-backfill` 的 PR 不會跑 CI |

本文件 PR 只有文件，不含工具程式。兩個分支不互相合併。

## 2. 問題與修正

同一天的重讀被切斷兩次後，舊版要求一個兩天的視窗，而步驟 58 只准讀一天，所以照填 `RECOVER_RUN_ID` 也一律拒絕。

結清規則其實不需要兩天：同一天的一次完整重讀，可以同次結清它列出的全部 run，前提是該視窗所有需要核准的 run 都有列出。因此：

- **`settling_writes`**：步驟 58 對每個需要復原的日子只規劃一次單日重讀，列出那一天所有中斷的 run，包括先前已結清的。步驟 1 至 57 的規則沒有改。
- **判定實際要投影的那一次讀取**（`judged_read`）：復原步驟 58 時，backfill CLI 自己的那次讀取會先讀到結尾並完成比對，通過後才把同一份資料交給 pipeline。若已載入的訂單讀到其他內容，或筆數超過單批上限，就在載入任何一筆之前拒絕。只用於步驟 58 的復原。

**第一版的缺陷（獨審退回）**：第一版在呼叫 CLI 前另外掃描一次來源，之後 CLI 再讀一次。訂單若在兩次讀取之間改變，比對會通過，pipeline 仍投影新內容並改變訂單時間，最後才拒絕結清。第二版移除那次額外掃描，只保留上述一處判定，所以兩次讀取之間的空檔不存在了。

拒絕時 CLI 已登記這次 run，因此會多一筆 `FAILED`、沒有載入任何資料的紀錄。它不需要核准，內容恢復後，用同一串 `RECOVER_RUN_ID` 重跑就會一併結清。

核准欄位、`RUNNING` 滿 24 小時、`store.py`、結清 view、workflow、計畫與訂單清單都沒有改。

## 3. 結果

執行於 2026-12-27，各程序的時間見第 9 節。Python 3.12；每個案例各用一個獨立的臨時 PostgreSQL 資料庫（`pgserver`）、記憶體版替代 Mongo，以及真正的 backfill CLI、store 與 view。測試分成互不重疊的程序同時執行，各自保存 exit code 與 JUnit。

| 執行 | 測試檔 | 收集 | 通過 | 失敗 | 略過 |
|---|---|---:|---:|---:|---:|
| **第二版 `56a871f213`**，全部測試 | `test_seed_dev_orders_reread.py` | 107 | 107 | 0 | 0 |
| 同上 | `test_order_run_settlement.py` | 10 | 10 | 0 | 0 |
| **反例：第一版 driver `7d8177d9ce`**，本次新增的測試 | `test_seed_dev_orders_reread.py` | 6 | 0 | 6 | 0 |

- 反例中有 4 項重現了退回的缺陷。訂單在工具檢查之後才改變，第一版的第 6 節差異都是 `order_clocks_changed` 1 筆，而且列出的 3 筆 run 全部未結清。第二版在相同情況下，訂單時間、核准、lineage、原 run 與 raw 列都不變，也沒有載入任何一筆。
- 反例另外 2 項不是這個缺陷：讀完之後才改變的那一項，第一版結果同樣正確，只是沒有 `JUDGED` 紀錄；筆數在計數後超過單批上限的那一項，第一版沒有這個限制，會照常結清。
- 四個分片合計 117 項，沒有重複，各分片 exit 0；反例 exit 1，符合預期。
- 更早的反例（修正前的 driver `2a4a388bb4`，步驟 58 相關的 26 項全部失敗，訊息為 `takes a 2-day window and this step allows 1`）於 2026-12-26 執行，本次沒有重跑；清單見第 9 節。
- 離線檢查 `OPERATION=offline` 通過：58 個步驟、145 筆訂單，exit 0。
- `ruff check` 通過。

另外用一次性比對（第 8 節）檢查修正前的 `2a4a388bb4` 與第二版的規劃（2026-12-27 重跑，結果與第一版相同）：正式計畫 58 步，每步 0 至 3 筆中斷，涵蓋三種狀態、原視窗與加長視窗、已結清與未結清，共 28,665 種。

- 步驟 1 至 57：新舊版的視窗、結清名單與拒絕訊息完全相同。
- 步驟 58：需要復原的 371 種都規劃為每天一次單日重讀。其中 302 種舊版拒絕，69 種與舊版相同。

## 4. 要求與測試

| 要求 | 測試（`tests/integration/test_seed_dev_orders_reread.py`） |
|---|---|
| 三種狀態的九種雙筆組合、三筆與四筆混合：一次單日重讀、讀到結尾、逐筆同次結清；原 run 與既有訂單時間不變 | `test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day`（11 項） |
| 結清後同一天再中斷 | `test_a_settled_proof_day_that_is_cut_off_again_lists_every_run_again`（3 項） |
| 復原本身又被切斷 | `test_a_proof_day_recovery_that_is_cut_off_itself_can_be_recovered`（3 項） |
| 兩天各中斷兩次，每天各一次重讀；停在兩天之間後續跑 | `test_two_proof_days_cut_off_twice_take_one_reread_each`、`test_a_recovery_that_pauses_between_two_proof_days_continues` |
| 漏列、錯列、重複、缺任一核准欄位：寫入前拒絕 | 以上除最後一項外都檢查 |
| 24 小時內的 `RUNNING`：寫入前拒絕，時間不變 | `test_a_proof_day_with_a_recent_running_reread_waits` |
| 訂單在工具檢查之後、CLI 讀取之前改變（中斷的 run 寫入的，或更早載入的；各測兩個時間點，每批只放 1 筆，且改變的訂單排在新訂單之後）：載入前拒絕，時間、核准、lineage、raw 都不變；內容恢復後可復原 | `test_an_order_that_changes_after_the_checks_is_refused_before_any_load`（4 項） |
| 訂單在 CLI 讀完之後才改變：只投影已判定的內容，正常結清，時間不變 | `test_an_order_that_changes_after_the_read_does_not_reach_the_pipeline` |
| 計數後新增訂單，使當天超過單批上限：載入前拒絕 | `test_a_day_that_outgrows_one_batch_after_the_count_is_refused_before_any_load` |
| 訂單被刪除、訂單內容改變（中斷的 run 寫入的，或更早載入的）、有隔離紀錄、來源 checksum 無法重現：全部不結清，時間不變；內容恢復後可復原 | `test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled`（5 項） |
| 正式計畫 58 步的復原都符合 CLI 上限 | `test_every_reviewed_step_plans_a_recovery_the_cli_accepts_or_refuses` |

舊版有兩項測試預期步驟 58 被切斷兩次時拒絕，已由上表取代：`test_a_proof_day_killed_twice_is_refused_before_any_write`、`test_a_proof_day_that_failed_reconciliation_is_only_recoverable_once`。

拒絕後留下的紀錄有兩種，都沒有核准紀錄，既有訂單的時間也不變：

- 內容改變：多一筆沒有載入資料的 `FAILED` 紀錄。
- 刪除、隔離與 checksum 不符：要重讀後才由結清規則拒絕，所以多一筆成功的重讀紀錄。

## 5. 重跑方式

不需要 Docker 或任何連線設定。在乾淨的暫存目錄執行，不要在工具分支或文件分支上混入另一邊的程式：

```bash
git fetch origin dev fix/seed-dev-orders-reread-daily-recovery-261227
git worktree add --detach /tmp/day-recovery-check 56a871f2133eb7b93b24ec77fe1afab87ba0253c && cd /tmp/day-recovery-check
git diff --stat 2a4a388bb41fd2c2cdaa8020bb5bb7bcb0addb1b HEAD   # 只有兩個檔案
git checkout 0d737a2b7736e4e7506a3420e7e971cdac879d35 -- apps modules shared packages pipelines services models product_ops solver \
  infra/vendor pyproject.toml uv.lock tests/conftest.py tests/integration/test_order_run_settlement.py \
  docs/evidence/runtime/ODP-DEV-ORDER-RUN-SETTLEMENT-261223 \
  ':(exclude,glob)**/tests/sources/**' ':(exclude,glob)**/test_listing_production_asset.py*'   # 受保護內容不取出
UV_PYTHON=3.12 uv sync --frozen
OPERATION=offline python3 .github/scripts/seed_dev_orders_reread_driver.py
env -u INTAKE_TEST_DATABASE_URL .venv/bin/python -m pytest -rs \
  tests/integration/test_seed_dev_orders_reread.py tests/integration/test_order_run_settlement.py
# 反例：同一份測試，換回第一版的 driver（預期 6 項失敗，其中 4 項顯示 order_clocks_changed 1 筆）
git show 7d8177d9ced7131169ce3873398eaa8bdbe9b113:.github/scripts/seed_dev_orders_reread_driver.py > .github/scripts/seed_dev_orders_reread_driver.py
env -u INTAKE_TEST_DATABASE_URL .venv/bin/python -m pytest -rs tests/integration/test_seed_dev_orders_reread.py \
  -k "changes_after or outgrows"
git checkout HEAD -- .github/scripts/seed_dev_orders_reread_driver.py
# 更早的反例與規劃比對：修正前的 driver
git show 2a4a388bb41fd2c2cdaa8020bb5bb7bcb0addb1b:.github/scripts/seed_dev_orders_reread_driver.py > /tmp/old_driver.py
# 第 8 節的比對內容先存成 /tmp/compare_plans.py
PYTHONPATH=. .venv/bin/python /tmp/compare_plans.py \
  /tmp/old_driver.py .github/scripts/seed_dev_orders_reread_driver.py
cp /tmp/old_driver.py .github/scripts/seed_dev_orders_reread_driver.py
env -u INTAKE_TEST_DATABASE_URL .venv/bin/python -m pytest -rs tests/integration/test_seed_dev_orders_reread.py \
  -k "proof_day or every_reviewed"
```

本次執行沒有另建 git worktree，而是從兩個工作樹複製同樣的目錄到暫存目錄；driver 與測試檔已逐位元組核對，與工具提交相同。

**送審收據的組成**：卡片宣告的兩個驗證指令需要工具分支的檔案，單獨在本文件提交上無法執行。所以送審前再用 `task_verification.py` 在上述暫存目錄執行同樣的指令，其 git HEAD 指向本文件提交，工作目錄疊加工具提交的檔案；pytest 以 `PYTEST_ADDOPTS="-n 4"` 平行執行，選取的測試不變。因此送審收據綁定的 SHA 是文件提交，實際受測的工具是第 1 節的提交。

## 6. 接回第 5 節

1. **獨立審查**：同一位審查者核對工具提交與本文件 PR 的提交。
2. **Ops 開立並合併工具 PR**。合併只觸發離線檢查，不連線。開立前再讀回一次遠端 SHA：

   ```bash
   gh pr create --repo alfloop-dev/odayplus --draft --base seed-dev-data-backfill \
     --head fix/seed-dev-orders-reread-daily-recovery-261227 \
     --title "ODP-DEV-ORDER-DAY-RECOVERY-261227: settle a proof day with one reread" \
     --body "SIMULATED data only. Step 58: a day cut off several times is settled by one reread of that day. Merging only runs the offline check. Evidence: docs/evidence/runtime/ODP-DEV-ORDER-DAY-RECOVERY-261227 on dev."
   ```
3. **步驟 23 至 57 不必等這次合併**，兩版的行為相同。依 Actions 紀錄，步驟 1 至 22 已完成，下一步是 23。
4. **步驟 58** 建議在新版合併後執行。目前已合併的 `a3a30d6013` 在同一天被切斷兩次時會停住；只切斷一次時可以復原，但沒有內容判定：來源訂單若已改變，會先改變訂單時間，之後才拒絕結清。
5. 每次 `reread` 都要有適用的核准。復原也是核准結清，理由要涵蓋列出的每一筆 run。

## 7. 限制

- 內容判定只用於步驟 58 的**復原**。步驟 1 至 57 與沒有中斷的步驟 58 沿用原行為：來源內容若已改變，要到寫入後才由第 6 節差異發現並停止。
- 判定時會讀取資料庫中已載入的內容，之後才投影。這段期間不受其他寫入影響，靠的是既有的排程互斥與其他 job 檢查，本卡沒有另外加鎖。
- 內容無法重現時仍然無法復原，這項核對沒有放寬。
- 多天復原若停在兩天之間，`PAUSED` 印出的仍是原本整串 run id。直接照填會在寫入前被拒絕，並印出剩下的正確內容。這是既有行為，本卡沒有改。
- 未在本機驗證：真正的 Mongo、Cloud SQL、GitHub 的取消與排隊，以及 dev 的實際內容。

## 8. 新舊版規劃比對

一次性檢查，不屬於工具，也沒有加入工具分支。只在記憶體中呼叫兩版的 `writes_for`，不連線。

<details><summary><code>compare_plans.py</code></summary>

```python
"""Old vs new driver: same rereads or refusal for steps 1-57; step 58 one day read once. SIMULATED."""
import importlib.util, itertools, os, sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
old_path, new_path = sys.argv[1:3]
def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path); m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m; spec.loader.exec_module(m); return m
old, new = load("old_driver", old_path), load("new_driver", new_path)
S = ("RUNNING", "FAILED", "RECONCILIATION_FAILED"); started = datetime(2026, 12, 24, tzinfo=UTC)
for n in old.APPROVAL_INPUTS: os.environ[n] = "2026-01-01T00:00:00+00:00"
def row(status, key, w): return dict(status=status, partition_key=key, window_start=w[0], window_end=w[1], started_at=started, needs_approval=True)
def outcome(m, step, runs, settled, cut):
    os.environ["RECOVER_RUN_ID"] = ",".join(cut)
    state = m.State(runs=runs, settled=frozenset(settled), proven=frozenset(), originals={}, clocks={}, approvals={})
    try: return [(w.start, w.end, w.partition_days, w.settle, w.targets) for w in m.writes_for(step, state)]
    except m.Refused as e: return str(e)
count, differ, last = 0, [], Counter()
plans = list(zip(old.load_plan(), new.load_plan(), strict=True))
for a, b in plans:
    assert repr(a) == repr(b)
    windows = new.windows_of(b)
    choice = [windows[0], windows[-1]] if b.number == 58 else windows
    for n in (0, 1, 2, 3):
        for combo in itertools.combinations_with_replacement(list(itertools.product(S, choice, (False, True))), n):
            for original_settled in ((False, True) if b.kind == "approved_settlement" else (False,)):
                runs = {r: row("FAILED", "x", (b.start, b.end)) for r in b.settles} if b.kind == "approved_settlement" else {}
                settled = set(runs) if original_settled else set()
                cut = []
                for i, (s, w, done) in enumerate(combo):
                    runs[f"cut{i}"] = row(s, "x", w); settled |= {f"cut{i}"} if done else set()
                    cut.append(f"cut{i}")
                if b.number == 58:  # a day with nothing unsettled is not pending
                    pending = {runs[c]["window_start"] for c in cut if c not in settled}
                    cut = [c for c in cut if runs[c]["window_start"] in pending]
                x, y = outcome(old, a, runs, settled, cut), outcome(new, b, runs, settled, cut)
                count += 1
                if b.number != 58:
                    if x != y: differ.append((b.number, combo, x, y))
                elif cut:
                    assert not isinstance(y, str), y
                    assert all((e - s).days == 1 and (s, e) in windows for s, e, *_ in y)
                    assert sorted(r for w in y for r in w[3]) == sorted(cut) and len({w[0] for w in y}) == len(y) == len(pending)
                    last["old refused" if isinstance(x, str) else "old same" if x == y else "old other"] += 1
                else: assert x == y
print(f"compared {count} plans; steps 1-57 different: {len(differ)}; step 58: {dict(last)}")
sys.exit(bool(differ))
```

</details>

## 9. 完整本機輸出

各程序的收據：

```text
final0 exit=0 start=2026-12-27T00:33:28Z end=2026-12-27T00:43:06Z tests=29
final1 exit=0 start=2026-12-27T00:33:28Z end=2026-12-27T00:46:58Z tests=30
final2 exit=0 start=2026-12-27T00:33:28Z end=2026-12-27T00:42:24Z tests=29
final3 exit=0 start=2026-12-27T00:33:28Z end=2026-12-27T00:42:50Z tests=29
before exit=1 start=2026-12-27T00:19:57Z end=2026-12-27T00:24:35Z
```

<details><summary>第二版 <code>56a871f213</code>：117 項</summary>

```text
PASSED test_order_run_settlement.py::test_a_32_day_reread_recovers_an_interrupted_whole_month_reread[FAILED]
PASSED test_order_run_settlement.py::test_a_32_day_reread_recovers_an_interrupted_whole_month_reread[RECONCILIATION_FAILED]
PASSED test_order_run_settlement.py::test_a_32_day_reread_recovers_an_interrupted_whole_month_reread[RUNNING]
PASSED test_order_run_settlement.py::test_a_run_whose_content_is_not_reproduced_stays_unsettled
PASSED test_order_run_settlement.py::test_a_settlement_ends_when_the_run_or_its_proof_changes
PASSED test_order_run_settlement.py::test_running_quarantined_or_uncovered_runs_stay_unsettled
PASSED test_order_run_settlement.py::test_runs_listed_together_are_settled_all_or_none
PASSED test_order_run_settlement.py::test_settlement_options_are_checked_before_any_read
PASSED test_order_run_settlement.py::test_stranded_runs_block_forecast_until_each_is_reread_and_approved
PASSED test_order_run_settlement.py::test_the_dev_reread_plan_settles_every_recorded_dev_run
PASSED test_seed_dev_orders_reread.py::test_a_cancelled_reread_that_projected_new_orders_needs_recovery
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[22-FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[22-RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[22-RUNNING]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[24-FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[24-RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[24-RUNNING]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[53-FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[53-RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[53-RUNNING]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[54-FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[54-RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_approved_step_is_recovered[54-RUNNING]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_whole_month_step_is_recovered[FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_whole_month_step_is_recovered[RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_cut_off_whole_month_step_is_recovered[RUNNING]
PASSED test_seed_dev_orders_reread.py::test_a_day_that_outgrows_one_batch_after_the_count_is_refused_before_any_load
PASSED test_seed_dev_orders_reread.py::test_a_failed_step_stops_the_plan_and_can_be_resumed[cancelled]
PASSED test_seed_dev_orders_reread.py::test_a_failed_step_stops_the_plan_and_can_be_resumed[error]
PASSED test_seed_dev_orders_reread.py::test_a_killed_reread_needs_an_approved_recovery[approved]
PASSED test_seed_dev_orders_reread.py::test_a_killed_reread_needs_an_approved_recovery[plain]
PASSED test_seed_dev_orders_reread.py::test_a_plain_step_killed_twice_can_be_recovered
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[FAILED+FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[FAILED+RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[FAILED+RUNNING]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RECONCILIATION_FAILED+FAILED+RUNNING+RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RECONCILIATION_FAILED+FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RECONCILIATION_FAILED+RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RECONCILIATION_FAILED+RUNNING]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RUNNING+FAILED+RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RUNNING+FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RUNNING+RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RUNNING+RUNNING]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_recovery_that_is_cut_off_itself_can_be_recovered[FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_recovery_that_is_cut_off_itself_can_be_recovered[RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_recovery_that_is_cut_off_itself_can_be_recovered[RUNNING]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled[changed-earlier-order]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled[changed]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled[deleted]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled[not-reproduced]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled[quarantined]
PASSED test_seed_dev_orders_reread.py::test_a_proof_day_with_a_recent_running_reread_waits
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[approved-FAILED-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[approved-FAILED-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[approved-RECONCILIATION_FAILED-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[approved-RECONCILIATION_FAILED-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[approved-RUNNING-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[approved-RUNNING-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[month-FAILED-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[month-FAILED-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[month-RECONCILIATION_FAILED-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[month-RECONCILIATION_FAILED-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[month-RUNNING-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[month-RUNNING-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[plain-FAILED-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[plain-FAILED-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[plain-RECONCILIATION_FAILED-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[plain-RECONCILIATION_FAILED-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[plain-RUNNING-longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_cut_off_in_any_state_can_be_recovered[plain-RUNNING-own-window]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_that_is_killed_itself_can_be_recovered[cut-off-run]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_that_is_killed_itself_can_be_recovered[own-run]
PASSED test_seed_dev_orders_reread.py::test_a_recovery_that_pauses_between_two_proof_days_continues
PASSED test_seed_dev_orders_reread.py::test_a_recovery_that_pauses_halfway_continues_with_the_same_recover_run_id
PASSED test_seed_dev_orders_reread.py::test_a_rejected_backfill_call_still_reports_section_6
PASSED test_seed_dev_orders_reread.py::test_a_settled_proof_day_that_is_cut_off_again_lists_every_run_again[FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_settled_proof_day_that_is_cut_off_again_lists_every_run_again[RECONCILIATION_FAILED]
PASSED test_seed_dev_orders_reread.py::test_a_settled_proof_day_that_is_cut_off_again_lists_every_run_again[RUNNING]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[FAILED+RECONCILIATION_FAILED-approved]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[FAILED+RECONCILIATION_FAILED-plain]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[FAILED+RUNNING-approved]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[FAILED+RUNNING-plain]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+FAILED-approved]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+FAILED-plain]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+RECONCILIATION_FAILED-approved]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+RECONCILIATION_FAILED-plain]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+RUNNING+RECONCILIATION_FAILED-approved]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+RUNNING+RECONCILIATION_FAILED-plain]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+RUNNING-approved]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RECONCILIATION_FAILED+RUNNING-plain]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RUNNING+RECONCILIATION_FAILED-approved]
PASSED test_seed_dev_orders_reread.py::test_a_step_cut_off_several_times_is_recovered[RUNNING+RECONCILIATION_FAILED-plain]
PASSED test_seed_dev_orders_reread.py::test_a_whole_month_recovery_killed_itself_can_be_recovered[longer-window]
PASSED test_seed_dev_orders_reread.py::test_a_whole_month_recovery_killed_itself_can_be_recovered[own-window]
PASSED test_seed_dev_orders_reread.py::test_a_whole_month_recovery_yields_between_its_rereads_and_continues
PASSED test_seed_dev_orders_reread.py::test_a_whole_month_step_that_failed_empty_is_just_run_again
PASSED test_seed_dev_orders_reread.py::test_an_order_that_changes_after_the_checks_is_refused_before_any_load[loaded-earlier-before-the-cli]
PASSED test_seed_dev_orders_reread.py::test_an_order_that_changes_after_the_checks_is_refused_before_any_load[loaded-earlier-before-the-read]
PASSED test_seed_dev_orders_reread.py::test_an_order_that_changes_after_the_checks_is_refused_before_any_load[projected-by-a-cut-off-run-before-the-cli]
PASSED test_seed_dev_orders_reread.py::test_an_order_that_changes_after_the_checks_is_refused_before_any_load[projected-by-a-cut-off-run-before-the-read]
PASSED test_seed_dev_orders_reread.py::test_an_order_that_changes_after_the_read_does_not_reach_the_pipeline
PASSED test_seed_dev_orders_reread.py::test_any_section_6_difference_fails_the_step
PASSED test_seed_dev_orders_reread.py::test_configuration_and_redaction
PASSED test_seed_dev_orders_reread.py::test_dev_code_that_cannot_recover_a_whole_month_is_refused_before_any_access
PASSED test_seed_dev_orders_reread.py::test_every_reviewed_step_plans_a_recovery_the_cli_accepts_or_refuses
PASSED test_seed_dev_orders_reread.py::test_gate_refuses_while_any_other_order_job_is_active
PASSED test_seed_dev_orders_reread.py::test_merging_registers_the_workflow_without_reaching_dev
PASSED test_seed_dev_orders_reread.py::test_other_jobs_the_stop_tag_and_the_time_budget_hold_steps_back
PASSED test_seed_dev_orders_reread.py::test_plan_runs_in_order_resumes_and_skips_completed_steps
PASSED test_seed_dev_orders_reread.py::test_restore_inserts_exactly_the_deleted_orders_once
PASSED test_seed_dev_orders_reread.py::test_restore_writes_nothing_when_any_precondition_differs
PASSED test_seed_dev_orders_reread.py::test_reviewed_plan_uses_taipei_days_and_fits_the_limits
PASSED test_seed_dev_orders_reread.py::test_section_6_accepts_only_the_approvals_of_this_reread
PASSED test_seed_dev_orders_reread.py::test_two_proof_days_cut_off_twice_take_one_reread_each
PASSED test_seed_dev_orders_reread.py::test_writes_are_refused_before_any_access_without_explicit_approval[gate]
PASSED test_seed_dev_orders_reread.py::test_writes_are_refused_before_any_access_without_explicit_approval[reread]
PASSED test_seed_dev_orders_reread.py::test_writes_are_refused_before_any_access_without_explicit_approval[restore]
```

</details>

<details><summary>反例，第一版 driver <code>7d8177d9ce</code>：6 項</summary>

```text
FAILED test_seed_dev_orders_reread.py::test_a_day_that_outgrows_one_batch_after_the_count_is_refused_before_any_load
FAILED test_seed_dev_orders_reread.py::test_an_order_that_changes_after_the_checks_is_refused_before_any_load[loaded-earlier-before-the-cli]
FAILED test_seed_dev_orders_reread.py::test_an_order_that_changes_after_the_checks_is_refused_before_any_load[loaded-earlier-before-the-read]
FAILED test_seed_dev_orders_reread.py::test_an_order_that_changes_after_the_checks_is_refused_before_any_load[projected-by-a-cut-off-run-before-the-cli]
FAILED test_seed_dev_orders_reread.py::test_an_order_that_changes_after_the_checks_is_refused_before_any_load[projected-by-a-cut-off-run-before-the-read]
FAILED test_seed_dev_orders_reread.py::test_an_order_that_changes_after_the_read_does_not_reach_the_pipeline
```

前 4 項的第 6 節差異相同，run 與訂單 id 每次執行都不同：

```text
"new_unsettled_runs": 1, "targets_still_unsettled": 3, "original_runs_changed": 0, "order_clocks_changed": 1, "approvals_changed": 0
```

</details>

<details><summary>更早的反例，修正前的 driver <code>2a4a388bb4</code>（2026-12-26 執行，本次未重跑）：26 項</summary>

```text
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[FAILED+FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[FAILED+RECONCILIATION_FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[FAILED+RUNNING]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RECONCILIATION_FAILED+FAILED+RUNNING+RECONCILIATION_FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RECONCILIATION_FAILED+FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RECONCILIATION_FAILED+RECONCILIATION_FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RECONCILIATION_FAILED+RUNNING]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RUNNING+FAILED+RECONCILIATION_FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RUNNING+FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RUNNING+RECONCILIATION_FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day[RUNNING+RUNNING]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_recovery_that_is_cut_off_itself_can_be_recovered[FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_recovery_that_is_cut_off_itself_can_be_recovered[RECONCILIATION_FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_recovery_that_is_cut_off_itself_can_be_recovered[RUNNING]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled[changed-earlier-order]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled[changed]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled[deleted]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled[not-reproduced]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled[quarantined]
FAILED test_seed_dev_orders_reread.py::test_a_proof_day_with_a_recent_running_reread_waits
FAILED test_seed_dev_orders_reread.py::test_a_recovery_that_pauses_between_two_proof_days_continues
FAILED test_seed_dev_orders_reread.py::test_a_settled_proof_day_that_is_cut_off_again_lists_every_run_again[FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_settled_proof_day_that_is_cut_off_again_lists_every_run_again[RECONCILIATION_FAILED]
FAILED test_seed_dev_orders_reread.py::test_a_settled_proof_day_that_is_cut_off_again_lists_every_run_again[RUNNING]
FAILED test_seed_dev_orders_reread.py::test_every_reviewed_step_plans_a_recovery_the_cli_accepts_or_refuses
FAILED test_seed_dev_orders_reread.py::test_two_proof_days_cut_off_twice_take_one_reread_each
```

</details>
