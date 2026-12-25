# PR #2134 與 PR #2130 離開合併佇列的原因

- 任務：`DEV-FIX-5F756492035E8842`，共用問題 `merge-queue-removal-first-failure`
- 原卡：`ODP-P10-REMOTE-VISUAL-APPROVAL-001`、`ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-11`
- 查證時間：2026-12-25 11:45Z 至 11:52Z。本文時間皆為 UTC，取自 GitHub 時間軸與 Actions 紀錄。

## 結論

兩次移出都不是候選程式的問題，也沒有測試失敗。

| PR | 移出時間與原因 | 首個未完成步驟 | 判定 | 現有 PR 是否涵蓋 |
|---|---|---|---|---|
| #2130 | 10:08:00Z，`failed_checks` | `orchestrator-shard (ai-status)` 的 `actions/checkout@v4` 卡住 14 分 58 秒 | 環境問題：取碼連線停住 | 否 |
| #2134 | 11:38:03Z，`checks_timed_out` | 無失敗步驟。必要檢查 `product` 還在等 runner | 佇列期限 90 分鐘到期，主因是等 runner | 否 |

另有一個還沒造成移出的失敗。PR #2130 第 2 次入列後的群組在 `product-db (1)` 失敗，判定為既有的時間競態，三個對照 PR 都不涵蓋。它可能讓之後任何一個群組被移出，見「失敗三」。

PR #2134 與 PR #2130 都不需要退修。

## 時間軸

| PR | 事件 | 時間 | 原因 | `beforeCommit` |
|---|---|---|---|---|
| #2130 | 入列 | 09:02:16Z | | |
| #2130 | 移出 | 10:08:00Z | `failed_checks` | `a62f441f1c9969315e60e8c3e2fc04ed4a4545c6` |
| #2130 | 入列 | 10:09:51Z | | |
| #2134 | 入列 | 09:35:37Z | | |
| #2134 | 移出 | 11:38:03Z | `checks_timed_out` | `7c6f4f67c52fe98d9ad64b6f45f180077ea755ed` |
| #2134 | 入列 | 11:38:52Z | | |

兩次移出的執行者都是 `github-merge-queue`，不是人工移出。任務卡寫的入列時間（09:35:23Z、10:09:31Z、11:38:34Z）比 GitHub 時間軸早 14 至 20 秒，本文以 GitHub 為準。11:52Z 時兩個 PR 都還在佇列中，之後的結果不在本報告範圍。

## 合併群組

每個群組都是合併提交，第二個父提交就是該 PR 的核准版本：#2130 為 `5f4778fa581d5ce6220996f5a8a7611eb37afcc1`，#2134 為 `5ff03c24bc9c8da1e3ba9dc3d003e54e816096e3`。下表的 run 都是 attempt 1。

| 群組 | PR | 第一個父提交 | CI run | 結果 |
|---|---|---|---|---|
| `a62f441f1c9969315e60e8c3e2fc04ed4a4545c6` | #2130 | `11744e768905`（dev） | 51759696563 | `cancelled`，造成 #2130 移出 |
| `894defdfe99a` | #2134 | `a62f441f1c99`（含 #2130） | 51764018265 | `success`，11:16:17Z。10:08 已被取代 |
| `7c6f4f67c52fe98d9ad64b6f45f180077ea755ed` | #2134 | `11744e768905`（dev） | 51767990650 | 11:38:03Z 逾期，之後於 11:46:57Z `success` |
| `9ed2db1ac133015d4b775e8c63a6b3370dc40194` | #2130 | `7c6f4f67c52f`（含 #2134） | 51768254819 | `product-db (1)` 失敗。11:38 被取代，沒有造成移出 |
| `ac5950fad80efcadfae9df8d5bfa6271d9ae03e8` | #2130 | `11744e768905`（dev） | 51779072001 | 查證時仍在排隊 |
| `a0dde5ae57e86305c4029ac370f32d92f24821d5` | #2134 | `f1ce652bbad4`（#2138 群組） | 51779192561 | 查證時仍在排隊 |

最後兩列的父提交取自佇列項目的 `baseCommit`。

`894defdfe99a` 同時含有兩個核准版本，28 個 job 沒有任何失敗。這是兩個候選可以一起通過的直接證據。

## 失敗一：PR #2130，取碼卡住

- run 51759696563，attempt 1，job 160018372016，`orchestrator-shard (ai-status)`
- 首個未完成步驟：步驟 3 `actions/checkout@v4`，09:20:52Z 至 09:35:50Z
- 排隊 147 秒，執行 902 秒。後面的步驟，包括測試，全部是 `skipped`

關鍵紀錄：

```text
09:20:53 git checkout --progress --force -B <群組分支> <群組 ref>
09:35:50 ##[error]The operation was canceled.
09:35:50 Terminate orphan process: (git-remote-https)
註記：The job has exceeded the maximum execution time of 15m0s
```

`orchestrator`（job 160028344017）在 10:07:49Z 失敗，訊息是 `orchestrator shards did not all succeed (result: cancelled)`。它只是彙總這個分組的結果，不另算一案。

**判定：環境問題。** 依據：

- 同一 run 其他有取碼的 job 只花 6 至 29 秒。同一分組在 run 51767990650 取碼 13 秒，整個 job 264 秒通過。
- PR #2130 只改 `ShellTaskCenter.test.tsx`，與取碼無關。
- 取碼用的是部分複製，`git checkout` 會再向 GitHub 補抓檔案內容。被終止的程序含 `git-remote-https`，表示停在這段連線。

停住的一端是 GitHub 服務、runner 還是中間網路，紀錄看不出來，標為**未知**。

**最小重現（本機，git 2.43.0）：** 以 `--filter=blob:none --no-checkout` 複製本機 HTTP 倉庫，再讓伺服器收到 POST 後不回應，然後執行 `git checkout`。

| 設定 | 結果 |
|---|---|
| 預設 | 25 秒後仍卡住，由外層 `timeout` 終止 |
| `GIT_HTTP_LOW_SPEED_LIMIT=1`、`GIT_HTTP_LOW_SPEED_TIME=8` | 10 秒後以 128 結束，訊息為 `could not fetch ... from promisor remote` |
| 伺服器恢復後重跑同一指令 | 成功 |

這證明 git 預設不會自行放棄停住的連線。它不能證明 CI 當時是哪一端停住。

## 失敗二：PR #2134，佇列期限到期

- run 51767990650，attempt 1，沒有失敗、取消或逾時的步驟
- 線上佇列設定 `checkResponseTimeout` 為 5400 秒，與 `.github/branch-protection/policy.json:20` 的 90 分鐘一致
- run 建立於 10:08:03Z，移出於 11:38:03Z，剛好 90 分鐘
- 移出時唯一未回報的必要檢查是 `product`（job 160073390836）。它 11:36:32Z 開始排隊，11:46:39Z 才拿到 runner，17 秒後通過

決定總時間的路徑：

| job | 等 runner | 執行 |
|---|---|---|
| `freeze-policy / select` | 756 秒 | 5 秒 |
| `change-scope` | 310 秒 | 13 秒 |
| `product-lint-unit (1)` | 2686 秒 | 1538 秒 |
| `product` | 607 秒 | 17 秒 |
| 合計 | 4359 秒（72 分 39 秒） | 1573 秒（26 分 13 秒） |

**判定：逾時，主因是 runner 排隊。** 扣除排隊，這條路徑只需約 26 分鐘。所有檢查最後都通過，所以不是 PR #2134 的變更造成。

兩個已確認的加重因素：

- 被取代的群組不會停止。`894defdfe99a` 在 10:08 已失效，之後 90 分鐘內仍用掉約 171 runner 分鐘。`ci.yml` 沒有 `concurrency` 設定。
- 前面的群組被移出時，後面全部重建並從頭跑。#2130 移出使 #2134 重跑，#2134 移出又使 #2130、#2135、#2138 在 11:38 重跑。

帳號的同時執行上限與其他工作的占用沒有查，所以 runner 不足各來源的占比標為**未知**。

## 失敗三：群組 `9ed2db1ac133`，`product-db (1)`

這個失敗沒有造成移出，因為群組在 11:38 已因 PR #2134 移出而被取代。

- run 51768254819，attempt 1，job 160043361090。排隊 2289 秒，執行 1211 秒
- 首個失敗步驟：步驟 12 `Test database contracts, migrations and schema gates`
- 結果：869 passed、1 error，遇到第一個錯誤即停止

```text
ERROR tests/integration/test_native_intake_terminal_evidence_postgresql.py
  ::test_actual_owner_matches_legacy_on_the_same_genuine_facts[source]
tests/integration/test_native_intake_parser_admission_postgresql.py:200: in parser_admission_case
tests/integration/test_native_intake_source_policy_postgresql.py:94: in drive_upstream
{'status': 'FAILED', 'attempt': 0, 'max_attempts': 3,
 'last_error': {"code":"NATIVE_ASSISTED_FAILED","error_class":"QueryCanceled"}}
```

**判定：既有的時間競態，不是候選或同組其他候選造成。** 依據：

- 群組相對 dev 的差異只有前端檔案與一個 Playwright 測試，沒有碰到 Python 或資料庫。
- 同一分組在 run 51767990650 通過（1184 passed）。
- 錯誤發生在建立測試資料時，SQL 超過時間預算而被 PostgreSQL 取消。

**原因位置：** `modules/listing/application/native_intake_assisted_entry_runtime.py:68-89`。任務接手階段 `_accept` 丟出例外、且沒有接手成功的紀錄時，會直接呼叫 `settlement.negative`，把任務寫成 `FAILED`，不檢查錯誤能否重試。同一檔案的 `retryable()` 把 SQLSTATE `57014`（`QueryCanceled`）列為可重試，但只有接手成功後的 `_settle` 會使用它。測試的 `parser_admission_case` 只接受這個錯誤進入重試，因此建置失敗。

`attempt: 0` 表示當時還沒接手成功，與這條路徑相符。CI 紀錄沒有留下是哪一句 SQL 逾時，這點標為**未知**。

**最小重現：** 在群組 `9ed2db1ac133` 的隔離工作樹、自有 PostGIS 16-3.5 容器上執行同一案例。

| 執行方式 | 結果 |
|---|---|
| 原樣執行 1 次 | 通過 |
| 接手前注入一次真的 statement timeout | 失敗，任務狀態、`attempt` 與 `last_error` 與 CI 相同 |

注入用的外掛如下，以 `pytest -p accept_timeout_once` 載入，不放進產品或測試目錄：

```python
import modules.listing.application.native_intake_assisted_entry as m

Owner, left = m.NativeIntakeAssistedEntryOwner, [1]
original = Owner._accept

def _accept(self, delivery, tenant, generation):
    if left[0]:
        left[0] -= 1
        with self.graph.transaction(tenant):
            self.graph.engine.query_one("SELECT set_config('statement_timeout',?,true)", ("50ms",))
            self.graph.engine.query_one("SELECT pg_sleep(1)")
    return original(self, delivery, tenant, generation)

Owner._accept = _accept
```

## 與 PR #2130、#2135、#2140 的對照

| PR | 變更內容 | 失敗一 | 失敗二 | 失敗三 |
|---|---|---|---|---|
| #2130 | `ShellTaskCenter.test.tsx` 的等待方式 | 不涵蓋 | 不涵蓋 | 不涵蓋 |
| #2135 | `GovernanceWorkspace.test.tsx`、`AuthenticatedOperatorBootstrapPersona.test.tsx` 的等待方式 | 不涵蓋 | 不涵蓋 | 不涵蓋 |
| #2140 | 把 `product-e2e-gate` 拆成兩個並行 job，加一個彙總 job | 不涵蓋。處理的是同類取碼變慢，但只在 E2E job，沒有改 `orchestrator-shard` | 不涵蓋。E2E 在 11:17:37Z 已通過，不在決定時間的路徑上 | 不涵蓋 |

PR #2140 會讓每個群組多要兩個 runner。runner 仍不足時，排隊可能變長，合併後應觀察。這是推論，沒有實測。

## 建議的修復分工

以下都還沒有負責的 PR，需由 Supervisor 開卡。每項只設一個寫入者。

| 項目 | 檔案與行號 | 建議 | 建議的唯一寫入者 |
|---|---|---|---|
| 失敗一 | `.github/workflows/ci.yml:209`、`:258` | 讓停住的取碼及早中止並有限次重試。只設低速中止仍會讓 job 失敗，所以兩者都要。不建議只加長 15 分鐘上限 | PR #2140 的負責人（Claude），待 #2140 合併後另開卡，避免兩張卡同時改 `ci.yml` |
| 失敗二 | `.github/workflows/ci.yml:4-14`；`.github/branch-protection/policy.json:20`；`docs/runbooks/dev-merge-queue.md:38`；`tests/contract/test_merge_queue_batch_policy.py:377` | 先停掉已被取代的群組 CI，釋出 runner。若仍不足，再評估加長 90 分鐘期限 | 同上一列，接在其後。加長期限會改線上設定，上次由專案負責人核准，這次也需要 |
| 失敗三 | `modules/listing/application/native_intake_assisted_entry_runtime.py:68-89`；對照 `tests/integration/test_native_intake_parser_admission_postgresql.py:200` | 先決定接手前的暫時性逾時是否應重試。若應重試，改產品程式並補測試；不要只放寬測試 | Intake 原生流程的負責人，單獨一張卡 |

失敗三除了影響 CI，也代表正式環境的任務若在接手時遇到一次資料庫逾時，會直接失敗而不重試。這是由程式路徑與上述重現得出，沒有查正式環境是否發生過。

## 接回原卡

請在 `ODP-P10-REMOTE-VISUAL-APPROVAL-001` 與 `ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-11` 記錄：

- PR #2134 核准版本 `5ff03c24bc9c` 因佇列期限到期而移出，不是退修事由。它的群組 CI 在期限後全部通過。
- 負責修復的 PR：目前沒有，待 Supervisor 依上表開卡。

F11 遠端重拍、版本讀回、可讀 intake 案件、VDC-005 與正式視覺結論仍屬原卡，本報告沒有處理。

## 操作範圍

只用 `gh` 讀取 GitHub。沒有修改或推送任何在列分支，沒有重跑或取消 CI，沒有手動入列或移出，沒有部署，也沒有連線 Dev、Staging 或正式環境。本機重現用的工作樹與容器已移除。

審查者可用下列指令讀回：

```bash
gh api graphql -f query='query($n:Int!){repository(owner:"alfloop-dev",name:"odayplus"){pullRequest(number:$n){timelineItems(first:50,itemTypes:[ADDED_TO_MERGE_QUEUE_EVENT,REMOVED_FROM_MERGE_QUEUE_EVENT]){nodes{... on AddedToMergeQueueEvent{createdAt} ... on RemovedFromMergeQueueEvent{createdAt reason beforeCommit{oid}}}}}}}' -F n=2134
gh api repos/alfloop-dev/odayplus/actions/jobs/160018372016 --jq '.steps[]|[.number,.name,.conclusion,.started_at,.completed_at]|@tsv'
gh api repos/alfloop-dev/odayplus/check-runs/160018372016/annotations --jq '.[].message'
gh api 'repos/alfloop-dev/odayplus/actions/runs/51767990650/jobs?per_page=100' --jq '.jobs[]|[.name,.conclusion,.created_at,.started_at,.completed_at]|@tsv'
gh api --allow-escape-sequences repos/alfloop-dev/odayplus/actions/jobs/160043361090/logs | grep -a -E 'ERROR tests|QueryCanceled'
```
