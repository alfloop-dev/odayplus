# PR #2135 首次離列原因，與 CI 取碼停滯的處理

- 任務：`DEV-FIX-B9096CBE5D9E2125`，共用問題 `ci-checkout-stall-abort`
- 原卡：`DEV-FIX-CDD3CDB9AF819873`
- 查證時間：2026-12-25 14:15Z 至 15:05Z。時間皆為 UTC，取自 GitHub 時間軸與 Actions 紀錄。

## 結論

1. **PR #2135 首次離列是既有測試競態造成。** 失敗的是 Listing 版面的瀏覽器測試，不是治理頁測試，也不是取碼停滯或等執行機逾時。PR #2135 不需退修。這個競態還沒有 PR 修。
2. **取碼停滯的假設只成立一半。** 低速中止有效，能讓停住的取碼提早失敗。但 `actions/checkout` 的既有重試不會接手，因為停滯發生在 `git checkout`，而重試只包住 `git fetch`。只設環境變數，工作仍會失敗，只是失敗得比較快。
3. **建議作法：** 低速中止設為 1000 B/s、120 秒，並在失敗時再執行一次同樣的取碼步驟。本機驗證可行，尚未在 GitHub Actions 上執行。

## 一、PR #2135 離列

### 時間軸

| 事件 | 時間 | 原因 | 合併群組 |
|---|---|---|---|
| 入列 | 11:02:38Z | | |
| 移出 | 14:04:42Z | `failed_checks` | `cb167237be455318fcb926440b0d57ed69cddbfb` |
| 入列 | 14:10:31Z | | 15:04Z 時檢查中，群組 `7b15f199baeaabdc756dade5ac0e9d1a73e7da1d` |

移出的執行者是 `github-merge-queue`，不是人工。群組的兩個父提交是 `11744e7689059ccd354dbd5ed90b3f426fcf6128`（dev）與 `58d0f4eb0599cbfac76c3f8281fb8316f31e7259`（核准版本），群組裡沒有其他 PR。

### 首個失敗步驟

| 項目 | 值 |
|---|---|
| CI run | 51789976117，attempt 1 |
| job | 160113050036，`product-e2e-gate` |
| 排隊 | 1261 秒（13:19:19Z 至 13:40:20Z） |
| 執行 | 1448 秒（13:40:20Z 至 14:04:28Z），上限 45 分鐘，沒有逾時 |
| 取碼步驟 | 12 秒，成功 |
| 首個失敗步驟 | 步驟 20 `Run product E2E dev merge gate`，13:52:03Z 至 14:04:19Z |

這是該 run 唯一失敗的 job。瀏覽器測試 129 通過、1 失敗：

```text
tests/e2e/operator-shell-layout.spec.ts:794  Listing inbox filters stay on one compact row
  :1201  expect(listings.workspaceText).toBe(radar.workspaceText)
  - 尚未取得
  - 照片與更新歷程讀取中…
  + 無圖
  + 尚無照片來源紀錄（PHOTO_SOURCE_MISSING）
```

### 判定：既有測試競態

測試先開 `tab=radar`，再開 `tab=listings`，要求兩頁文字完全相同。它等表格與字型就緒，但沒等照片與更新歷程載完。失敗那次的 Playwright trace 顯示順序如下：

| 事件 | trace 時間（毫秒） |
|---|---|
| radar 頁送出 `L-2024/history` 請求 | 471887.7 |
| 測試擷取 radar 頁文字 | 471984.8 |
| history 回應完成 | 約 472024.4 |

擷取早了約 40 毫秒，所以存到「讀取中」。listings 頁擷取時已載完，兩者因此不同。

PR #2135 只改 `GovernanceWorkspace.test.tsx` 與 `AuthenticatedOperatorBootstrapPersona.test.tsx`，沒有碰這個測試或 `ListingPhotoHistory.tsx`。治理頁測試沒有失敗，所以不附治理頁的重現。

| 對照 PR | 是否涵蓋 |
|---|---|
| #2140（等執行機、E2E 拆分） | 否 |
| #2145（人工補件 `QueryCanceled`） | 否 |
| #2130（任務中心測試） | 否。同類問題，不同檔案 |
| #2134 | 否。改了同一個測試檔，但不是這一段 |

**待開卡：** 在 `tests/e2e/operator-shell-layout.spec.ts` 擷取 `workspaceText` 之前，先等「照片與更新歷程讀取中…」消失。PR #2134 正持有同一檔案，應在它合併後再改。未修之前，任何群組都可能再因此離列，包括 PR #2135 的第 2 次入列。這項修改沒有在本卡實作或測試。

## 二、取碼停滯

### 抽樣

- 範圍：`ci.yml` 最近 200 個已完成的 run，建立於 12-24 03:05Z 至 12-25 13:35Z，含重跑共 202 個 attempt。
- 總數：4207 次 `actions/checkout` 步驟，不含排隊時間。仍在執行的 run 沒有納入。

| 耗時 | 次數 |
|---|---|
| 未滿 15 秒 | 3180 |
| 15 至 30 秒 | 927 |
| 30 至 60 秒 | 93 |
| 60 至 120 秒 | 1（105 秒） |
| 120 至 300 秒 | 0 |
| 300 秒以上 | 6 |

中位數 13 秒，第 99 百分位 35 秒。這是約 35 小時內的觀察，不能當成長期發生率。

六次停滯都安靜在同一個指令 `git checkout`，沒有一次在 `git fetch`：

| job | 名稱 | run | 最長無輸出 | 結果 |
|---|---|---|---|---|
| 159971501669 | `product-e2e-gate` | 51747068759 | 1887 秒 | 取碼最後成功，job 之後撞上 45 分鐘上限 |
| 160018372016 | `orchestrator-shard (ai-status)` | 51759696563 | 897 秒 | 15 分鐘逾時 |
| 160082326183 | `orchestrator-shard (dispatch-policy)` | 51780933958 | 897 秒 | 15 分鐘逾時 |
| 159948214958 | `orchestrator-shard (tooling)` | 51739898228 | 898 秒 | 15 分鐘逾時 |
| 159969570258 | `orchestrator` | 51745650680 | 598 秒 | 10 分鐘逾時 |
| 160058929706 | `product-lint-unit (lint)` | 51772964572 | 972 秒 | 取碼最後成功，job 通過 |

以上皆為 attempt 1。停住的是 GitHub 服務、執行機還是中間網路，紀錄看不出來，標為**未知**。

### 為什麼既有重試接不住

依 `actions/checkout` v4.4.0（`11d5960a326750d5838078e36cf38b85af677262`，與上述 CI 紀錄使用的 SHA 相同）：

| 問題 | 答案 | 位置 |
|---|---|---|
| 環境變數會傳到 git 嗎 | 會。`execGit` 複製整個 `process.env` | `src/git-command-manager.ts` `execGit` |
| `git fetch` 失敗會重試嗎 | 會。最多 3 次，間隔 10 至 20 秒 | 同檔 `fetch`、`src/retry-helper.ts` |
| `git checkout` 失敗會重試嗎 | **不會**。直接呼叫 `execGit` | 同檔 `checkout` |

設了 sparse checkout 時，action 用 `--filter=blob:none` 抓取，檔案內容留到 `git checkout` 才下載。大量傳輸因此落在沒有重試的那一段。Git 2.56.1（執行機版本）的 `http.maxRetries` 也只處理 HTTP 429，幫不上忙。

### 本機重現

用真正的 action 程式連到本機虛構 Git 服務。服務送出部分資料後停止傳輸。除了情境 9，低速設定都是 1000 B/s、8 秒，以縮短測試。

| 情境 | 結果 |
|---|---|
| 1 無設定，`git checkout` 停滯 | 45 秒後仍卡住，由外層終止 |
| 2 有設定，`git checkout` 停滯一次 | 11.9 秒失敗，**沒有重試** |
| 3 有設定，`git fetch` 停滯一次 | 既有重試接手，27.4 秒成功 |
| 4 有設定，`git checkout` 停滯一次，再執行一次步驟 | 第 1 次 12.1 秒失敗，第 2 次 1.0 秒成功 |
| 5 有設定，持續以 4000 B/s 傳輸約 25 秒 | 33.3 秒成功，沒有誤中止 |
| 6 有設定，停 5 秒後恢復 | 成功，沒有誤中止 |
| 7 有設定，持續以 400 B/s 傳輸 | 11.6 秒中止，符合門檻定義 |
| 8 有設定，每次都停滯 | 兩次都失敗，不會無限重試 |
| 9 建議值 1000 B/s、120 秒 | 第 1 次 124.5 秒失敗，第 2 次 3.9 秒成功 |

成功的情境都核對了 HEAD 正確、工作樹乾淨，並原樣執行 `ci.yml` 的「Prove protected path stayed out of checkout」，全部通過。情境 9 另以 PR #2140 的完整檔案樹跑過一次，同樣是第 1 次 125.5 秒失敗、第 2 次 20.6 秒成功。

輸出節錄：

```text
[1 no-limit, checkout stalls]
  run 1: exit=HUNG 45.0s
  server saw: fetch blobs*
[4 limit, checkout stalls once, second step]
  run 1: exit=1 12.1s
    error: RPC failed; curl 28 Operation too slow. Less than 1000 bytes/sec transferred the last 8 seconds
    fatal: could not fetch <sha> from promisor remote
  run 2: exit=0 1.0s
    ::warning::Unable to clean or reset the repository. The repository will be recreated instead.
  HEAD matches=True clean=True
  protected-path proof exit=0
  server saw: fetch blobs* fetch blobs
```

`blobs*` 是被停住的檔案內容下載。

### 門檻依據

- **120 秒：** 抽樣中正常取碼最長的安靜時間是 95 秒（job 160080263997，全歷史 `git fetch`，之後成功）。設 60 秒可能誤中止這種情況。六次停滯都超過 590 秒，120 秒能分開兩者。
- **1000 B/s：** 要連續 120 秒低於此速度才中止，相當於兩分鐘傳不到約 120 KB。
- **工作上限不變：** 最短的是 `change-scope` 的 5 分鐘。停滯一次約花 125 秒，再加一次正常取碼，仍在上限內。若連續停滯兩次，該工作仍會失敗。

### 限制

- 本機 Git 是 2.43.0，執行機是 2.56.1。已核對 2.56.1 的 `http.c` 仍讀取這兩個變數並交給 curl，但沒有用該版本實跑。
- 低速中止管不到 TLS 交握。本機對不回應的端點測試，由 curl 內建上限在 300 秒中止。六次停滯都遠超過 300 秒，所以不像是停在這一段；這是推論。
- 重試是由探針在同一工作目錄連續執行兩次 action 來模擬。`continue-on-error` 與 `if` 由 GitHub 執行的部分沒有實跑。

## 三、`ci.yml` 的最小修改（未套用）

以 PR #2140 核准版本 `51d739cfd866502ef5f2a1dcdafd14261da49920` 為準。14 個取碼步驟都改成下列形式，`with` 內容照抄該工作原有的值：

```yaml
      - uses: actions/checkout@v4
        id: checkout
        continue-on-error: true
        env:
          GIT_HTTP_LOW_SPEED_LIMIT: "1000"
          GIT_HTTP_LOW_SPEED_TIME: "120"
        with: # 原有內容不變

      - name: Retry checkout after an aborted transfer
        if: ${{ steps.checkout.outcome == 'failure' }}
        uses: actions/checkout@v4
        env:
          GIT_HTTP_LOW_SPEED_LIMIT: "1000"
          GIT_HTTP_LOW_SPEED_TIME: "120"
        with: # 與上一步相同
```

位置（該版本行號）：43、258、529、674、880、1160、1295、1426、1571、1715、1910、2114、2366、2500。

環境變數必須放在步驟層。`tests/tooling/test_ci_product_parallel.py` 的 `INHERITED_EXECUTION_ENV` 禁止在 workflow 或 job 層設 `GIT_*`。

### 受保護路徑檢查不受影響

- 取碼前的 Git 版本檢查與取碼後的證明步驟都不改，仍然必定執行。第 2 次取碼也失敗時，工作直接失敗。
- 第 2 次執行會重建倉庫，sparse 規則不會重複附加。情境 4 與 9 的證明步驟通過，確認了這點。
- 兩個步驟的 `with` 必須完全相同，由測試強制。

不採用的作法：讓 `git fetch` 一次抓完所有檔案內容，雖可用到既有重試，但會改掉 `blob:none`，被證明步驟與「filter override」測試拒絕。

### 直接套用

在合併後的工作樹執行 `python3 apply_retry.py .github/workflows/ci.yml`。取碼步驟數不是 14 時會停止：

```python
import re, sys
path = sys.argv[1]; text = open(path).read()
SPEED = '        env:\n          GIT_HTTP_LOW_SPEED_LIMIT: "1000"\n          GIT_HTTP_LOW_SPEED_TIME: "120"\n'
def pair(m):
    body = m[1]
    return ("      # A stalled transfer aborts after 120 s; the action retries fetch but not\n"
            "      # `git checkout`, which downloads the file bodies, so run it once more.\n"
            "      - uses: actions/checkout@v4\n        id: checkout\n        continue-on-error: true\n" + SPEED + body +
            "\n      - name: Retry checkout after an aborted transfer\n"
            "        if: ${{ steps.checkout.outcome == 'failure' }}\n        uses: actions/checkout@v4\n" + SPEED +
            re.sub(r"(?m)^ {10}#.*\n", "", body))
text, n = re.subn(r"      - uses: actions/checkout@v4\n(        with:\n(?: {10}.*\n)+)", pair, text)
assert n == 14, n
open(path, "w").write(text)
```

對應的測試修改：

```diff
diff --git a/tests/tooling/test_ci_orchestrator_parallel.py b/tests/tooling/test_ci_orchestrator_parallel.py
index 6ef1c2a558..03ce413bf7 100644
--- a/tests/tooling/test_ci_orchestrator_parallel.py
+++ b/tests/tooling/test_ci_orchestrator_parallel.py
@@ -186,7 +186,9 @@ def test_every_shard_keeps_the_former_runner_contract(ci_workflow: dict[str, Any
     order = [step.get("name") for step in job["steps"]]
     assert order.index("Install dependencies") < order.index(CHROMIUM_STEP) < order.index(ORCHESTRATOR_TEST_STEP)
     conditions = {step.get("if") for step in job["steps"] if "if" in step and step.get("name") != CHROMIUM_STEP}
-    assert conditions == {GOVERNANCE_SHARD_CONDITION}
+    retry = "${{ steps.checkout.outcome == 'failure' }}"
+    assert conditions == {GOVERNANCE_SHARD_CONDITION, retry}
+    assert [step.get("name") for step in job["steps"] if step.get("if") == retry] == ["Retry checkout after an aborted transfer"]
     assert GOVERNANCE_SHARD_CONDITION.split("'")[1] in shards
     governed = [step.get("name") for step in job["steps"] if step.get("if") == GOVERNANCE_SHARD_CONDITION]
     assert "Enforce product and development code boundaries" in governed
diff --git a/tests/tooling/test_ci_product_parallel.py b/tests/tooling/test_ci_product_parallel.py
index bc17b91665..ee3e7a191b 100644
--- a/tests/tooling/test_ci_product_parallel.py
+++ b/tests/tooling/test_ci_product_parallel.py
@@ -1488,7 +1488,8 @@ def assert_e2e_checks_run_exactly_once(jobs: dict[str, Any]) -> None:
         # The lane is its bootstrap and then exactly these steps.
         assert names[names.index(E2E_BOOTSTRAP_STEP) + 1:] == expected, lane
         for step in jobs[lane]["steps"]:
-            assert step.get("continue-on-error", False) is False, step.get("name")
+            # Only the first checkout may fail; the protected checkout rules pin its retry.
+            assert step.get("id") == "checkout" or step.get("continue-on-error", False) is False, step.get("name")
             if str(step.get("name")).startswith(("Verify ", "Build ", "Run ")):
                 assert "if" not in step, step.get("name")
             if str(step.get("name")).startswith(("Preserve ", "Collect ")):
@@ -1508,14 +1509,14 @@ def test_e2e_checks_run_exactly_once_across_the_lanes(ci_workflow: dict[str, Any
 
 
 @pytest.mark.parametrize(("label", "mutate"), [
-    ("check dropped", lambda jobs: jobs[E2E_SUPPLEMENTAL_LANE]["steps"].pop(7)),
+    ("check dropped", lambda jobs: jobs[E2E_SUPPLEMENTAL_LANE]["steps"].pop(8)),
     ("diagnostics dropped", lambda jobs: jobs[E2E_SUPPLEMENTAL_LANE]["steps"].pop()),
     ("check repeated in the other lane", lambda jobs: jobs[E2E_ACCEPTANCE_LANE]["steps"].append(
-        deepcopy(jobs[E2E_SUPPLEMENTAL_LANE]["steps"][7]))),
+        deepcopy(jobs[E2E_SUPPLEMENTAL_LANE]["steps"][8]))),
     ("gate repeated in the check", lambda jobs: jobs[E2E_CHECK]["steps"].insert(3, {"run": "make product-e2e-gate"})),
-    ("check emptied", lambda jobs: jobs[E2E_SUPPLEMENTAL_LANE]["steps"][7].update(run="true")),
-    ("check tolerated", lambda jobs: jobs[E2E_ACCEPTANCE_LANE]["steps"][8].update({"continue-on-error": True})),
-    ("check made conditional", lambda jobs: jobs[E2E_SUPPLEMENTAL_LANE]["steps"][9].update({"if": "failure()"})),
+    ("check emptied", lambda jobs: jobs[E2E_SUPPLEMENTAL_LANE]["steps"][8].update(run="true")),
+    ("check tolerated", lambda jobs: jobs[E2E_ACCEPTANCE_LANE]["steps"][9].update({"continue-on-error": True})),
+    ("check made conditional", lambda jobs: jobs[E2E_SUPPLEMENTAL_LANE]["steps"][10].update({"if": "failure()"})),
 ])
 def test_e2e_check_ownership_rejects_omission_or_duplicate(
     ci_workflow: dict[str, Any], label: str, mutate: Any,
@@ -1797,6 +1798,21 @@ def _inherited_execution_violations(here: str, workflow: dict[str, Any], job: di
     return violations
 
 
+CHECKOUT_RETRY_NAME = "Retry checkout after an aborted transfer"
+CHECKOUT_LOW_SPEED = {"GIT_HTTP_LOW_SPEED_LIMIT": "1000", "GIT_HTTP_LOW_SPEED_TIME": "120"}
+
+
+def _collapse_checkout_retry(here: str, steps: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
+    """Reduce ci.yml's exact checkout/retry pair to the one checkout the other rules judge."""
+    first, retry = [*steps[1:3], {}, {}][:2]
+    plain = {"uses": first.get("uses"), "with": first.get("with")}
+    if first != {**plain, "id": "checkout", "continue-on-error": True, "env": CHECKOUT_LOW_SPEED} or retry != {
+        **plain, "name": CHECKOUT_RETRY_NAME, "if": "${{ steps.checkout.outcome == 'failure' }}", "env": CHECKOUT_LOW_SPEED,
+    }:
+        return steps, [f"{here}: checkout must abort a stalled transfer and retry exactly once"]
+    return [steps[0], plain, *steps[3:]], []
+
+
 def protected_checkout_violations(name: str, workflow: dict[str, Any]) -> list[str]:
     """Every way a job could materialize the denied prefix, stated as a violation."""
     preflight_run, proof_run = reference_step_scripts()
@@ -1818,6 +1834,9 @@ def protected_checkout_violations(name: str, workflow: dict[str, Any]) -> list[s
             continue
         steps = job.get("steps", [])
         here = f"{name}:{job_name}"
+        if name == "ci.yml":
+            steps, retry_violations = _collapse_checkout_retry(here, steps)
+            violations.extend(retry_violations)
         if scoped:
             needs = job.get("needs", [])
             if "freeze-policy" not in ([needs] if isinstance(needs, str) else needs):
@@ -1918,6 +1937,7 @@ def test_every_existing_checkout_is_covered() -> None:
         jobs = (yaml.safe_load(path.read_text()) or {}).get("jobs") or {}
         count = sum(
             "actions/checkout" in str(step.get("uses", ""))
+            and not (path.name == "ci.yml" and step.get("name") == CHECKOUT_RETRY_NAME)
             for job in jobs.values()
             for step in (job.get("steps") or [])
         )
@@ -2014,6 +2034,30 @@ def test_pinned_refs_and_identity_assertions_are_all_the_jobs_that_declared_them
     assert set(IDENTITY_ASSERTIONS) <= set(CHECKOUT_REFS)
 
 
+@pytest.mark.parametrize(
+    ("label", "mutate"),
+    [
+        ("no abort", lambda s: s[1].pop("env")),
+        ("abort below the slowest normal fetch", lambda s: s[1]["env"].update({"GIT_HTTP_LOW_SPEED_TIME": "60"})),
+        ("first failure fatal", lambda s: s[1].pop("continue-on-error")),
+        ("no retry", lambda s: s.pop(2)),
+        ("retry always runs", lambda s: s[2].pop("if")),
+        ("retry failure ignored", lambda s: s[2].update({"continue-on-error": True})),
+        ("retry without abort", lambda s: s[2].pop("env")),
+        ("retry drops deny", lambda s: s[2]["with"].pop("sparse-checkout")),
+        ("both drop deny", lambda s: [step["with"].pop("sparse-checkout") for step in s[1:3]]),
+        ("proof skipped", lambda s: s[3].update({"if": "false"})),
+        ("third checkout", lambda s: s.insert(3, s[2])),
+    ],
+)
+def test_ci_checkout_retry_rejects_each_weakening(label: str, mutate: Any) -> None:
+    workflow = yaml.safe_load(yaml.safe_dump(load_pr_workflow("ci.yml")))
+    for job in set(workflow["jobs"]) - {"freeze-policy"}:
+        changed = yaml.load(yaml.dump(workflow, Dumper=yaml.SafeDumper), Loader=yaml.CSafeLoader)
+        mutate(changed["jobs"][job]["steps"])
+        assert any(f"ci.yml:{job}:" in item for item in protected_checkout_violations("ci.yml", changed)), (label, job)
+
+
 def _mutated(mutate: Any) -> list[str]:
     workflow = load_pr_workflow("tooling-scope-review-gate.yml")
     mutate(workflow["jobs"]["classify"]["steps"])
```

### 套用後的測試結果

在 `51d739cf` 的暫存複本套用上述修改，執行所有直接讀取 `ci.yml` 的測試檔，但不含需要資料庫的 `tests/integration/test_dev_smoke_provisioning.py`：

| 測試 | 結果 |
|---|---|
| `test_ci_product_parallel.py` | 339 項中 337 通過，2 項因分組規則禁止 `continue-on-error` 而失敗。修正後只重跑相關的 83 項，全部通過 |
| `test_ci_orchestrator_parallel.py` 等 5 個 tooling 檔 | 196 項全部通過 |
| 合併佇列、自動發布、部署、安全與 gate registry 等 8 個檔 | 663 項中 657 通過、6 失敗 |

最後一列的 6 項在未修改的版本上同樣失敗。它們是 `test_release_gate_registry.py` 2 項與 `test_supply_chain_security_gate.py` 4 項，與本機暫存複本的環境有關，例如沒有安裝 `node_modules`。這一列分兩次執行：第一次因本機時限停在 660 項，剩下 3 項由第二次補上。

最終版本沒有再從頭完整跑一次，接手者應以 CI 結果為準。新增的反例測試會逐一破壞 14 個工作的取碼設定，確認都會被擋下。

## 四、接回

在 `DEV-FIX-CDD3CDB9AF819873` 記錄：PR #2135 首次離列是既有的 Listing 版面測試競態，不是退修事由，並附本報告的 PR。

由 Supervisor 另行安排兩件事，兩者都還沒有負責的 PR：

1. PR #2134 合併後，修 `operator-shell-layout.spec.ts` 的擷取時機。
2. PR #2140 合併後，套用第三節的修改，並在實際 CI 確認。

先前的調查 PR #2144 已指出單次 `git checkout` 停滯，並建議中止加重試。本報告補上抽樣、action 的重試範圍、門檻與可套用的修改。

## 五、操作範圍

GitHub 只有讀取。沒有修改 `ci.yml`，沒有推送在列候選，沒有重跑或取消 CI，沒有手動入列，沒有部署，也沒有連線 Dev、Staging 或正式環境。候選修改只存在本機暫存複本。

## 六、審查者重跑

讀回離列事件與失敗步驟：

```bash
gh api graphql -f query='query{repository(owner:"alfloop-dev",name:"odayplus"){pullRequest(number:2135){timelineItems(first:50,itemTypes:[ADDED_TO_MERGE_QUEUE_EVENT,REMOVED_FROM_MERGE_QUEUE_EVENT]){nodes{... on AddedToMergeQueueEvent{createdAt} ... on RemovedFromMergeQueueEvent{createdAt reason beforeCommit{oid}}}}}}}'
gh api repos/alfloop-dev/odayplus/actions/jobs/160113050036 --jq '.steps[]|[.number,.name,.conclusion,.started_at,.completed_at]|@tsv'
```

重跑停滯與重試。需要 Node、Git、PyYAML，全程只連本機；情境 1 至 8 約 50 秒，情境 9 約 2 分鐘：

```bash
git clone -q --depth 1 --branch v4.4.0 https://github.com/actions/checkout "$ORCH_SCRATCH_DIR/action"
python3 "$ORCH_SCRATCH_DIR/probe.py" "$ORCH_SCRATCH_DIR/action" . 1 2 3 4 5 6 7 8
python3 "$ORCH_SCRATCH_DIR/probe.py" "$ORCH_SCRATCH_DIR/action" . 9
```

`probe.py`：

```python
"""Run the real actions/checkout bundle against a loopback Git server that stalls on demand.
usage: probe.py ACTION_DIR ODAYPLUS_GIT_DIR [case ...]   (actions/checkout v4.4.0 clone; any clone holding PIN)"""
import gzip, http.server, os, re, subprocess, sys, tempfile, threading, time
from pathlib import Path
import yaml

PIN = "51d739cfd866502ef5f2a1dcdafd14261da49920"  # approved PR #2140 head
ACTION, SOURCE = (os.path.abspath(p) for p in sys.argv[1:3])
def out(*args, **kw): return subprocess.run(args, check=True, capture_output=True, **kw).stdout
JOB = yaml.safe_load(out("git", "-C", SOURCE, "show", f"{PIN}:.github/workflows/ci.yml"))["jobs"]["orchestrator-shard"]["steps"]
RULES = "\n".join(JOB[1]["with"]["sparse-checkout"].splitlines()[:6])  # no frozen path active
PROOF = JOB[2]["run"]

def fixture():
    """A small repo: the real .orchestrator the proof imports, plus 100 kB that does not compress."""
    work = Path(tempfile.mkdtemp()); out("git", "init", "-qb", "main", work)
    out("tar", "x", "-C", work, input=out("git", "-C", SOURCE, "archive", PIN, ".orchestrator/worktree_cleanliness.py"))
    (work / "data.bin").write_bytes(os.urandom(100_000)); git = ("git", "-C", work, "-c", "user.name=t", "-c", "user.email=t@example.invalid")
    out(*git, "add", "-A"); out(*git, "commit", "-qm", "fixture")
    for key in ("allowFilter", "allowAnySHA1InWant"): out(*git, "config", f"uploadpack.{key}", "true")
    return str(work / ".git")

def server(repo, phase, mode, times, rate):
    left, hits = [times], []
    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *a): pass
        def git(self, args, data=b""):
            env = {**os.environ, "GIT_PROTOCOL": self.headers.get("Git-Protocol", "")}
            return subprocess.run(["git", "upload-pack", "--stateless-rpc", *args, repo], input=data, stdout=subprocess.PIPE, env=env).stdout
        def head(self, kind, size):
            self.send_response(200); self.send_header("Content-Type", f"application/x-git-upload-pack-{kind}")
            self.send_header("Content-Length", str(size)); self.end_headers()
        def do_GET(self):
            body = b"001e# service=git-upload-pack\n0000" + self.git(["--advertise-refs"])
            self.head("advertisement", len(body)); self.wfile.write(body)
        def do_POST(self):
            if self.headers.get("Transfer-Encoding") == "chunked":
                data = b""
                while n := int(self.rfile.readline(), 16): data += self.rfile.read(n); self.rfile.readline()
                self.rfile.readline()
            else: data = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get("Content-Encoding") == "gzip": data = gzip.decompress(data)
            now = "refs" if b"command=fetch" not in data else "fetch" if b"deepen" in data else "blobs"
            act = now == phase and left[0] > 0; hits.append(now + ("*" if act else ""))
            if act: left[0] -= 1
            body = self.git([], data); self.head("result", len(body))
            try:
                if not act: self.wfile.write(body)
                elif mode == "slow":
                    for i in range(0, len(body), rate // 4): self.wfile.write(body[i:i + rate // 4]); time.sleep(.25)
                else:  # send a little, then go silent: for good, or for `rate` seconds
                    cut = min(4096, len(body) // 2); self.wfile.write(body[:cut]); self.wfile.flush()
                    time.sleep(rate if mode == "pause" else 600); self.wfile.write(body[cut:])
            except OSError: pass
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H); s.daemon_threads = True
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s.server_port, hits

def checkout(port, ws, sha, low, cap):
    run = Path(tempfile.mkdtemp()); [(run / n).touch() for n in ("out", "state", "env", "path")]
    env = {"PATH": os.environ["PATH"], "HOME": str(run), "RUNNER_TEMP": str(run), "GITHUB_WORKSPACE": str(ws),
           "GITHUB_REPOSITORY": "o/r", "GITHUB_REF": "refs/heads/main", "GITHUB_SHA": sha, "GITHUB_OUTPUT": str(run / "out"),
           "GITHUB_STATE": str(run / "state"), "GITHUB_ENV": str(run / "env"), "GITHUB_PATH": str(run / "path"),
           "INPUT_REPOSITORY": "o/r", "INPUT_TOKEN": "local-dummy", "INPUT_CLEAN": "true", "INPUT_FETCH-DEPTH": "1",
           "INPUT_PERSIST-CREDENTIALS": "true", "INPUT_SET-SAFE-DIRECTORY": "true", "INPUT_SSH-STRICT": "true",
           "INPUT_SPARSE-CHECKOUT": RULES, "INPUT_SPARSE-CHECKOUT-CONE-MODE": "false", "INPUT_FETCH-TAGS": "false",
           "INPUT_GITHUB-SERVER-URL": f"http://127.0.0.1:{port}"}
    if low: env |= {"GIT_HTTP_LOW_SPEED_LIMIT": str(low[0]), "GIT_HTTP_LOW_SPEED_TIME": str(low[1])}
    t = time.time()
    with open(run / "log", "w") as log:
        p = subprocess.Popen(["node", f"{ACTION}/dist/index.js"], cwd=ws, env=env, stdout=log, stderr=log, start_new_session=True)
        try: rc = p.wait(cap)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, 9); p.wait(); rc = "HUNG"
    text = (run / "log").read_text()
    notes = re.findall(r"(?m)^.*(?:Operation too slow|could not fetch|Waiting \d+ seconds|will be recreated).*$", text)
    return rc, round(time.time() - t, 1), [re.sub(r"[0-9a-f]{40}", "<sha>", n)[:150] for n in notes]

# name: stalled phase, mode, times, rate, low-speed (limit, time), action runs, cap seconds
CASES = {
    "1 no-limit, checkout stalls": ("blobs", "stall", 1, 0, None, 1, 45),
    "2 limit, checkout stalls once, one step": ("blobs", "stall", 1, 0, (1000, 8), 1, 60),
    "3 limit, fetch stalls once, one step": ("fetch", "stall", 1, 0, (1000, 8), 1, 60),
    "4 limit, checkout stalls once, second step": ("blobs", "stall", 1, 0, (1000, 8), 2, 60),
    "5 limit, slow 4000 B/s for ~25 s": ("blobs", "slow", 1, 4000, (1000, 8), 1, 60),
    "6 limit, 5 s pause then resumes": ("blobs", "pause", 1, 5, (1000, 8), 1, 60),
    "7 limit, 400 B/s is below the limit": ("blobs", "slow", 1, 400, (1000, 8), 1, 60),
    "8 limit, checkout always stalls, second step": ("blobs", "stall", 9, 0, (1000, 8), 2, 60),
    "9 proposed 1000/120, second step": ("blobs", "stall", 1, 0, (1000, 120), 2, 200),
}

def case(name):
    phase, mode, times, rate, low, runs, cap = CASES[name]
    repo = fixture(); sha = subprocess.check_output(["git", "-C", repo, "rev-parse", "main"], text=True).strip()
    port, hits = server(repo, phase, mode, times, rate); ws = Path(tempfile.mkdtemp()); lines = []
    for n in range(runs):
        rc, secs, notes = checkout(port, ws, sha, low, cap)
        lines += [f"  run {n + 1}: exit={rc} {secs}s"] + [f"    {x}" for x in notes]
        if rc != 1: break
    if rc == 0:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ws, capture_output=True, text=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=ws, capture_output=True, text=True).stdout
        lines.append(f"  HEAD matches={head == sha} clean={dirty == ''}")
        env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "PROTECTED_FROZEN_PATH": ""}
        r = subprocess.run(["bash", "-e", "-c", PROOF], cwd=ws, env=env, capture_output=True, text=True)
        lines.append(f"  protected-path proof exit={r.returncode} {r.stderr.strip()[-200:]}")
    print("\n".join([f"[{name}]", *lines, f"  server saw: {' '.join(h for h in hits if h != 'refs')}"]), flush=True)

if __name__ == "__main__":
    want = sys.argv[3:] or [n[0] for n in CASES]
    ts = [threading.Thread(target=case, args=(n,)) for n in CASES if n[0] in want]
    [t.start() for t in ts]; [t.join() for t in ts]
```
