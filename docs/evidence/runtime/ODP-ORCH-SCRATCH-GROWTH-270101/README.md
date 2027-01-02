# ODP-ORCH-SCRATCH-GROWTH-270101：worker 暫存清理與自動清理修正

量測時間為 2027-01-01（UTC）。容量以 GiB 計；Docker 自報的數字為 GB。

## v14／裁定 v59：通知來源及 supervisor 啟動邊界增量（尚未整合直接 producer，非結案）

沿原分支與 #2322 的 `8ea3179a5c0ac6f9c68e6a53ac9eb0ba30493eb3` 接續，保留 `d6e76e80bbe9` 及全部歷史。接手時工作樹乾淨、遠端一致；fetch／merge 確認已含 `origin/dev=3536b8917c251df80b4d5f8c8d68f9f3438715bc`。live 唯一 running 租約為 `pi-20270102T005559Z-be6d0b1c`，之前同卡 worker 均 completed。產品／測試 anchor：`f4c945c6cf4c`、`5726be736a5c`、`8eba94626102`、`0c707fb491b7`。本輪只改既有 supervisor、watcher、配對 `test_watch_events.py` 與本文件，不並寫 #2259 的 producer／workspace、#2270 的 lifecycle／supervisor tests 或 #2264 清冊。

### 已接回的正式流程

- `watch_events.build_snapshot → role_notification_execution_event → build_request` 保留原通知的 `review_head/source_base/source_head/pre_review_at`，slot rebuild 仍使用同一觀測。缺欄位仍保持缺欄位，不由當前看板、source head 或預設 None 補證。
- `stale_dispatch_skip_message` 共用 watcher 原有 `_review_submission_binding`，比對完整範圍與原 pre-review；原本只比 head 的分支已移除。render 亦使用同一範圍解析，不另建 matcher／事件生成器。
- `process_queue` 保留原先 prepare 後的看板與 protection 重驗；`supervisor.start_worker_for_request` 在 `adapter.deliver` 前對準備好的 request 再讀最新看板、沿用同一 stale／權限與 `launch_protection_refusal`，最後讀實際 `workspace_path` 的 Git HEAD。缺證、換版、缺 HEAD 或 HEAD 與 source head 不符均不呼叫 adapter。原 repository、protected_paths、身分與租戶判斷未繞過；非審查啟動不增加 review 綁定要求。
- watcher 的觀測鍵與變更偵測包含完整來源及 pre-review，僅換基底或替換同來源的 pre-review 也能產生後續合法事件，不由舊 seen key 永久吞掉。直接 dispatcher 的 signature 不在此卡寫入範圍，缺口見下節。

### 實際 runner 與消費端契約的證據界線

`test_two_round_same_sha_and_different_sha_review_dispatch_reuse_worktree` 以既有正式 watcher／queue／prepare／CodexAdapter 跑同 SHA 重審、不同來源且已合併刪枝的版本。第四輪在真實 prepare 之後切換來源，舊 adapter 呼叫零次，常態非 replay 掃描取得新版後恰一次。四次合法 runner 均取得 completed／exit 0；實際 HEAD、固定差異範圍及內容相符，四輪完整副本／封存增量各零位元組，僅一個重用 worktree，保留各輪獨立筆記。

`test_direct_dispatch_merged_deleted_branch_switch_matches_worktree_and_diff` 的第四輪已由「錯版 runner exit 42」改成舊 adapter 呼叫零次、新來源恰一次、exit 0。**這是明示補齊原始 observed tuple 的測試夾具，只證明直接消費端契約，不是 raw producer 已整合。** 未 patch 或替代 production producer，也未在啟動時補猜來源。既有 raw producer 另由 `test_raw_direct_producer_missing_source_is_refused_not_reconstructed` 證明缺證時 workspace prepare 與 adapter 均零次。

上述真實 workspace 案例使用原 `launch_protection_refusal`，不是永遠回傳 None 的保護替身。合成 request 的矩陣另涵蓋 watcher／直接消費端的同版、僅換基底、換 head、缺來源、缺 pre-review 及不可讀 checkout，還有 slot rebuild 不補證與正常非審查流程；合成結果不當成現場隔離或 producer 整合證明。

### 尚未完成的直接 producer 接點

已核對 `origin/dev=3536b8917c` 及 #2259 遠端 `29fed5707ab5c77bf645bb269400d9d474f4a7ce`：既有 `dispatch_engine.build_dispatch_event` 仍未保存 `source_base/source_head`；`ready_dispatch_signature` 未綁完整來源，在 merged／deleted branch 下僅換基底仍可能沿用同一 key。初查時該卡 live 狀態為 in_progress、owner Antigravity。收尾再查最新遠端 `5408764f5b0f70590a04a03c40bd5bd2eb4a00ea`，上述兩個既有入口仍無 source 欄位；live 已 blocked，需 Supervisor 裁定 note v97，並非已授權本卡接管寫入。

已用 canonical `note` 回報原卡 **最小必要檔案為 `.orchestrator/dispatch_engine.py` 及其配對測試**：在原 producer 保存完整 observed tuple，並接回原 signature／去重路徑。不能以新看板補舊事件、恢復缺證放行、supervisor wrapper 另建 producer 或搶寫其他卡的檔案。原卡完成／釋放後需沿本分支正常整合，再以 raw 直接派工驗同版、只換基底、prepare 後換版、缺來源及非審查；目前不能宣稱正式直接派工通過或全卡可送審。

### 本輪驗證與未驗項

收據根：`/home/lupin/odayplus/.orchestrator/worker-runtime/scratch/pi-20270102T005559Z-be6d0b1c/`。完成判斷依原 driver 直接取得的退出碼，JUnit 只供診斷與統計；不依 dots、摘要出現與否或程序命令列推定完成。

中途 `watch-full` 曾因正在使用的 shell driver 被修改而遺失原退出收據，不能由其已存在的 JUnit 冒充成功。觀察到的失敗另存 `watch-intermediate.xml`；該次額外續跑已停止，後續改用獨立、不再修改的 `verify-final.sh`，具 2400 秒上限與來源 hash。`watch-final-stable` 在 `d44a9bc3367e` 明確 exit 1／451 秒：摘要為 30 passed、80 subtests passed、36 failed，失敗分布於 9 個既有方法的後續 raw dispatcher／handoff 情境。**這不是 30 個方法完全通過的宣稱。** 正式 watcher 四輪與直接消費端契約 fixture 均通過，但完整重審、轉派及重試回歸尚未綠燈。

`0c707fb491b7` 已修正 CI 真正發現的非審查 handoff 精簡 schema `status_field` KeyError，沿原有 `status` 預設讀取，不減少來源驗證；同一 stale gate 也接受既有 top-level observed task envelope。原失敗 `WorkerReassignmentTests::test_continuation_consumption_uses_covered_blocker_refs_and_gates_handoff_pending` 已在 delta 回歸通過，未改他卡持有測試。該最終產品 SHA 的 focused 原流程、缺證、slot rebuild、實際 runner 與非審查驗證為 **7 passed + 18 subtests passed，exit 0／52 秒**（`source-head-0c707.*`）；完整 watcher 亦已在該 SHA 取得 `watch-head-0c707.receipt`：**exit 1／332 秒，30 passed、80 subtests passed、36 failed**，並保存實際三檔來源 SHA256。9 個既有方法中仍有失敗子情境，不以 focused 綠燈替代。

| 驗證 | 原 pytest 結果 | driver exit／秒 | 界線 |
|---|---|---|---|
| `test_scratch_cleanup.py` 整檔 | 159 passed、275 subtests passed | 0／224 | 含 v52 跨期復原與清理負例；本輪未再改清理實作 |
| `test_worktree_authority.py` 獨立整檔 | 204 passed、554 subtests passed | 0／2002 | 原 child 完成收據，不再沿用前輪 timeout 未知；在本輪較早 checkpoint 開始，workspace／authority 實作未變 |
| watchdog／scope injection／worktree cleanliness 三整檔 | 114 passed、447 subtests passed | 0／88 | watchdog 原保護不變 |
| watcher 整檔，最終產品 `0c707fb491b7` | 30 passed、80 subtests passed、36 failed | 1／332 | 36 為子情境失敗，分布於 9 方法；未整合回歸不得稱通過 |
| 最終來源／實際 runner focused | 7 passed、18 subtests passed；23 deselected | 0／52 | 正式 watcher 與明示上游契約的直接消費端正反例，不是 raw producer 通過 |
| supervisor 相關範圍，含 CI 額外失敗反例 | 39 passed、21 subtests passed、3 failed；788 deselected | 1／20 | 非整份 supervisor；3 項缺合法 review 上下文的 provider／canary fixture 已回報 #2270，不放寬 gate |
| ruff（三個修改的 Python 檔）／diff-check／boundary | 1789 檔邊界通過 | 0／30 | `checks-head-0c707.*`，最終來源小修後重驗 |

supervisor 實跑的 `-k` 為 `worker_prompt or maintain_worker_scratch or scratch or start_worker or stale or process_queue or continuation_consumption_uses_covered_blocker_refs or real_dispatched_worker_records_provenance or same_second_preclear`；source focused 為 `launch_boundary_revalidates or conversion_preserves or notification_requests_use or raw_direct_producer or normal_nonreview or two_round_same or direct_dispatch_merged`。其餘表列檔案均為整檔，未重跑整份 supervisor，也未以 deselected 項計入通過。

完整 watcher 待接回的 9 方法群組：pre-review／CI（`test_a_formal_review_that_decides_nothing_is_not_credited_with_the_earlier_pre_review`、`test_a_preliminary_review_is_not_repeated_on_its_head_before_ci_is_green`、`test_a_retry_keeps_the_pre_review_it_was_dispatched_with`、`test_a_wake_queued_before_the_pre_review_changed_starts_nothing`）；復原／原通知（`test_boot_recovery_and_retry_judge_a_notification_by_the_same_rule`、`test_due_notification_retry_cannot_borrow_the_next_submissions_authority`）；轉派／準備後換版（`test_reassignment_before_consumption_never_wakes_the_former_reviewer`、`test_reassignment_between_the_first_check_and_launch_stops_the_former_reviewer`、`test_same_roles_resubmitting_during_workspace_preparation_cannot_launch_the_old_request`）。不可刪除這些反例或以跳過測試取得綠燈。

相對接手 `8ea3179a5c` 的產品／配對測試差異為 **+254/-94**（產品 +63/-36，測試 +191/-58），未另加產品 helper 或旁路。新測試取代舊 fixture 的 source 丟失／錯版 exit 42 成功假設；不把不同負載下耗時縮短視為效能成效。

| 收據檔 | SHA256 |
|---|---|
| `authority.xml` | `d801eecac9cc69bbcf4a4048c60ebf88840427fd0c4971746a7e304a5a1fdbb0` |
| `cleanup.xml` | `d1f9611f56d68a19fe5d1fc6ab11e20a436f21194fa27120941e83d5d59e014e` |
| `guards.xml` | `1fd64f3543070d52e680f24a21230eb8a25ef10ce643ff25b5649e286e5f3880` |
| `supervisor-delta.xml` | `96264d9bd0f104c49c2af5bd1cfeae031a526ed5d6a910517404e4cb2e550161` |
| `source-head-0c707.xml` | `d2f472e1be65bbd9ea13e35edbe34d54093b57fbbb4a73988b66a3539bc7caff` |
| `watch-head-0c707.xml` | `af5f75f2dc73f25d219223037e3e8dab52ee02c6c6450185bed1841fc2b917c4` |
| `watch-head-0c707.receipt` | `0a2a7dca889152f12968732bfd6568ce1d4e40872d3918dfba3273228cfed712` |
| `checks-head-0c707.log` | `a404cda9879c993eef9fba3d170f9d706c6834d2047e8a92561294284919ea58` |

### CI 已讀回的實際缺口（不是僅看彙總）

`d44a9bc3367e` 的 #2322／run `53228749331` 查詢時有 12 success、9 skipped、5 Actions failure、1 in progress，另 task-review-gate failure；尚非必要 CI 通過。已透過每個 completed job 的原始 log 核對：

- `orchestrator-shard (supervisor)`：provider fixture 缺來源；continuation 的 `status_field` KeyError（已在 `0c707` 修正並實測）；另兩個 `QuotaClearAndCooldownRecoveryReviewTests` 的 review-ready fixture 未有合法看板／來源／checkout。後三個仍失敗的 fixture 由 #2270 持有，已回原卡。
- `orchestrator-shard (dispatch-policy)`：兩個 stale review wake 案例在缺來源時仍預期放行；兩個 `_submitted_commit_missing` 的 native fleet 案例經 raw producer 提前拒絕，未到 workspace lease 判斷。須在 #2259 producer 與原測試責任接回後重驗，不能以取消 gate 解決。
- `orchestrator-shard (watch-events)`：36 個子情境失敗，與本機完整 watcher 回歸一致，涉及後續 raw dispatcher、pre-review 終結後交接與轉派，不是兩個 real-adapter fixture 失敗。
- `orchestrator-shard (ai-status)`：`NativeReassignmentHandoffTests::test_a_review_dispatch_queued_for_the_old_reviewer_before_the_assignment_is_dropped` 後續直接派工零次。
- `orchestrator-shard (rest)`：`ReviewTransferPoolRecoveryTests::test_contention_with_simultaneous_queued_events_admits_one_and_never_duplicates` 預期一次、實際零次。

上述都要在原 producer／fixture 整合後逐項重驗，不能由原因關聯推定已解決；未另建 generator、matcher、服務註冊、監看或復原流程。本輪不呼叫 `task_finalize.sh` 製造未整合的正式 review submission，也不宣稱 `review_approved` 或 done。

本輪未執行現場清理、Docker 操作、服務切換、權限調整或真實程序環境讀取，未降低 watchdog 保護。`df` 曾顯示可用約 1.4 GiB／100%，只是當時整機診斷，不是候選清理成效。v52 正式 apply 跨期日誌復原、同 UID 安全停清、未知 Docker 資源及未保存內容保護均保留。

**仍未驗收／不能結案**：raw 直接 producer 與 signature 整合、全部必要回歸綠燈、新 SHA 必要 CI 與 Codex 獨審、真實隔離能力與現場安全回收／恢復、63 個來源未明 Docker 磁碟區逐項歸屬、新版合法啟用前後分項用量及連續每日成長。歷史分類、CSV 與歷次退修原件保留；本輪不把測試回收量、消費端契約綠燈或舊 exit 42 當成整合完成。

---

## v13／裁定 v54：v52 未結日誌保留增量；v51 接點待協調（未送審、非結案）

本輪沿原分支、PR #2322、`3fc6f112caed675b51303d59039846b8fa7bc20e` 接續；接手乾淨，正常 fetch／merge 確認已包含 `origin/dev=3536b8917c251df80b4d5f8c8d68f9f3438715bc`。產品與測試 anchor 為 `d6e76e80bbe91b38a7c9b02c02dd9fae928012e6`。只修改既有 `prune_sweep_logs`、配對測試及本文件；未修改其他卡持有的 dispatch／workspace／lifecycle／supervisor tests、共用 CSV、watchdog、權限或服務。無現場清理、Docker 操作或現場用量採樣。

### v52：正式 apply 跨期復原

- 修前同一個新增測試的完整入帳／未知前段兩個子案例均失敗：`pending dependency was pruned`，原 unittest terminal exit 1。
- 既有 `prune_sweep_logs` 現在從 `release-pending.json` 及 `pending/*.json` 取未結 id，沿復原既有的 `id`／`continued_from` 關聯保留日誌。即使 continuation 完整，pending 仍在就保留未知前段。未知、損毀、不可讀的 pending 無法確定依賴時整體停剪；有 pending 時，不能解析或讀取的日誌也不刪。不新增復原或入帳流程。
- `AuditTests.test_pending_audit_survives_retention_through_formal_apply_recovery` 經 `maintain_worker_scratch → _start_sweep → main --apply` 真正建立兩組中斷：完整寫入稽核後 SIGKILL，以及首個 unlink 後、入帳前 SIGKILL。先以受控隔離拒絕保留 pending，將既有日誌老化至設定保留期限之外，再經正常成功 apply 證明相關日誌原位元組不變、無關過期日誌可剪。解除注入後，完整入帳只結算一次且可正常到期；未知前段即使餘量完成，後續輪次仍未結、不重複入帳、不變成已知。
- 第二項測試覆蓋獨立 continuation 日誌、截斷日誌、新舊 pending 位置及 malformed／缺 id／錯型別 pending；結清後回到正常期限處理。測試中的空 proc 與隔離注入是受控夾具，**不是主機具備隔離或實際安全回收的證明**。

### v51：仍未接線，保留失敗反例與必要差異

本輪只完成下列責任查證，沒有用局部 v52 綠燈宣稱全卡可送審：

1. `dispatch_engine.build_dispatch_event()` 在建立直接派工的原始 `task_payload` 時，沒有保存 `review_submission` 或 `source_base`／`source_head`。呼叫 `supervisor.build_request` 時已無完整原始來源，不能從新看板補回。須由 #2259 的原寫入者在這個既有 producer 保留原始完整 tuple，包含原 head／pre-review；不能只修提示或 supervisor wrapper，因 engine 內有直接呼叫。
2. `supervisor.role_notification_execution_event()` 現只保留 review_head／pre_review_at，通知轉派工會遺失範圍；`stale_dispatch_skip_message()` 只核對 head／pre-review。此卡可修改的兩接點應在上游契約接回時沿 `watch_events._review_submission_binding` 保留原來源並重核，不再以當前看板重建舊通知。`build_request` 的 slot rebuild 亦須保留同一來源。
3. #2270 的 `worker_lifecycle.process_queue` 在真實 prepare 後只對原 event 重驗，再啟動已準備 request。#2259 的 `worker_workspace.launch_protection_refusal` 已核對 repository 身分，但尚無原始來源／prepared actual HEAD 的同版核對。須在既有最後啟動檢查接回 request 完整範圍、最新看板及實際工作樹 HEAD；未知或不符不得啟動。**本輪未搶寫這些檔案，也未另建 launch gate。**
4. 可重驗反例保留在原 `test_watch_events.py::test_direct_dispatch_merged_deleted_branch_switch_matches_worktree_and_diff` 第四輪。此次整檔再度通過表示仍成功重現 **錯版 runner 已啟動、exit 42**，不是舊工作樹啟動次數為零。尚未把這個已知缺口改成成功驗收或以 expectedFailure 隱藏。

live 看板仍由 Antigravity 持有 #2259、Claude 持有 #2270，均 in_progress。請 Supervisor 協調原寫入責任釋放或接回上述最小差異，再於本分支整合 supervisor 三接點；接著把第四輪改成啟動前拒絕，補 watcher／直接派工同版、只換基底與準備後換版，驗證新候選只啟動一次、actual HEAD／diff／副本增量一致。原失敗測試和 v12 全部歷史證據保留。**尚未滿足 v54 的全部工程交付，故本輪不呼叫 task_finalize、不移入 review 或 done；只推送可續作增量。**

### 本輪驗證（同一產品 anchor；完成以原 shell wait／exit 收據為準）

執行時補回既有 `/home/lupin/.local/bin` 至 PATH 後使用既有 `uv run`。最初未補 PATH 的 `uv` exit 127 與系統 Python 缺 pytest 的 exit 1 都保留，不是產品失敗；前述修前反例另由既有直接 unittest 入口取得。

| 命令 | 方法／子案例 | exit | 工具耗時（shell elapsed） |
|---|---:|---:|---:|
| `uv run pytest .orchestrator/test_scratch_cleanup.py --junitxml=...` | 159／275 | 0 | 146.69s（150s） |
| `uv run pytest .orchestrator/test_watch_events.py --junitxml=...` | 26／100 | 0 | 638.26s（642s，與 scratch 同時開始） |
| `uv run pytest .orchestrator/test_supervisor.py -k 'worker_prompt or maintain_worker_scratch or scratch' ... --junitxml=...` | 7／13 | 0 | 2.17s（9s）；此命令的 -k 也套用其他四檔，共 1141 deselected，並非那些檔案已完整驗證 |
| `uv run pytest .orchestrator/test_supervisor_watchdog.py .orchestrator/test_supervisor_scope_injection.py .orchestrator/test_worktree_cleanliness.py --junitxml=...` | 114／447 | 0 | 88.44s（93s） |
| `uv run ruff check`（原四檔）、`uv run python delivery_toolchain/governance/check_code_boundaries.py`、`git diff --check` | 4／1789 檔 | 均 0 | 合計 96s |

另嘗試含 `test_worktree_authority.py` 的四檔整組；原工具在 1200s timeout，沒有原 pytest exit／JUnit 或 shell 完成收據，**結果未知，不計通過，不由 dot 數推斷完成**。之後將原定 watchdog／scope／cleanliness 三檔單獨執行取得上述 exit 0；authority 尚未完整驗證。未跑整份 supervisor；同候選必要 CI 與 Codex 獨審也尚未完成。

本輪已完成的 306 方法及 835 子案例均 exit 0；scratch 有 200 個既有 fork warnings，watchdog 1 個。產品＋測試相對 `3fc6f112` 為 **+147/-5**（產品 +44/-5、測試 +103/-0），不把不同負載下的耗時差異當效能提升。

收據根：`/home/lupin/odayplus/.orchestrator/worker-runtime/scratch/pi-20270101T235717Z-de94d562/`；原 log、xml 與 `.receipt` 留存。

| 收據 | SHA256 |
|---|---|
| `v52-before-unittest.log` | `f93c90c0b24570ffd5ebdd72eefceef22f9c6e5182651747debb1edecc3c7d4a` |
| `scratch-full.xml` | `81b8232a5e514dbd779a62197250872a283c49b9ba8062362f1b512a7960f0dc` |
| `watch-full.xml` | `575a805df3ff60dc6e35379dc35874055c3583c28b332244afe9ada1a64aa78a` |
| `related.xml` | `d1b13e6942a420dec3eab4974a2ce319eca785e6d231fe8deb04f3eac0026250` |
| `guards-scoped.xml` | `c8a12c8a8a17ac2cd53bff4995685433db9bb132bbede1e33a33cceeecc2de73` |

**仍保留全部原驗收**：v51 啟動整合、authority 完整驗證、新 SHA 必要 CI／獨審、真實隔離能力／現場安全回收與恢復、63 個未知 Docker 磁碟區逐項歸屬、新版合法啟用前後與每日成長數據。歷史 CSV、歷史四類用量及未核實損失不變；本輪測試回收量不得當現場成果。不部署、不停他人程序、不改角色政策。

---

## v12／裁定 v41：復原次輪與啟動邊界修正（隔離工程交付，非結案）

接續退修提交 `4733843bdf114d417b83d1a2471a6bf6faa35a53`、原分支及 PR #2322。live canonical lease 為 `pi-20270101T212323Z-4d5649e6`，先前同卡 worker 均 completed；接手時遠端／HEAD 相同、工作區乾淨，已包含 `origin/dev=359b6d61e0`。保留原始提交、CSV 與歷史證據；只改核准五檔，不碰 #2264 清冊、#2259 工作樹／派工、#2270 lifecycle 或 watchdog。

**以下覆蓋 v11 過度樂觀的來源一致性／完整復原結論。** 舊測試通過不代表準備後換版安全；也不代表空 quarantine 已完整入帳。本輪沒有現場清理、Docker／服務操作、權限變更、讀取非受控程序環境或部署。維持 v33 選 C；真實隔離能力仍未取得。

### 先重現、後修正

修前測試直接使用退修版既有 `maintain_worker_scratch → _start_sweep → main --apply`、`Sweep.run`、watcher queue／supervisor／真實 workspace 與 adapter 入口，僅替換受控磁碟／proc／故障注入；沒有解包整庫或新增第二套產品流程。首次 pressure 測試的路徑屬性／apply 夾具錯誤另留原 log，不當成功證據；修正夾具後才核對正式持久進度。

| v41 群組／驗收 | 修前實際結果 | 本輪修正及修後結果 |
|---|---|---|
| 1；3、9 報表容錯 | truthy 非物件 capability 越出例外處理；false／空陣列被默默接受 | `_collect_report` 驗型別並走原 ValueError／stamp 路徑。字串、陣列、整數、false 各連續兩 tick 不重拋，正常報表接回、清除舊 error，85% 預警仍記錄 |
| 2；2、3、7、9 稽核復原 | item 刪除後 audit 失敗的下一次正式 --apply 清掉 pending；空目錄換名、占用、隔離失效也能清帳 | 空／遺失 quarantine 統一走 `_is_booked_complete`；已知 partial＋完整 continuation 可結算，任何 unknown 舊增量仍未結。稽核失敗後連跑，不手清收據；完整對照再跑不重複入帳 |
| 2；2、7 最後目錄變更 | 復原只看舊 fd 的空內容，按原路徑 rmdir 可刪到替換目錄 | 正常 settlement／restore／pending 共用 `_remove_empty_quarantine`；重核開啟 fd、原名稱、父路徑、空內容、掛載、即時占用及隔離，再以 dir_fd rmdir。換名、重新占用、隔離失效、新內容、rmdir 失敗均保留 pending；復原內容仍完整 |
| 3；6 跨掛載公平性 | 一個預設 excluded 項令高壓集合永不完整；三輪仍重訪高壓，低壓未獲機會 | excluded 分類也經既有 `_begin` 記 visited。正式 `Sweep.run` 每輪只容一個可訪候選，讀寫真實 progress.json，三輪順序為高壓 A、高壓 B、低壓候選；不手填 visited／meta。保留 85% 預警與 watchdog 門檻 |
| 4；5 來源失效與副本 | 只換 base 的舊通知仍啟動；SHA-only 提示會從今日看板補舊來源 | watcher 原失效判定比較已觀測完整來源 tuple；只換 base、source_head 或 remote SHA 的排隊通知被略過。移除 render 的看板補值；缺來源時只給佔位範圍，不宣稱已知差異 |
| 5；6、8 Docker 副作用 | 任一高壓掛載即進 Docker builder prune，包括 bad board／無隔離輪次 | 刪除新增 prune 函式、常數、呼叫、報表欄位與舊測試假設。正式 main 的正常、獨立 tmp 高壓、壞看板及到期但無隔離候選，攔截所有 Docker 命令，均為 0；無隔離原件保留 |

兩整檔同時重驗歷次占用／未提交／未推送／無 Git 未保存／外部連結負例、真正變更屏障、巢狀換入、SIGKILL／SIGTERM、三輪 20,020 檔盤點與 Git／分塊失效、重驗逾時、發布失敗舊配對、硬連結／稀疏／掛載／不可讀殘留。保留六類負例及所有歷史未知量，不把失效快取當精確量。修正舊測試把「原件已還原」等同「可刪空隔離區」的斷言；同 UID guest 仍活著時 pending 必須保留。

### 啟動接點：可執行反例與責任交接（仍未整合）

- watcher 常態四輪：同版、重審同版、合併刪枝換版、排隊後換 SHA；直接派工前三輪亦有同版與已合併刪枝換版。真實小型 repo／workspace／CodexAdapter／runner，逐輪核對實際 HEAD、看板 source_base/head、實際 diff、terminal status／exit 0。各輪完整副本與 archive 增量 **0 bytes**，必要筆記與 adapter 收據不計為副本。
- **未把缺綁定當成功綁定**：supervisor 仍會在通知轉派工時丟掉 source_base/head；提示現在沒有精確 diff。假 CLI 明確讀回看板並量實際差異，且強制 HEAD == source_head 才 exit 0；不再靠只算看板差異冒充工作樹正確。這些正常輪次不證明啟動窗口已安全。
- 可重驗交接：`uv run pytest .orchestrator/test_watch_events.py -k direct_dispatch_merged_deleted`。該既有測試新增第四輪，在真實 `_PREPARE_WORKSPACE` 返回之後才把 SHA2 換成已合併刪枝 SHA1／另一基底。**實際 HEAD=SHA2、source_head=SHA1、base=base1、diff 含 +v1，runner failed／exit 42**，收據存在、完整副本增量 0。測試通過的意思是精確重現此缺口，不是安全啟動。
- 交 `ODP-ORCH-FIRST-PUSH-STATUS-261227-DEV-4`（#2259）與 `DEV-FIX-AEBA4BAAA1DAE23E`（#2270）：通知轉換保留觀測範圍，準備完成與 adapter 啟動前把 actual HEAD／原事件完整來源一起重核，變更就拒啟而非用今日看板重新解讀。責任點為 `supervisor.role_notification_execution_event/stale_dispatch_skip_message`、`worker_workspace` 與 `worker_lifecycle`；本候選未搶改。已在本卡 canonical note 記錄交接，待原寫入者釋放後協調整合。

### 驗證、差異量與收據

程式最終錨點 `5c930a4c92d7e8ce909bf9f05b64b571fde2e2f4`；scratch 全檔於同一程式內容執行，watcher／相關回歸於該錨點執行，之後只新增本節證據。原 shell exit 與 JUnit 為完成收據；不以 grep passed 等待或為統計重跑。

| 命令 | 方法／子案例（JUnit 合計） | exit／失敗／略過 | pytest 耗時（shell elapsed） |
|---|---:|---|---:|
| `uv run pytest .orchestrator/test_scratch_cleanup.py --junitxml=...` | 157／269（426） | 0／0／0 | 76.486s（81s） |
| `uv run pytest .orchestrator/test_watch_events.py --junitxml=...` | 26／100（126） | 0／0／0 | 460.234s（467s） |
| `uv run pytest .orchestrator/test_supervisor.py -k 'worker_prompt or maintain_worker_scratch or scratch' --junitxml=...` | 7／13（20） | 0／0／0 | 3.990s（9s）；823 deselected |
| `uv run pytest .orchestrator/test_supervisor_watchdog.py .orchestrator/test_supervisor_scope_injection.py .orchestrator/test_worktree_cleanliness.py --junitxml=...` | 114／447（561） | 0／0／0 | 50.696s（57s） |
| `uv run ruff check`（四檔）、`git diff --check`、`uv run python delivery_toolchain/governance/check_code_boundaries.py` | 4 檔／1,789 檔 | 均 0 | 合計 41s |

共 304 方法（v11 為 301）；scratch 190 個既有 fork warnings、watchdog 1 個。與 v11 的 239.835／768.437s 相比本次 76.486／460.234s，主機負載不同，**不能宣稱相同比率效能提升**。本輪四程式檔相對退修版 +313/-169；其中產品程式淨減 21 行（scratch +91/-93、watch +11/-30），沒有新增檔案或第二流程。刪除自動 Docker 專屬程式、重複 rmdir 分支、手填排程成功測試及來源補值；用原測試多輪取代重複模擬。

收據根：`/home/lupin/odayplus/.orchestrator/worker-runtime/scratch/pi-20270101T212323Z-4d5649e6/`。原 log／xml／shell `.exit` 與中途失敗均保留。

| 收據 | SHA256 |
|---|---|
| `v41-before-scratch.log` | `a0fbedb12516c06ed9478b5f3f93e4ea9a2f1c0d12e4af4d41079200c6a2d3f3` |
| `v41-before-recovery-pressure.log` | `12a1890fcdd828076c102c484eedd170c8ae0137853c03d905a821a378abf59b` |
| `v41-before-watch.log` | `14968e461a7ef36588fe5a94d68762b5f66ca70a4c31f607916e972b96b589f6` |
| `v41-before-startup.log` | `423b1d0e014eb1eab96f4420f7b344c2615be505dd574b756ac884826ca74f2d` |
| `v41-scratch-verified.xml` | `9472dd19c6f26465c905c5d6d5756faf61a0d745b638d22843f6e1f8be39b2d0` |
| `v41-watch-verified.xml` | `235779b573e73034c72982fc45d56f24b358c97a9a573d1b82fea1178e6c4c62` |
| `v41-supervisor-verified.xml` | `8f7490a3ced001a71557fc84d4db54e498e4a1c99e576c516b7321ec7093d63d` |
| `v41-guards-verified.xml` | `8ed80800e72078f83426277dc4a6202d5317b5c5bc755c07178a69cace1cb343` |

舊 #2322／4733843b 的檢查實查僅 **task-review-gate=FAILURE**；Actions 均 SUCCESS／條件 SKIPPED（原 `pr2322-checks.json` 留存），不是測試 CI 失敗。新提交仍必須經正式 task_finalize 推送／原子送審、必要 CI 與 Codex 同版獨審；本文件不預稱通過。

**逐項外部保留（不得 done）**：驗收 1/4 的新版現場全量盤點與未知來源核實；2/3/7 的真實隔離、安全回收與現場恢復；5 的上述啟動整合與實際模型重審增量；8 的 Docker 快取／63 個來源不明磁碟區逐項歸屬及授權處置；9 的新版啟用前後實際用量／連續每日成長、必要 CI 及獨審。v4/v5 歷史 excluded 23.7、recent 10.3、unsaved_git 7.2、mentioned 2.7 GiB 與原 CSV 保持歷史身分；本輪未重新量現場，**現場安全回收量／每日改善均未知**，不得拿測試或舊報表代替。驗收 10 的禁止部署、停他人程序與改角色政策仍有效。

---

## v11／裁定 v33：安全工程增量，不是現場回收或全卡結案

Pi 沿原分支、PR #2322 與 `471647ba8e2ee270d766fda2b8ec2b40122f1b57` 接續；live canonical lease 指向本次 `pi-20270101T200353Z-56a84499`，前任 completed，接手時 HEAD 與遠端一致且工作樹乾淨。正常 fetch／同步後 `origin/dev=359b6d61e0` 已在候選內，沒有 reset、另開候選或重做 v30 第 2–6 組。以下 v11 為本輪新增結論，後文 v1–v10、CSV、歷史誤刪與未知界線均保留。

**裁定選 C；A／B 未授權。** 不提供獨立 UID、特權 helper，不改主機保護、不接受剩餘競態；未執行現場清理、Docker／服務操作、部署或其他工作樹變更。只改既有 `scratch_cleanup.py`、配對測試及本檔，未改 `watch_events.py`（其 v30 修正已通過本輪驗證），未碰 #2259 派工／工作樹檔案、共用清冊及 watchdog。

**更正 v10 第 3 點的證據標示：** 舊 `test_v27_1` 的異 UID 正例以 mock `os.stat` 更改 UID，並不是真正不同 UID 的執行環境。現已拆成明名 `test_simulated_distinct_uid_positive_is_not_host_recovery`；其結果只能證明條件式程式路徑，**不得算現場安全隔離、現場回收或驗收 2 完成**。目前仍沒有現場具隔離條件的正例。

### 停清原因與正式入口

- 沿 `supervisor.run_once → maintain_worker_scratch → _start_sweep → --request/--apply → Sweep.run`，在 `consider`／`_release_checkout` 呼叫既有 `_mutation_isolation_refusal` 早停，避免對已知不可能變更的候選反覆逐檔證明與停放。保留既有 owner、Git／worktree 分類、必要盤點、pending 復原及稽核；未移除或放寬 `_delete` 與各次最後變更的身分、占用與隔離核對。
- `report.isolation_capability` 同時涵蓋 `occupancy_unknown` 與 `unisolated_same_uid`，列停止原因、已量保留 bytes、未知項數及不含程序內容的來源錯誤種類；不再只為第二類輸出診斷。
- `_collect_report` 經原活動事件出口記錄「mutation stopped」與上述保留量，即使回收／錯誤皆為零也不靜默略過。沿用 85% 掛載預警、壓力排序與 watchdog 95%／負載保護，沒有第二套清理、註冊或派工機制。

### 固定到期的父子啟動重現與量測（全部隔離資料）

替換原 `test_v27_1` 可接受 `recent` 的斷言。新測試用真實 `Popen`、仍存活的實際父 PID、正式繼承的 sweep lock、`--apply` 及報表讀取入口；只注入受控 proc 視圖與固定 +999h 時鐘，不讀取主機程序環境。`_prove`／`_delete` 置斷言，確保不是進入已知失敗流程才返回。兩類都要求精確原因，**recent 不能過關**。

| 受控條件 | 停清原因 | 保留項／已量配置 bytes／未知項 | 回收 bytes | 原件／pending |
|---|---|---:|---:|---|
| 活父程序的 fd 來源不可讀（注入 PermissionError） | `occupancy_unknown`；`fd_unreadable: PermissionError` | 1／16,384／0 | 0 | 原件完整；未建立 pending／quarantine |
| 活父程序同 UID、來源可讀 | `missing_same_uid_isolation`／`unisolated_same_uid` | 1／16,384／0 | 0 | 原件完整；未建立 pending／quarantine |
| **模擬**異 UID、單執行緒、受控 proc | 條件式正例，無錯誤 | 非現場保留量 | 12,288（1 份測試副本） | 僅隔離夾具移除，不代表主機隔離可用 |
| 現場真正具隔離條件 | **未取得證據** | 未知 | **未知，不能用上列代替** | 等外部能力與授權處置 |

修前同一新增測試在 `471647ba` 程式上 exit 1：未知占用缺 `isolation_capability`；同 UID 會進入被斷言攔下的逐檔證明。修後兩種正式子啟動與模擬正例均 exit 0。首次整檔驗證也揭露 Git 分類被早停遮蔽及舊 V7 事先啟動執行緒使屏障無法抵達；已將早停放在既有 Git 分類之後，並將兩個 V7 競態執行緒延至原變更／復原屏障才啟動，不移除其外來內容／pending／零回收斷言。隨後 focused 22 項與兩整檔全部通過。

### 優先複核重審減量：既有 watcher 與直接派工入口

本輪先跑既有 `test_watch_events.py -k 'reuse_worktree or direct_dispatch or missing_source_binding'`（3 項，exit 0），再跑整檔 25 項（exit 0）。使用原有真實 adapter／runner、隔離小型 Git repo 及假 CLI；不是實際模型審查，也未建立整庫副本。

| 既有正式測試入口 | 輪次／來源 | 工作樹及實際差異 | 原 runner 收據 | 新增完整副本／副本 bytes |
|---|---|---|---|---:|
| `test_two_round_same_sha_and_different_sha_review_dispatch_reuse_worktree` | 常態 watcher R1 SHA1、R2 同 SHA1、R3 換基底＋SHA2（已合併刪枝）、R4 排隊換 SHA3 | 同一工作樹；各輪核對 HEAD、app.py、source_base...head 的實際 diff；舊排隊 SHA 被略過，無空差異或混入後續 dev | 4 輪 completed／exit 0；4 份獨立 scratch | 各輪 0／0 |
| `test_direct_dispatch_merged_deleted_branch_switch_matches_worktree_and_diff` | 直接派工 R1 SHA1、R2 同 SHA1、R3 排隊缺 review_head→啟動前換已合併刪枝 SHA2 | 同一工作樹；兩個不同來源基底；實際 diff 分別 +v1、+v1、+v2；缺綁定不輸出舊固定 SHA 指令 | 3 輪 completed／exit 0；3 份獨立 scratch | 各輪 0／0 |
| `test_missing_source_binding_never_emits_board_sha_diff_command` | 事件缺 submitted SHA | 不採當下看板補固定範圍；要求核對 HEAD 與 canonical source | 提示負例，非 runner／回收實測 | 不適用 |

0 bytes 指新增**完整副本／封存**，不是 scratch 零成長：每輪仍有必要 review-note 與 adapter-receipt。測試也檢查根層 archive、隔離 TMPDIR 無副本、worktree 數維持 1。未發現需改 #2259 工作樹入口的缺口，未另建機制。

### 歷次退修與 v30 第 2–6 組重新驗證

| 驗收／退修群組 | 本輪核對方式與結果 | 仍欠的現場證據 |
|---|---|---|
| 1、2、7 占用／Git 保存／最後變更 | 正式到期父子負例、歷次六類負例、V10 `test_v30_1_real_barrier_cwd_swap_and_samelen_lease_break` 均通過；保留最後核身 | 真實隔離與實際安全回收未取得 |
| 3；v30 第 2 組 | `test_v30_2_nested_untracked_swapped_rmdir_fail_and_unreachable_preserve_pending`、V7 恢復衝突、SIGKILL／SIGTERM 與歷次 pending 案例全通過；換入／未保存原件與未結對照保留 | 未追加現場恢復或刪除操作 |
| 1、4；v30 第 3 組 | 同一 sweep 3 輪 20,020 檔游標、分塊改寫、stat 失敗、Git HEAD/index/refs/stash、重驗逾時及舊快照失效回歸通過 | 現場新版全量清單仍須合併／啟用後量測 |
| 3、9；v30 第 4 組 | 正式隔離 --apply 稽核失敗非零、看板損毀、發布中斷、舊成功配對讀回、巢狀掛載／硬連結／未知隔離殘留全通過；前輪原件不改 | 現場歷史未知量不回填 |
| 5；v30 第 5 組 | 上表 watcher／直接派工同版、換版、刪枝及缺綁定全通過，無第二套副本回收 | 尚無實際模型重審的主機增量序列 |
| 6；v30 第 6 組 | `test_v30_6_cross_round_pressure_priority_and_anti_starvation`、tmp/run/ROOT 獨立掛載、85% 兩側、次要掛載失敗保留成功讀值均通過；watchdog 47 項不變 | 主機仍 99%，不能以隔離測試稱容量風險已解除 |
| 8、9 Docker／用量／獨審 | 保留原 CSV、v4/v5 配對原件與歷史異常界線；本輪同候選測試與靜態檢查如下 | 63 個來源不明磁碟區繼續保留；新 SHA CI 與 Codex 獨審待正式提交後核對，不宣稱全卡完成 |

### 實際、歷史與未知數據分列

- **本輪實際唯讀主機用量**：20:08 左右 `/dev/root` available 2,901,311,488 bytes、used 255,988,285,440；20:33:51Z available 3,181,105,152、used 255,708,491,776，兩者總量均 258,906,374,144、`df` 顯示 99%。增加的可用 279,793,664 bytes 是整機同時活動，**不可歸因本候選**；本 worker 現場回收 0。
- **live 舊程式最近報表**（僅讀既有 `scratch-cleanup/last-report.json`，19:51:52Z，非新候選）：removed 11、bytes 151,126,016；recent 794、unsaved_git 389、excluded 480、mentioned 18、in_use 134、active_run 4。它沒有 kept_list 分項 bytes／isolation_capability，所以這輪各類現場 bytes 與隔離拒絕量均**未知**，不能以筆數或上表 16,384 bytes 測試量推算。
- **歷史分項實測**：excluded 23.7、recent 10.3、unsaved_git 7.2、mentioned 2.7 GiB，沿用後文 v4/v5 的時間與收據，不當作本輪。每日取樣表原樣保留；尚無本候選部署後每日成長，標未知。
- **本輪隔離實測**：兩份保留報表各 1 項／16,384 bytes；模擬正例回收 12,288 bytes；重審測試 7 輪完整副本增量均 0。與主機數據嚴格分開。

### 同候選驗證與可續作收據

程式測試於本次最終兩程式檔內容執行，之後只新增本檔證據；完成由原命令退出碼與 JUnit 判定，不靠 passed 字串等待。新 SHA 的遠端 CI 在 `task_finalize.sh` 推送後查詢，review-gate／Codex approval 不冒充已完成。

| 命令／驗證 | 方法數（JUnit 含子案例計數） | 退出碼／失敗／略過 | 耗時 |
|---|---:|---|---:|
| `uv run pytest .orchestrator/test_scratch_cleanup.py -q` | 155（405） | 0／0／0 | 239.835s |
| `uv run pytest .orchestrator/test_watch_events.py -q` | 25（122） | 0／0／0 | 768.437s |
| `uv run pytest .orchestrator/test_supervisor.py -k 'worker_prompt or maintain_worker_scratch or scratch' -q` | 7（20） | 0／0／0 | 9.231s |
| `uv run pytest .orchestrator/test_supervisor_watchdog.py .orchestrator/test_supervisor_scope_injection.py .orchestrator/test_worktree_cleanliness.py -q` | 114（561） | 0／0／0 | 125.748s |
| `uv run ruff check`（原四程式／測試檔） | 4 檔 | 0 | <5s |
| `python3 delivery_toolchain/governance/check_code_boundaries.py` | 1,789 檔 | 0 | <120s |
| `git diff --check` | 本輪差異 | 0 | <1s |

完整測試合計 301 個方法；scratch 有 187 個既有 fork deprecation warnings，watchdog 有 1 個，未冒充消失。未跑產品／live／部署測試；未重跑未改動的整份 worktree authority 與完整 supervisor，正式 workspace 呼叫鏈由上述 7 輪 adapter 測試覆蓋，必要遠端 CI 仍以新 SHA 為準。舊 `471647ba` Actions 已全綠／條件略過，唯一失敗狀態是 `task-review-gate`（卡仍 in_progress），不是測試失敗。

收據根（非產品路徑、未納入 git）：
`/home/lupin/odayplus/.orchestrator/worker-runtime/scratch/pi-20270101T200353Z-56a84499/`

| 保留收據 | SHA256 |
|---|---|
| `v33-before.log`（同測試修前 exit 1） | `daaa3cd7a8a86f3f3756c2983ee4665dec0b03387a79329c876938608e485b1e` |
| `v33-controlled-reports.json`（兩輪停清＋模擬正例，另次證據擷取 exit 0） | `a075bca9fd6ade154320805ed94524301a8a5d05c967c2b23e8d7923f31a6772` |
| `scratch-final.xml` | `90ff1ede4610e222fa47ff7fbe3cb866dff904b4820a07725ea8ec921cf4dace` |
| `watch-final.xml` | `5575f1caded96b9083934a5f7f06f8f6ff8f8bfd4b83667ceb77d4e948c277c0` |
| `supervisor-final.xml` | `9ba93baf93a14d477d87c45062361dba9bda1d719f289a4de724112b2ef48b8b` |
| `guards-final.xml` | `8364a8cc0f43e50c73323339d148ab8fef4d14c0e3f40a2774fa7e58e038aa0a` |

同根保留 `*-final.log`、原 shell `.exit`、首次整檔失敗 `scratch-full.log/xml`、focused 修復收據與 `collect-v33.py`。既有歷史收據不刪；模擬報表不得回填到現場配對。可完成工程增量送 Codex 從正式入口一次列完驗收內缺口，**不得因本輪測試通過刪除現場回收／Docker／歸屬未知的原驗收，亦不得將本卡標 done**。

---
v10（裁定 v30，接續 `b1d2f7c5ac6981961186a3e4bbf9b8af000fa6df` 與 PR `#2322`）由 `Antigravity5` 執行（保留協作作者紀錄與 `Codex` 獨審），**嚴格維持 v14、v19、v24、v27、v30 現場限制**：僅在隔離暫存目錄與測試倉庫驗證，未執行現場清理、Docker 或服務操作、讀取真實程序環境、改動其他工作樹或放寬 `supervisor_watchdog.py`；亦未碰觸 `#2264` 持有的 `docs/audits/code-boundary-inventory.csv` 或 `#2259` 持有的派工與工作樹檔案。**目前的規則與驗收界線以「v10」各節為準**，v1–v9 歷史紀錄與既有 CSV 原件完整保留。

## v10 修前重現與修後對照（`b1d2f7c5` → v10，隔離資料同腳本對比）

以同一支 `$ORCH_SCRATCH_DIR/repro_v30.py`（未寫入專案樹，不讀真實程序環境）分別對 `b1d2f7c5` 快照（`$ORCH_SCRATCH_DIR/b1d2f7c5_snap` → `repro_v30_before.json`）與修正後 v10（`repro_v30_after.json`）執行全部 6 組重現與核心能力實測：

| 群組（裁定 v30／第 9 輪退修） | `b1d2f7c5`（修前） | v10（修後） |
|---|---|---|
| 1. 正式父子啟動拓撲（真實 `/proc`） | `child_rc=0`、`bytes=0`、`kept={"occupancy_unknown": 1}`、`cand_exists=true` | 維持 fail-closed（`bytes=0`、`kept={"occupancy_unknown": 1}`）；另於合成同 UID 節點回 `unisolated_same_uid` 並附 `isolation_capability` 診斷（**見下節誠實回報**） |
| 2a. 續刪接受巢狀未追蹤／換入項目 | `extra_pub_deleted=true`、`pending_cleared=true` | `extra_pub_deleted=false`、`pending_cleared=false`（`allowed_files`/`allowed_dirs` 逐層核對） |
| 2b. 復原 `rmdir(q_dir)` 失敗仍清 `pending` | `pending_cleared_despite_rmdir_fail=true` | `pending_cleared_despite_rmdir_fail=false`（`q_dir` 與 `pending` 皆保留） |
| 2c. `deleting` 隔離區遺失且無完整稽核仍清 `pending` | `pending_cleared_without_complete_booking=true` | `pending_cleared_without_complete_booking=false`（需 `_is_booked_complete` 通過） |
| 3. 跨輪盤點：前 chunk 改寫／單檔 `stat` 失敗 | `chunk0_edit_missed=true`、`stat_fail_parent_files=1`、`cursor_resumable=true`、`sigs_complete=true` | `chunk0_edit_missed=false`、`stat_fail_parent_files=null`、`cursor_resumable=false`、`sigs_complete=false` |
| 4. `--apply` 稽核失敗退出與覆寫；隔離 sparse 量測 | `audit_fail_rc=0`、`overwrote_last_report=true`、`apparent=0 == allocated=0` | `audit_fail_rc=1`、`overwrote_last_report=false`、`apparent=1048576`、`allocated=0` |
| 5. Watcher 常態掃描純 SHA／`source_base` 變化 | `events_emitted=0` | `events_emitted=1`（新事件鍵綁定 `source_base:source_head`） |
| 6. 跨輪截斷後 `visited` 壓過高壓掛載 | `["run-lo", "tmp-hi"]`（`false`） | `["tmp-hi", "run-lo"]`（`true`） |

## v10 第一項誠實回報：Linux 7.0.0 單一 UID 隔離能力缺口（`blocker` 等待 `Orchestrator` 裁示）

依裁定 v30「若既有環境無可證明的正例，具體回報缺少的隔離能力，不得以假程序表宣稱完成」，以下為本機（`Linux 7.0.0-1017-gcp`、`uid=1001(lupin)`、`kernel.apparmor_restrict_unprivileged_userns=1`）實測結果：

1. **正式父子啟動拓撲（真實 `/proc`）兩層阻斷**：
   - 第一層：`occupancy_unknown`（真實主機 `/proc` 存在不可讀之同 UID 程序節點，於 `consider()` 即保守保留，不讀環境內容）。
   - 第二層：即使所有同 UID 程序節點皆可讀，正式父程序 `supervisor.py` 仍與子程序 `scratch_cleanup.py --apply` 同屬 `uid=1001`，依法規不得只排除父 PID 或以 `0o700` 推論隔離，因此必回 `unisolated_same_uid` 並於 `report()` 輸出 `isolation_capability`。
2. **核心原語實測結果（`repro_v30.py::probe_kernel_capabilities`）**：
   - `F_SETLEASE(F_WRLCK)`（一般檔）：可擋 `open`/`truncate`（並已新增 `SIGURG` 破租偵測），但**不擋 `os.rename(foreign, leaf)`**（`file_setlease_blocks_rename=false`、`got_sig=0`）。
   - `F_SETLEASE`（目錄）：核心回傳 **`EINVAL`（`errno=22`）**。
   - Linux 7.0 `F_SETDELEG(F_WRLCK)`（一般檔）：會**阻斷自身 `os.unlink()`**（`file_setdeleg_blocks_self_unlink=true`），釋放後重開競態窗口。
   - Linux 7.0 `F_SETDELEG(F_RDLCK)`（目錄）：**不偵測 `chdir`（`cwd`）**（`dir_setdeleg_rdlck_notices_chdir=false`）。
   - `unshare -Ur`：受 `apparmor_restrict_unprivileged_userns=1` 限制回傳 **`rc=1`（`EPERM`）**；`bwrap --unshare-user` 仍映射回主機 UID 1001，不提供 DAC 隔離。
   - Linux 無 `funlink(fd)` / `unlink_if_inode` / `rmdir_if_no_cwd` 系統呼叫。
3. **跨 UID 正例對照已驗證**：`V9RegressionTests.test_v27_1_same_uid_peer_and_distinct_uid_parent_with_real_barrier_races`（以存活之**異 UID** 父程序，而非空 `/proc`）證實可安全釋放（`bytes > 0`、`error_count = 0`）。
4. **交 `Orchestrator`／使用者決策的三個選項**：
   - **選項 A**：提供獨立 cleanup UID／受控 helper 服務，讓隔離區取得真正的 DAC 寫入者隔離（建議長期解）。
   - **選項 B**：明確核准調整規則，接受非 root 單一 UID Linux 下「`F_SETLEASE` + `SIGURG` + `dir_fd` + 原子隔離」的剩餘同 UID 競態邊界。
   - **選項 C**：維持 fail-closed 唯讀盤點、85% 磁碟預警、審查工作樹重用減量，由 Ops 依保留清單核准清理。

## v10 完成之修正（第 2–6 項，僅改核准 5 檔）

1. **`.orchestrator/scratch_cleanup.py`（第 1–4、6 項）**：
   - 第 1 項：`_delete_quarantined_contents()` 加入 `SIGURG` 破租旗標（於 hash 後、`refusal()` 後、`_uninterrupted()` `unlink` 前檢查）；`report()` 於 `unisolated_same_uid > 0` 附結構化 `isolation_capability`。
   - 第 2 項：`pending_files` 增記 `S_IFMT`；`_verify_quarantined_item()` 與 `_recover_one_pending()` 強制遞迴核對 `allowed_files`/`allowed_dirs`（含 tracked `staged_item` 之 `orig_rel`），拒刪任何巢狀新增、換入或巢狀 `.u-*`；`_put_back()` 搬回後重核身分與來源清空；`_recover_one_pending()` 以 `os.lstat()` 區分 `exists`/`missing`/`unreachable`，移除 `os.rmdir(q_dir)` 靜默吞錯；`settle_release()` 將 `os.rmdir(q_dir)` 延至 `_book()` 成功之後；新增 `_is_booked_complete()` 保護 `deleting` 遺失隔離區。
   - 第 3 項：`_snapshot_valid()` 統一 `git_meta -> dir_count -> dir -> chunk -> file` 單一可續作序列並追蹤 `reval_full_pass`；`_measure()` 收尾前以 `reval_pos=0, for_cursor=True` 執行完整未中斷一致性核對（保留原 `git_meta_sigs` 比對，不誤拒有效 `cacheable=False, cursor_resumable=True` 游標）；單檔 `stat` 失敗標記 `sigs_complete=False, cursor_resumable=False` 及父桶 `incomplete_scan`/`unreadable`（`files=None`）；`_list_survivors()` 不保存不可續作游標。
   - 第 4 項：`_append_log`/`_persist_pending`/`_book` 失敗設 `_audit_failed=True, _write_failed=True`，阻擋 `_write_list()` 發布，且 `main()` 略過日誌修剪、寫 `last-error-report.json` 並以 exit `1` 返回；`_collect_pending_quarantine_rows()` 分列 `apparent_bytes` 與 `allocated_bytes`、跨項硬連結去重、排除子掛載，且對不可讀孤立掃描根目錄補記 `orphan_unreadable` 未知列。
   - 第 6 項：新增 `progress["meta"]`（`load_progress()` 不以 `lexists` 過濾）；`_entries()` 改為高壓掛載優先、同壓力內依 `visited` 公平排序，並於高壓項目皆已訪問且低壓連續截斷未觸達時提供單輪防飢餓輪替。
2. **`.orchestrator/watch_events.py`（第 5 項）**：新增 `_review_submission_binding(task)`（`(review_head, source_base, source_head)`），納入 `build_task_status_event()` 事件鍵與 `compute_events()` 變更偵測，使停留於 `status="review"` 的純 SHA／`source_base` 切換在常態掃描（`replay=False`）即可產生替代事件。

## v10 驗證結果與 PR `#2322`（`b1d2f7c5`）檢查名稱

- **PR `#2322` 舊 SHA `b1d2f7c5` 檢查實查**：唯一失敗檢查為 **`task-review-gate`（`FAILURE`：`Review rejected or reopened. Task status is in_progress`）**；其餘 GitHub Actions 15 項全數 `SUCCESS`、10 項依條件 `SKIPPED`。

| 檢查／測試（隔離資料） | 實跑數 | 失敗／錯誤／略過 | 耗時 | 備註 |
|---|---:|---:|---:|---|
| `repro_v30.py`（`b1d2f7c5_snap` → v10） | 6 組 + kernel probe | 第 2–6 組修前全重現 → 修後全通過；第 1 組誠實回報主機缺口 | ~18s | 存於 `$ORCH_SCRATCH_DIR/repro_v30_{before,after}.json` |
| `uv run pytest .orchestrator/test_scratch_cleanup.py -q` | 154 | 0 / 0 / 0 | 2m4s | 187 fork warnings（既有 harness）；含 `V10RegressionTests` 真實 `Barrier(2)` `samelen`/`swap`/`cwd`、3 輪 20,020 檔真實游標、稽核失敗退出 `1` 與跨輪高壓優先／防飢餓 |
| `uv run pytest .orchestrator/test_watch_events.py -q` | 25 | 0 / 0 / 0 | 8m42s | 含常態掃描 `replay=False` 4 輪（3 組不同 `source_base`、純 SHA 換版、排隊切換、合併刪枝）與移除 `TEST_SOURCE_BASE` 之直接派工 3 輪 |
| `uv run pytest .orchestrator/test_supervisor.py -k "worker_prompt or maintain_worker_scratch or scratch" -q` + `watchdog`/`scope`/`cleanliness` | 7 + 114 | 0 / 0 / 0 | 1m20s | 1 fork warning（既有 harness） |
| `uv run ruff check`（4 檔）+ `git diff --check` | 4 檔 | 0 / 0 / 0 | <5s | 修正兩處未用變數／import 後通過 |
| `python3 delivery_toolchain/governance/check_code_boundaries.py` | 1,789 檔 | 0 / 0 / 0 | 40s | 全數通過（其後僅於 `scratch_cleanup.py` 調整 2 行 `reval_pos=0, for_cursor=True`） |

- **免責聲明**：以上皆為隔離暫存測試與模擬倉庫結果，**不是現場主機清理成效**；現場清理、Docker、服務操作與角色政策皆未執行或變更。

---

v9（裁定 v27，接續 `afe83488239492ee2983ee637e753cb272e2d727` 與 PR `#2322`）由 `Antigravity5` 經原生唯一租約執行（保留協作作者紀錄與 `Codex` 獨審），**嚴格維持 v14、v19、v24、v27 現場限制**：僅在隔離暫存目錄與測試倉庫驗證，未執行現場清理、`--apply`、`--write-kept-list`、Docker 或服務操作、讀取真實程序環境或改動其他工作樹；亦未碰觸 `#2264` 持有的 `docs/audits/code-boundary-inventory.csv`、`#2259` 持有的 `dispatch_engine.py`／`worker_workspace.py`、`supervisor.py`、`supervisor_watchdog.py`、`adapters/*` 或任何既有 CSV。**目前的規則以「v9」各節為準**，v1–v8 歷史紀錄、v4（13,155 列）與 v5（6,768 列）原件、歷史誤刪已知／未知界線、告警、前後用量、每日成長與保留清單皆完整保留。

## v9 修前重現與修後對照（`afe83488` → v9，隔離資料同腳本對比）

以同一支 `$ORCH_SCRATCH_DIR/repro_v27.py`（未寫入專案樹，不讀真實程序環境）分別對 `afe83488` 快照（`--module-dir $ORCH_SCRATCH_DIR/afe83488_snap` → `repro_v27_before.json`）與修正後 v9（`e70108f358` → `repro_v27_after.json`）執行全部 6 大類共 14 子項重現（磁碟 98%、5.5 GiB 可用，僅用小型隔離夾具）：

| 類別（裁定 v27／REOPEN #8） | `afe83488`（修前） | v9（修後） |
|---|---|---|
| 1a. 同 UID 活程序存在時 `rmdir` 前進入 `cwd` | 仍刪 8,192 bytes（`copy_intact=false`） | `_mutation_isolation_refusal` 回 `unisolated_same_uid`，`bytes=0`，原件完整 |
| 1b. 多執行緒存在時 `unlink` 前換入外來檔 | 外來檔於 `unlink` 遭誤刪（`bytes=8192`） | 拒刪（`unisolated_same_uid`），`bytes=0`，外來檔與原件完整 |
| 1c. 多執行緒存在時 `unlink` 前等長保留 `mtime` 改寫 | 雖 `F_WRLCK` 擋住 `O_NONBLOCK` 開檔（`EAGAIN`），仍刪 8,192 bytes | 拒刪（`unisolated_same_uid`），`bytes=0`，原件完整 |
| 1d. 安全釋放正例（單執行緒、零同 UID 程序） | `removed=1`、`bytes=8192` | `removed=1`、`bytes=8192`、`copy_gone=true` |
| 2a. 整份 `rename` 成功後 `stat` 失敗 | `pending` 遭移除，留下 1 個孤立隔離項 | 保留 `release-pending.json`（`stage="quarantined"`）及對照，僅阻擋該 root |
| 2b. 隔離區出現未登記的外來 `.u-*` 項目 | 外來 `.u-evil-foreign` 遭刪除、`pending` 清空 | 拒絕並保留外來項、`item` 與 `pending` |
| 2c. 多殘留續作間重新占用 | 清理後 `parked_now` 清空，占用掃描遺失 `q_dir`，誤刪已占用 `item` | `_refusal` 全程註冊 `quarantine_dir`，`in_use` 擋下並保留 `item` |
| 2d. 部分續作稽核寫入失敗 | 忽略 `_book()` False 仍寫 `settled_before_exit=true` | 保持 `settled_before_exit=false`、`pending` 保留、拋出 `OSError` |
| 3a. 盤點期限耗盡時仍輸出未重驗快取列 | `files=999`、`complete=true` | `files=null`、`complete=false`（不觸動 `attempted_at`） |
| 3b. Git 階段途中未綁定 `git_meta_sigs` | `git_meta_after_git_state=true` | Stage 1 前先綁定 `git_meta_sigs`（`false`） |
| 3c. >20,000 筆（20,020 檔）簽章與原地改寫 | `cacheable=false`、無 `chunk_sigs` | `chunk_sigs` 全量覆蓋、`cacheable=true`、改寫即失效（`valid_after_mod=false`） |
| 4a. 未結隔離殘留漏列保留清單 | `listing_count=0`、`complete=true` | 列入 `quarantine_pending`（`listing_count=1`）、`complete=false` |
| 4b. `--apply` 失敗（看板損毀）覆寫 `last-report.json` | `read_latest_publication()` 失敗（`ValueError`） | 錯誤改寫 `last-error-report.json`，前次有效配對完好可讀 |
| 5. 直接派工缺 `submitted_sha` 仍補看板固定差異 | 提示洩漏舊看板 `sha1111` 與 `base0000...sha1111` | 不讀看板臆測 SHA，改輸出綁定工作樹 `HEAD` 的唯讀指令 |
| 6. 僅實際 `tmp` 掃描根掛載 ≥85% | `pressure=false`、`alerted=false` | `pressure=true`、`alerted=true`、`pressured_places=["tmp"]` 並優先處理 `tmp` |

**結果**：`afe83488` 重現 **13/13** 問題（正例 1d 通過）；v9 為 **0/13**（正例 1d 通過）。

## v9 改了什麼與捨棄的舊機制（僅改核准 5 檔）

1. **真實邊界隔離與捨棄 `.u-<uuid>` 逐項暫名拆除（驗收 1、2、3、7）**：明確不再以 `0o700` 或檔案 `F_SETLEASE` 推論同 UID 目錄隔離。`_process_names()` 統計活著的同 UID 程序數 `_same_uid_peers`；新增 `_process_thread_count(check_kernel_status=(self.proc == Path("/proc")))`（生產環境同時核對 `/proc/self/status` `Threads:`；pytest 僅核對 `threading.active_count()` 以免匯入層 C thread pool 誤判）與 `_mutation_isolation_refusal()`。任何 `unisolated_same_uid`（存在其他同 UID 活程序或多執行緒）或 `occupancy_unknown` 皆在 `deleting` 之前整項保留（不加入 `SETTLED_REASONS`，供營運可見）；捨棄 `_delete_quarantined_contents()` 內的逐項 `.u-<uuid>` 暫名搬移層，於確認 UID 隔離後直接經已核驗 `dir_fd` + `F_SETLEASE(F_WRLCK)` 執行 `unlink`／`rmdir`。
   - **誠實邊界說明**：在共居同 UID 的 Linux 主機上，使用者空間程式無法在單一系統呼叫前完全阻止其他同 UID 程序對目錄的變更，因此本版選擇 fail-closed 保留而非冒險按名拆除；要放行清理須於無其他同 UID 寫入者且單執行緒的隔離環境執行（正例 1d 已驗證）。
2. **持久身分／占用綁定與中斷續作（驗收 2、3、4、7、9）**：`_pending_payload()` 於搬移前持久寫入 `root_identity`、`quarantined_identity`、`occupancy_paths` 與 `tracked_items`。`_delete()` 以 `moved_into_quarantine` 追蹤整份 `rename` 是否已成功，其後 `stat` 失敗絕不清除 `pending` 或刪除 `q_dir`。`_refusal()` 只要 `self._release.quarantine_dir` 非空即全程納入 `_extra_busy_roots`（不再依賴 `parked_now`），且 `_delete_quarantined_contents()` 僅在 `item_name == QUARANTINE_ITEM_NAME` 且 `q_dir` 為空時才清空 `parked_now`。`_recover_one_pending()` 建立嚴格 `known_leftovers` 對照表（拒絕任何未登記 `.u-*` 與無身分項目，絕不傳入 `exp_id=None`）；部分續作只有 `_book(row)` 成功後才寫入 `settled_before_exit=True`；`settle_release()` 在 `_book` 失敗時同步封鎖該 root 並保留 `pending`。
3. **分塊簽章、可續作重驗與事前 Git 綁定（驗收 1、4、9）**：捨棄 `file_sigs` 超過 20,000 筆後靜默累積無簽章檔案的做法，改以確定性分塊雜湊 `chunk_sigs`（`DIR_DIGEST_CHUNK=256`、`MAX_CURSOR_CHUNKS=8192`）與 `dir_child_counts`；逾上限則標記 `sigs_complete=False`、`cacheable=False`、`cursor_resumable=False`。`_ensure_common_dir()` 確保 canonical origin refs 可查，並於 Git Stage 1 前先行綁定 `git_meta_sigs`（未成功即不保留部分 stage 進度）。`_snapshot_valid()` 先檢 `git_meta_sigs`，再以 `reval_pos` 有界續作重驗；多輪游標收尾時複驗 `root_sig` 與 `git_meta_sigs`。`_list_survivors()` 在期限耗盡時絕不輸出未重驗的快取列為精確值。
4. **隔離殘留對帳與失敗保護（驗收 3、9）**：新增 `_collect_pending_quarantine_rows()` 將未結 `pending`、損毀 `pending` 及孤立 `.scratch-cleanup-q-*` 目錄納入保留清單，`reconciliation` 新增 `quarantine_pending_items`、`quarantine_pending_bytes`、`reclaimed_unknown_items` 並納入 `complete` 判定。`main()` 在 `--apply` 發生例外時改寫 `last-error-report.json`（`_collect_report()` 透過 `error_report_stamp` 收集而不清除 `last_error`），永不覆寫 `last-report.json`。新增 `verify_publications()` 建構於 `read_latest_publication()` 上，一併核對最新指標、`runs/` 各輪與 `last-kept.jsonl` 原件。
5. **移除缺來源綁定時的臆測固定差異（驗收 5，`watch_events.py`）**：`render_wakeup_message()` 移除 `not submitted_sha` 時回查 `ai-status.json` 的分支；當事件未綁定 `submitted_sha` 時，改引導於已核實的唯讀工作樹執行 `git rev-parse HEAD` 核對 canonical `review_submission`，並使用 `git show HEAD:<path>`、`git diff <canonical-source-base>...HEAD`、`git ls-tree -r HEAD`，杜絕排隊至啟動間切換造成的失配指令。
6. **逐掛載 `tmp`／`run` 預警與優先清理（驗收 6）**：`_disk_pressure_paths()` 與 `_disk_pressure_place_paths()` 涵蓋 `ROOT`、`repo`、`state_file.parent` 及實際 `tmp`、`run` 掃描根（無目錄時上溯至最近存在父層）。`maintain_worker_scratch()` 逐掛載獨立保存成功讀值，將達 ≥85% 的掃描根標記為 `pressured_places` 並經 `_start_sweep()` 傳入 `Sweep._entries()` 優先處理該掛載項目。`supervisor_watchdog.py` 未動（維持 95%、`min_disk_free_gb`、`max_load_1m`）。

## v9 驗收 5：直接派工與 Watcher 雙入口實測（`.orchestrator/test_watch_events.py`）

| 路徑／測試 | 輪次與情境 | 終態／退出碼 | 工作樹重用 | 差異與提示核對 | 新增副本／封存 |
|---|---|---|---|---|---:|
| 直接派工 `test_direct_dispatch_merged_deleted_branch_switch_matches_worktree_and_diff` | R1：`SHA1`（已合併刪枝、無 `review_head`） | `completed` / `0` | `ws1`（`HEAD==SHA1`） | 無固定 `SHA1` 差異指令；`+v1` | 0 / 0 bytes |
| 同上 | R2：同版 `SHA1` 重審 | `completed` / `0` | `ws2==ws1`（`HEAD==SHA1`） | 無固定 `SHA1` 差異指令；`+v1` | 0 / 0 bytes |
| 同上 | R3：排隊 `SHA1`（無 `review_head`）→啟動前看板切至已合併刪枝 `SHA2` | `completed` / `0` | `ws3==ws1`（`HEAD==SHA2`、`app.py=="v2\n"`） | `fixed_diff_cmd=None`、提示不含 `SHA1`、實際差異含 `+v2` 且不含 `v3-dev-moved` | 0 / 0 bytes |
| Watcher `test_two_round_same_sha_and_different_sha_review_dispatch_reuse_worktree` | R1–R3：同版重審與 `SHA2` 已合併刪枝 | 皆 `completed` / `0` | `ws1==ws2==ws3` | `source_base...SHA1` / `source_base...SHA2` | 0 / 0 bytes |
| 同上 | R4：排隊 `SHA2`→啟動前切至已合併刪枝 `SHA3`（watcher 綁定 `review_head`） | 舊 `SHA2` 略過；重掃 R4 `completed` / `0` | `ws4==ws1`（`HEAD==SHA3`） | `source_base...SHA3` 含 `+v3-merged` 且不含 `v4-dev-moved` | 0 / 0 bytes |

## v9 驗證結果、CI `53175480289/1` 補查與差異規模

- **CI `53175480289` Attempt 1 實查（`gh api repos/{owner}/{repo}/actions/runs/53175480289/attempts/1/jobs`）**：全數 25 個子工作已於 `2027-01-01T18:06:35Z` 完成（晚於 Codex `17:53:09Z` 退修快照），**15 項 `success`、10 項依條件 `skipped`、0 項 `failure`、0 個失敗步驟**；無失敗子工作（退修當下未完成的結論係因檢查尚在執行中）。

| 檢查／測試（依 v27 順序） | 實跑數 | 失敗／錯誤／略過 | 耗時 | 備註 |
|---|---:|---:|---:|---|
| `repro_v27.py`（`afe83488_snap` → v9） | 14 子項 | 修前 13/13 重現 → 修後 0/13 | ~12s | 正例 1d 皆通過；存於 `$ORCH_SCRATCH_DIR/repro_v27_{before,after}.json` |
| `test_scratch_cleanup.py -k "V9RegressionTests or V8RegressionTests"` | 13 | 0 / 0 / 0 | 13.78s | 含同 UID 程序／多執行緒阻斷、中斷綁定、20,020 檔分塊簽章、失敗不覆寫與 `tmp` 掛載預警 |
| `test_watch_events.py -k "direct_dispatch or missing_source_binding or reuse_worktree"` | 3 | 0 / 0 / 0 | 17.21s | 含直接派工 R1–R3 與 watcher R1–R4 |
| `test_scratch_cleanup.py`（整檔） | 149 | 0 / 0 / 0 | 59.54s | 184 fork warnings（既有測試 harness） |
| `test_watch_events.py`（整檔） | 25 | 0 / 0 / 0 | 345.47s（單項修正重跑 <1s） | 首輪 24/25，唯一失敗為 `test_execution_prompts_require_durable_owner_and_reviewer_transitions` 舊斷言（第 78、98 行期待未綁定 SHA 舊文案），修正後該項通過 |
| `test_supervisor.py -k "worker_prompt or maintain_worker_scratch or scratch"` | 7 | 0 / 0 / 0 | 7.85s | supervisor scratch 接線回歸 |
| `test_supervisor_watchdog.py` + `test_supervisor_scope_injection.py` + `test_worktree_cleanliness.py` | 114 | 0 / 0 / 0 | 54.97s | 1 fork warning（既有測試 harness） |
| `ruff check`（4 檔）+ `git diff --check` + `check_code_boundaries.py` | 4 檔 / 1,789 檔 | 0 / 0 / 0 | 33s | 全數通過 |

- **差異規模**：相較 `afe83488`，4 個程式／測試檔共 `+1762 / -255`（再加本檔 v9 章節）；相較 `origin/dev`（`359b6d61e0`）共 10 檔（核准 5 檔＋5 份未動歷史 CSV）。
- **仍未知／未上線項**：(1) 歷史誤刪（異常一 `b5eeb5ed`、異常二 `202f5be6/baseline`、異常三 13 份副本當下占用）維持未知，不回填猜測；(2) 線上派工器仍需待 PR `#2322` 合併並由 Ops 切換 runtime 生效，不得將隔離結果算成現場清理或上線證據；(3) 主機共用同 UID 執行環境下，本版會依設計 fail-closed 為 `unisolated_same_uid` 保留，實際可自動回收比例待上線後觀測。

### 裁定 v27【完整盤點】逐項對照

- **驗收 1（先盤點再刪／占用／Git 狀態）**：`git_meta_sigs` 事前綁定、linked worktree `stash` 實查、`_mutation_isolation_refusal` 誠實阻斷同 UID／多執行緒、不可讀列未知。
- **驗收 2（無 Git 逐檔證明與最後變更窗口）**：維持逐檔可達性證明、捨棄 `.u-<uuid>` 逐項暫名拆除、同 UID 無法確證時整項保留，保留正例 1d。
- **驗收 3（工作樹／證據／復原保護）**：`pending` 持久綁定身分與占用、拒絕未登記 `.u-*`、post-rename `stat` 失敗與稽核失敗皆不清除 `pending`、復原衝突保留外來內容。
- **驗收 4（四類空間與跨輪進度）**：保留歷史四類實測（`excluded` 23.7、`recent` 10.3、`unsaved_git` 7.2、`mentioned` 2.7 GiB）；補 `chunk_sigs`、`reval_pos` 有界續作、期限耗盡不報未重驗快取為精確值。
- **驗收 5（正式重審減量與來源綁定）**：`watch_events.py` 移除缺 `submitted_sha` 的臆測固定差異；直接派工 R1–R3 與 watcher R1–R4 皆驗證終態、退出碼、工作樹、差異與 0 副本／0 bytes。
- **驗收 6（逐掛載 85% 預警與優先順序）**：涵蓋實際 `tmp`／`run` 掃描根與 `ROOT`，他掛載失敗保留正常讀值，`pressured_places` 優先清理達門檻掛載；`supervisor_watchdog.py` 未改動。
- **驗收 7（負例與最後變更回歸）**：保留原六類負例與中斷矩陣，新增 `V9RegressionTests` 同 UID／多執行緒、post-rename `stat` 失敗、外來 `.u-*`、多殘留重占用、稽核失敗與復原衝突回歸。
- **驗收 9（前後用量／每日成長／保留清單／CI／獨審）**：保留每日取樣與 v4／v5 原件，補隔離殘留與未知量進保留清單、`last-error-report.json` 保護 `last-report.json`、`verify_publications()`、CI `53175480289/1` 實查與新版全套回歸。
- **其他卡／已完成／排除項**：共用清冊由 `#2264` 持有未動；`dispatch_engine.py`／`worker_workspace.py` 由 `#2259` 持有未動；Docker 快取／磁碟區維持 README v1 與 `idle-volumes.csv`；排除項（staging／正式／停止他人程序／角色政策）維持不動。

---

v8（裁定 v24，接續 `62b55c0d877c296c1d6a73ecb681fc0b209d47db` 與 PR `#2322`）由 `Antigravity4` 執行（保留協作作者紀錄與 `Codex` 獨審），**嚴格維持 v14、v19、v24 現場限制**：僅在隔離暫存目錄與測試倉庫驗證，未對現場執行清理、`--apply`、`--write-kept-list`、Docker 操作、服務操作、其他工作樹改動或真實程序環境讀取；亦未碰觸 `#2264` 持有的 `docs/audits/code-boundary-inventory.csv`、`supervisor_watchdog.py`、`supervisor.py`、`adapters/*`、`worker_workspace.py` 或任何既有 CSV。**目前的規則以「v8」各節為準**，v1–v7 歷史紀錄、v4（13,155 列）與 v5（6,768 列）清單原件、歷史誤刪已知／未知界線、告警、前後用量、每日成長與保留清單皆完整保留。

## v8 修前重現與修後對照（`62b55c0d` → v8，隔離資料）

以 `$ORCH_SCRATCH_DIR/repro_v24.py`（未寫入專案樹，不輸出真實程序環境或機密）對未修改 `62b55c0d`（`repro_v24_before.json`）與修正後 v8（`repro_v24_after.json`）執行同一組 REOPEN #7 六大類重現（磁碟 98%，5.6 GiB 可用，全程僅用小型隔離夾具）：

| 類別（裁定 v24／REOPEN #7） | `62b55c0d`（修前） | v8（修後） |
|---|---|---|
| 1a. `deleting` 收據寫入後注入隔離區 `cwd` | 仍刪 8,192 bytes，`survives=false` | `kept={"in_use": 1}`，`survives=true`，`removed_bytes=0` |
| 1b. 最終 `unlink` 前置換外來檔案 | 外來檔案遭誤刪（`foreign_preserved=false`） | 改為逐項移至 `.u-<nonce>` 暫名並重驗身分／租約／雜湊，外來檔案完整保留（`foreign_preserved=true`） |
| 1c. 兩次租約間等長原地改寫並保留 `mtime` | 未保存內容遭刪（8,192 bytes，`survives=false`） | staging 前核對 `st_ctime_ns`，staging 後於 `F_WRLCK` 下重算雜湊，`kept={"changed": 1}`，`survives=true`，`removed_bytes=0` |
| 2. 正常期限於 `deleting` 階段耗盡，且另有獨立安全候選 | `c1_restored=false`、`pending` 留存、`c2_progressed=false` | 0 刪除時整份還原（`c1_restored=true`、`pending=false`）；部分刪除／未結 `pending` 採 per-item 封鎖，不阻擋獨立安全候選推進 |
| 3. `>20,000` 筆游標延續、期限受限重驗、Git 管理資料失效與 linked worktree `stash` | `cursor_resumable` 缺失；linked worktree `stashes=0` | 新增 `cursor_resumable` 與期限受限 `_snapshot_valid`；linked worktree 實查 `stash list` 回傳 `1`（失敗則 `None`/`stash_unknown`） |
| 4. 歷史 `last-kept.jsonl` 覆寫與 `prune_sweep_logs` 誤刪 `runs/*` | `v5_preserved=false`；`runs` 2→0 | `last-kept.jsonl` 永不覆寫（`v5_preserved=true`）；`prune_sweep_logs` 僅清逾期 `[0-9]*.jsonl`（`runs` 2→2） |
| 5. 正式 `CodexAdapter` 三輪測試（終態、`exit_code`、根目錄封存、merged exact-source） | 缺 `exit_code` 與 `MERGED` PR 檢查（舊版 `rdir.iterdir()` 僅計子目錄） | 強制驗證 `status="completed"`、`exit_code=0`、`finished_at`、全部根目錄封存，以及 Round 3 刪枝＋`origin/dev` 前進後的 merged exact-source 路徑 |
| 6. 次要掛載 `statvfs` 失敗時 `ROOT` 預警 | `pressure=false`、`warned=false` | 逐掛載獨立 try/except 保留可用結果，次要掛載失敗仍觸發 `ROOT` 85% 預警（`pressure=true`、`warned=true`）並保留 `last_error` |

## v8 改了什麼（僅改核准 4 檔：`.orchestrator/scratch_cleanup.py`、`.orchestrator/test_scratch_cleanup.py`、`.orchestrator/test_watch_events.py` 與本檔；`watch_events.py` 未動）

1. **移除重複掃描／錯誤假設並封閉最後變更窗口（REOPEN #7 #1）**：刪除重複的 `_verify_quarantined_subtree()`（改單一迭代式 `_verify_quarantined_item()` 每次僅開關一個目錄 fd，並回傳 `(err, verified_files[(rel, st, blob)], verified_dirs, dir_ids)`）及未使用方法 `Release.parked`／`Release.parked_dir`；移除「`0o700` 可隔離同 UID」的錯誤假設註解。`_refusal()` 同步註冊隔離區原始與解析路徑至 `_extra_busy_roots`（`_names_from_candidate`／`_names_in_process` 一併納入 `scratch_roots`）。新增 `_open_verified_quarantine_parent()`（逐層核對祖先 inode）與 `_restore_staged_item()`（原子 `renameat2(RENAME_NOREPLACE)`）。`_delete_quarantined_contents()` 統一單檔與目錄刪除流程：逐項以 `_renameat2_noreplace` 移至隔離區內 `.u-<nonce>`（移名前檢查 `st_ctime_ns`，已於本輪移除之硬連結 inode 豁免 `ctime` 變動但仍強制重雜湊），在持有 `F_WRLCK` 租約下重算完整 blob 雜湊並重呼 `refusal()`，最後於 `_uninterrupted()` 內核對身分與租約才按暫名 `unlink`／`rmdir`。
2. **整合正常期限 0 刪除還原與逐項 pending 續作（REOPEN #7 #2）**：`Release` 新增 `staged_item`、`dir_ids`、`pending_file`、`settled_before_exit`、`continued_from`。`settle_release()` 先還原殘留 `staged_item`，只要 `files == 0 and dirs == 0 and staged_item is None`（即使 `deleting_started` 為 True）一律將隔離單位還原回原路徑；若復原衝突或已部分刪除則寫入該項 pending 並只將該 root 加入 `_blocked_pending_roots`。`recover_release()` 獨立處理 `release-pending.json` 與 `pending/*.json`（僅損毀無法解析之 JSON 會設 `_global_pending_corrupt` 全域停刪）；對 `deleting` 階段殘留，先以 `_begin(root)` 約束預算並補記一次 `bytes=0, reclaimed_unknown=True`（若未 `settled_before_exit`），僅在重新驗證 `refusal()`、已發布物件與逐項雜湊／租約全數通過後可核實續作，否則保留 pending 與殘留且放行其他獨立安全候選。
3. **盤點延續、期限受限重驗與 Git 管理資料失效（REOPEN #7 #3）**：將 `cursor_resumable` 與 `cacheable` 分離，超過 `MAX_SNAPSHOT_FILES`（20,000）的游標仍可跨輪續作而不重置。`_snapshot_valid(..., deadline=..., for_cursor=...)` 改回傳 `bool | None`（逾時回 `None` 保留游標並輪替，不誤丟棄），並於 `_list_survivors()` 在呼叫重驗前即檢查剩餘期限。新增 `_git_meta_signatures()`（含 `nonlocal complete` 修正）追蹤 canonical `refs/remotes/origin` 與 linked worktree 的 `HEAD`、`index`、`packed-refs`、`refs`、`refs/stash`、`logs/refs/stash`。`_git_state()` 對 linked worktree 改實查 `stash list`（失敗回 `stashes=None`、`unknown="stash_unknown"`）。
4. **保全 v4／v5 原件與單一原子發布點（REOPEN #7 #4）**：`_write_list()` 永不寫入或覆寫 `last-kept.jsonl`／`last-manual-kept.jsonl`，改寫不可變 `runs/<run_id>-{kept.jsonl,summary.json}` 並於 `publish.lock` 下單次原子替換（含目錄 `fsync`）`last-report.json`（`--apply`）或 `last-manual-summary.json`（`--write-kept-list`）；新增 `read_latest_publication()` 作為單一驗證讀取點。移除 `main()` 中重複覆寫 `last-report.json` 的區塊，確保部分發布失敗保留上一筆有效指標並以 exit 1 返回。`prune_sweep_logs()` 僅清除逾期 `[0-9]*.jsonl`，絕不刪除 `runs/` 或 `last-kept.jsonl`。
5. **正式 `CodexAdapter` 三輪測試補強（REOPEN #7 #5）**：`test_watch_events.py::test_two_round_same_sha_and_different_sha_review_dispatch_reuse_worktree` 強制等待 `worker_runner.py` 寫出終態 `status="completed"`、`exit_code=0` 與非空 `finished_at`（逾時即失敗）；`copy_metrics()` 檢查 `ORCH_SCRATCH_DIR` 全部項目（含根目錄 `.tar.gz` 等單檔封存，並附合成封存自檢）；Round 3 刪除遠端與本機 `task/` 分支並讓 `origin/dev` 超前 `merge_sha`、設定 `merged_at`/`merge_commit`、`resolve_task_sha=None`、`task_pr_ci_status=("MERGED", "success")`，透過包裝 `real_adapter.deliver` 核對 `review_head_immutable=True`、`review_head==sha2`、`HEAD==sha2`、`src/app.py=="v2\n"`、非空 `source_base...sha2` 差異且不含 `v3-dev-moved`。
6. **逐掛載壓力預警（REOPEN #7 #6）**：`maintain_worker_scratch()` 對 `_disk_pressure_paths(config)` 逐項獨立量測 `statvfs`，次要掛載失敗仍以已成功量得的 `ROOT` 使用率觸發 85% 預警與 30 分鐘壓力週期，同時保留錯誤於 `last_error`。未修改 `supervisor_watchdog.py`（維持 `95.0%`、`min_disk_free_gb`、`max_load_1m`）。

## v8 驗收 5：正式 `CodexAdapter` 三輪審查實測

| 輪次 | 情境 | 終態與退出碼 | 工作樹重用 / 數量 | 新增副本或根目錄封存 | 隔離 `TMPDIR` | 差異驗證 |
|---|---|---|---|---:|---|---|
| Round 1 | `T-REVIEW` / `SHA1` | `completed` / `exit_code=0` | `ws1`（`HEAD==SHA1`）/ 1 | 0 / 0 bytes | 空 | `git show`=`v1`、`git diff source_base...SHA1` 含 `+v1` |
| Round 2 | 同任務同 `SHA1` 重審 | `completed` / `exit_code=0` | `ws2==ws1`（`HEAD==SHA1`）/ 1 | 0 / 0 bytes | 空 | `git show`=`v1`、`git diff source_base...SHA1` 含 `+v1` |
| Round 3 | `SHA2`（已 `--no-ff` 合入、刪枝且 `origin/dev` 前進） | `completed` / `exit_code=0` | `ws3==ws1`（`HEAD==SHA2`、`review_head_immutable=True`）/ 1 | 0 / 0 bytes | 空 | `origin/dev...SHA2` 為空；`git diff source_base...SHA2` 含 `+v2` 且不含 `v3-dev-moved` |

## 驗證（v8 隔離測試、回歸與舊版 CI 查核）

- **舊版 `62b55c0d` CI 實查（Run `53168792242`）**：已完成，`conclusion: "success"`（15 項 `success`、10 項依條件 `skipped`、0 項 `failure`；退修前唯一失敗狀態為 `task-review-gate`）。

| 檢查／測試 | 實跑數 | 失敗／錯誤／略過 | 耗時 | 備註 |
|---|---:|---:|---:|---|
| `repro_v24.py`（`62b55c0d` → v8） | 8 子項 | 修前 7/8 重現（另靜態核對確認 `62b55c0d` 缺 `exit_code`／`MERGED`）→ 修後 0/8 | ~10s | 存於 `$ORCH_SCRATCH_DIR/repro_v24_{before,after}.json` |
| `uv run pytest .orchestrator/test_scratch_cleanup.py -k "V8RegressionTests or V7RegressionTests or V6RegressionTests or V5RegressionTests"` | 38 | 0 / 0 / 0 | 27s | 31 fork warnings（既有 harness）；含 Barrier(2) cwd/換名/等長改寫、>20,020 筆游標、並行讀寫與次要掛載失敗 |
| `uv run pytest .orchestrator/test_scratch_cleanup.py` | 144 | 0 / 0 / 0 | 2m37s（含上列 V5–V8） | 182 fork warnings（既有 harness）；含 `ProgressTests` 跨輪隔離續作 |
| `uv run pytest .orchestrator/test_watch_events.py -k "test_two_round_same_sha_and_different_sha_review_dispatch_reuse_worktree"` | 1 | 0 / 0 / 0 | 9.12s（real 13.69s） | 正式 `CodexAdapter` 三輪終態／退出碼／根目錄封存／merged exact-source |
| `uv run pytest .orchestrator/test_watch_events.py` | 23 | 0 / 0 / 0 | real 5m42.77s | 全檔通過 |
| `uv run pytest .orchestrator/test_supervisor.py -k "worker_prompt or maintain_worker_scratch or scratch"` | 7 | 0 / 0 / 0 | real 9.78s | supervisor scratch 接線回歸 |
| `uv run pytest .orchestrator/test_supervisor_watchdog.py .orchestrator/test_supervisor_scope_injection.py .orchestrator/test_worktree_cleanliness.py` | 114 | 0 / 0 / 0 | real 55.41s | 1 fork warning |
| `uv run ruff check`（4 檔）＋ `git diff --check` ＋ `check_code_boundaries.py`（1,789 檔） | 4 檔 / 1,789 檔 | 0 / 0 / 0 | <5s | 全數通過 |

- **差異規模**：相較 `62b55c0d` 本輪修改 `scratch_cleanup.py`、`test_scratch_cleanup.py`、`test_watch_events.py`（`3 files changed, 1680 insertions(+), 423 deletions(-)`）加上本檔 v8 章節；磁碟維持 98%（5.6 GiB 可用），未造成任何暫存膨脹。
- **尚未上線項目**：線上派工器仍需待合併後由 Ops 切換 runtime 生效；現場清理、Docker 操作與服務切換依 v14／v19／v24 維持不執行。

### 裁定 v24【完整盤點】逐項對照

- **驗收 1（逐份盤點、占用與 Git 狀態）**：`_git_state()` 對 linked worktree 實查 `stash list`（失敗明列 `unknown`）；`_git_meta_signatures()` 涵蓋 `HEAD`、`index`、`refs`、`stash`、`refs/remotes/origin`；`_extra_busy_roots` 覆蓋隔離區原始與解析路徑。
- **驗收 2（未保存內容與可達提交證明）**：移除重複 `_verify_quarantined_subtree()`，改逐項 `.u-<nonce>` staging＋移名前 `st_ctime_ns` 核對＋持有 `F_WRLCK` 重雜湊＋移後 `refusal()`，兩次租約間等長改寫零誤刪。
- **驗收 3（工作樹與歷史證據保護）**：現用工作樹、`v4`／`v5` 原件（`last-kept.jsonl` 永不覆寫）、`runs/` 不可變對照（不納入 `prune_sweep_logs()`）與未結 pending 皆完整保留；復原以 `RENAME_NOREPLACE` 拒絕覆蓋。
- **驗收 4（四類占用及跨輪清理進度）**：修正 `>20,000` 筆 `cursor_resumable` 續作、期限受限 `_snapshot_valid()`、正常期限 0 刪除還原與 per-item pending（不阻塞獨立安全候選）。
- **驗收 5（正式審查副本減量）**：正式 `CodexAdapter` 三輪實測皆取得 `completed`、`exit_code=0`、0 副本與 0 根目錄封存，驗證同版重審、換版與 true merged exact-source 路徑。
- **驗收 6（磁碟預警與壓力模式）**：逐掛載保留成功用量，次要掛載 `statvfs` 失敗仍觸發 `ROOT` 85% 預警與壓力週期；watchdog 保護門檻未動。
- **驗收 7（六類保留負例及最後變更窗口）**：保留原六類負例，新增 `V8RegressionTests` 的 `Barrier(2)` `cwd`、換名、等長保留 `mtime` 改寫、正常期限與中斷續作回歸。
- **驗收 9（前後用量、每日成長、保留清單與交付查核）**：沿用既有每日用量及歷史已知／未知對帳，新增單一原子發布點、`read_latest_publication()` 並行讀寫一致性、部分發布失敗不毀損舊指標、舊版 CI 實查與新版全套驗證。
- **已完成（Docker 快取與磁碟區界線、部署與角色政策限制）**：維持既有 README／CSV 紀錄與 v14／v19／v24 現場限制，未修改 watchdog、部署或角色政策。

---

v7（裁定 v21，接續 `d4340df010ec9736a55e254d60725c04e56343ad` 與 PR `#2322`）由 `Antigravity` 經原生唯一租約執行（保留協作作者紀錄與 `Codex` 獨審），**嚴格維持 v14 現場限制**：僅在隔離暫存目錄與測試倉庫驗證，未對現場執行清理、`--apply`、`--write-kept-list`、Docker 清理、服務操作、其他工作樹或真實程序環境；亦未碰觸 `#2264` 持有的共用清冊 `docs/audits/code-boundary-inventory.csv`、`supervisor_watchdog.py`、`supervisor.py`、`adapters/*`、`templates/*`、`worker_workspace.py` 或任何既有 CSV。**目前的規則以「v7」各節為準**，v1–v6 歷史紀錄、v4（13,155 列）與 v5（6,768 列）清單原件、歷史誤刪已知／未知界線、告警、前後用量、每日成長與保留清單皆完整保留。

## v7 修前重現與修後對照（`d4340df0` → v7，隔離資料）

以 `$ORCH_SCRATCH_DIR/repro_v21.py`（未寫入專案樹，不輸出真實程序環境或機密）對未修改 `d4340df0`（`repro_v21_before.json`）與修正後 v7（`repro_v21_after.json`）執行同一組六類退修重現：

| 類別（裁定 v21／`d4340df0` 退修） | `d4340df0`（修前） | v7（修後） |
|---|---|---|
| 1. 復原失敗仍清收據；`recover_release` 依名稱消失入帳 | 復原失敗後 `pending` 遺失（`false`）、停放殘留；未核實身分仍入帳未知 bytes（`true`） | 保留 `release-pending.json`（`stage: "restore_failed"`）與隔離副本，外來內容完整；未知回收量記 `0` 與 `reclaimed_unknown: true`（`false`） |
| 2. 最後核對與刪除分離；目錄還原可覆蓋新建空目錄 | 目錄 `_put_back` 覆蓋新建空目錄（`true`），無 `renameat2(RENAME_NOREPLACE)` | 整份移入私有 `0o700` 隔離區，檔案與目錄復原皆採原子 `_renameat2_noreplace`（`EEXIST` 拒絕覆蓋）（`false`） |
| 3. 多層相對別名（`././link`）及同 UID 不可讀／root 持有程序節點漏判 | `././link` 漏判（`true`）；同 UID root 持有節點豁免為安全（`true`） | 剝除所有前導 `.` 區段並完整解析；`_is_kernel_restricted` 僅豁免異 UID，同 UID 不可讀一律 fail-closed 為 `occupancy_unknown`（`false`） |
| 4. 盤點原因缺 Git、跨項硬連結／巢狀掛載重複計數、缺少每輪不可混用報表 | `excluded` 缺 `git`；硬連結計 `16384`（應 `8192`）；巢狀掛載計 `2`（應 `1`）；無 `runs/` | 全原因皆含 `git` 或明確 `unknown`；硬連結跨項去重（`8192`）；巢狀掛載只計 `1`；每輪不可變 `runs/<run_id>-{kept.jsonl,summary.json}`（`false`） |
| 5. `watch_events` 對已合併 PR 提示 `git diff origin/dev...<sha>` 得空差異 | 合併後 `origin/dev...<sha>` 為空，提示未帶 `source_base...source_head`（`true`） | 改用 `dispatch_policy` 核實的 `source_base...source_head`，移除空差異 `origin/dev...` 提示（`false`） |
| 6. 磁碟預警取樣 `state_file.parent` 而 watchdog 使用 `ROOT` | `ROOT=90%`、`state_file.parent=20%` 時未觸發預警（`false`） | `_disk_pressure_paths` 一律涵蓋 `common.ROOT`（等於 `watchdog.ROOT`），取各掛載最大值（`true`） |

## v7 改了什麼（僅改核准五檔：`.orchestrator/scratch_cleanup.py`、`.orchestrator/test_scratch_cleanup.py`、`.orchestrator/watch_events.py`、`.orchestrator/test_watch_events.py` 與本檔）

並已移除被取代的逐檔就地停放舊方法（`_delete_file`、`_verify_parked_file`、`_unlink`、`_delete_directories`、`_remove_directory`、`_record_release`、`_put_back_parked`，淨精簡約 289 行死碼）。

1. **整份私有隔離區與原子 `renameat2(RENAME_NOREPLACE)`（退修 1、2）**：捨棄無法證明安全的就地逐檔拆除（`_release_checkout` 僅在 100% 檔案已證明已發布時進入 `_delete`，否則整份保留）；`_delete()` 以 `_renameat2_noreplace` 原子移入同檔案系統 `0o700` 隔離區（優先 `report_dir/.quarantine/<release_id>`，跨掛載或無 `report_dir` 時退至 `.scratch-cleanup-q-<release_id>` 並由 `_entries()` 略過）。於隔離區內完成 `refusal()`（含隔離區占用與掛載檢查）、`O_NOFOLLOW` 全樹重走、`F_SETLEASE(F_WRLCK)` 租約、雜湊後 `stat`／租約複核及再次 `refusal()`，才寫入 `stage: "deleting"` 並以 `dir_fd` 刪除，釋放位元組改取 `os.unlink` 前即時 `cur.st_nlink == 1` 與 `cur.st_blocks * 512`。`_put_back()` 對檔案與目錄一律採 `_renameat2_noreplace`，`_restore_parked()` 依布林回傳值決定是否清除 `parked_now`，失敗則保留 `parked_now` 與 `release-pending.json`（`stage: "restore_failed"`）供下輪接續。`recover_release()` 絕不依路徑消失認列回收量，未知者一律記 `bytes: 0, files: 0, dirs: 0, reclaimed_unknown: true`。
2. **多層相對別名與同 UID 不可讀 fail-closed（退修 3）**：`_names_in_process()` 剝除所有前導 `.` 與空區段（支援 `././link`、`.//./sub/./link`），`_resolve_real()` 排除尾端 `/.` 與 `//` 快路徑。`_is_kernel_restricted()` 簡化為 `proc_uid != self.uid`（不再豁免同 UID 的 root 持有或 `CapPrm` 節點，如 nondumpable `codex` 程序），同 UID `exe` 不可讀亦 fail-closed 為 `occupancy_unknown`（不記錄環境內容）；正面命中的 `in_use`／`worktree` 仍優先回報。
3. **統一盤點、快照失效、硬連結／掛載去重、分階段 Git 查詢與並行發布（退修 4）**：移除 `_measure()` 的 `SETTLED_REASONS` 跳過條件，讓 `excluded`／`in_use`／`open_task`／`recent`／`mentioned` 皆補齊只讀 Git 狀態或明確 `unknown`（未量測／未走訪／不可讀／子掛載列皆帶 `git: {"unknown": ...}`）。游標與快取綁定 `root_identity`、`root_sig`、`dir_sigs` 與 `file_sigs`（逾上限標 `cacheable: false`），任一變動即失效重掃。`_list_survivors()` 進行跨項硬連結 `(st_dev, st_ino)` 全域去重，`_write_list()` 僅以 `submount_excluded` 列去重計算 `submounts_excluded`。所有 `_git()` 呼叫（含 `_registered_worktrees`、`_project_tree`）皆傳遞剩餘 `deadline`。`_git_state()` 改為可持久化分階段（`status` → `refs` → `published`），達重試上限（`MAX_GIT_STAGE_ATTEMPTS=2`）時明確標記 `git_incomplete: true` 與 `git_query_incomplete`（不無限重試）。發布改寫不可變 `runs/<run_id>-kept.jsonl` 與 `runs/<run_id>-summary.json`，並在 `publish.lock` 下原子成對更新最新指標（`--apply`：`last-kept.jsonl`＋`last-report.json`；`--write-kept-list`：`last-manual-kept.jsonl`＋`last-manual-summary.json`，絕不覆寫 `--apply` 指標或建立 `last-report.json`/`progress.json`/`sweep.lock`/`[0-9]*.jsonl`）。`prune_sweep_logs()` 併清逾期 `runs/*-{kept.jsonl,summary.json}`。
4. **已合併審查差異指引（退修 5，`watch_events.py`）**：`build_snapshot()` 傳遞 `source_base` 與 `source_head`；`render_wakeup_message()` 於 `review_ready_dispatch`／`status:review` 輸出 `git diff <source_base>...<source_head>`（若 `dispatch_engine.build_dispatch_event` 裁切掉 `review_submission`，則於 SHA 吻合時從 `load_status(config)` 讀取不可變 `source_base`/`source_head`），移除合併後會得空差異的 `git diff origin/dev...<sha>`。
5. **磁碟預警對齊 watchdog `ROOT`（退修 6）**：`_disk_pressure_paths(config)` 一律納入 `common.ROOT`（與 `supervisor_watchdog.ROOT` 同源）、`repo_root_for_config(config)` 及 `state_file.parent`（依 `st_dev` 去重），`maintain_worker_scratch()` 取最大使用率，在任一掛載達 `>=85.0%` 即告警並縮短為 30 分鐘壓力週期。未動 `supervisor_watchdog.py`（維持 `95.0%`、`min_disk_free_gb`、`max_load_1m`）。

## v7 驗收 5：正式 `CodexAdapter` 三輪審查實測（`test_watch_events.py::test_two_round_same_sha_and_different_sha_review_dispatch_reuse_worktree`）

經正式 `watch_events.run_scan` → `supervisor.process_queue` → 真實 `prepare_worker_workspace`（`_PREPARE_WORKSPACE`）→ 真實 `CodexAdapter` → `BaseAdapter.spawn_cli_delivery` → `spawn_background_process`（僅將 CLI 指向隔離暫存內的輕量 `fake-codex` 執行腳本與隔離 `TMPDIR`／`logs`），實測每輪 adapter 依 `run_id` 配出的真實 `ORCH_SCRATCH_DIR`：

| 輪次 | 情境 | 正式 adapter 配出之 scratch | 指向同一核實工作樹 | 額外工作樹數 | 新增完整副本數 | 新增副本 bytes | 隔離 `TMPDIR` | 差異驗證 |
|---|---|---|---|---:|---:|---:|---|---|
| Round 1 | `T-REVIEW` / `SHA1` | `worker-runtime/scratch/codex-<run1>` | `ws1`（`HEAD == SHA1`） | 1 | 0 | 0 | 空 | `git show`=`v1`、`git diff source_base...SHA1` 含 `+v1` |
| Round 2 | 同任務同 `SHA1` 重審 | `worker-runtime/scratch/codex-<run2>` | `ws2 == ws1`（`HEAD == SHA1`） | 1 | 0 | 0 | 空 | `git show`=`v1`、`git diff source_base...SHA1` 含 `+v1` |
| Round 3 | 同任務不同 `SHA2`（已 `--no-ff` 合入 `origin/dev`） | `worker-runtime/scratch/codex-<run3>` | `ws3 == ws1`（`HEAD == SHA2`） | 1 | 0 | 0 | 空 | `origin/dev...SHA2` 為空；喚醒指示 `git diff source_base...SHA2` 含 `+v2` |

三輪皆為獨立 `codex-*` scratch（僅含小型 `review-note.txt`（<256 bytes）與 `adapter-receipt.json`），零完整副本與零外溢暫存。

## v7 四類占用、覆蓋率與歷史誤刪界線重驗（沿用 v14 現場限制，不重跑現場掃描）

- **四類占用（v1 現場實測，保留原文未改寫）**：`excluded` 471 項 / 23.7 GiB、`recent` 591 項 / 10.3 GiB、`unsaved_git` 336 項 / 7.2 GiB、`mentioned` 30 項 / 2.7 GiB（另有 `in_use` 134 項 / 23.4 GiB，共 1,568 項 / 67.5 GiB；見 `inventory-before.csv`）。
- **歷史清單原件保留與覆蓋率**：v4 `live-kept-merged.jsonl`（13,155 列，SHA-256 `3134c21c7cfc69e660fe1fe20c1ac626eab3d634d699718d8b1cf4833143607b`）與 v5 `last-kept.jsonl`（6,768 列，`unmeasured=2,945`、`unvisited=2,257`，SHA-256 `011589aadc3327651e2a30704fe5ffa628b7b51135c5a5d04be9241800057abc`）原件皆完整保留、未覆寫；v7 新版報表經隔離回歸重驗全原因覆蓋、跨項硬連結去重、巢狀掛載單計、統一 Git 狀態與 `reconciliation` 對帳（並發三程序 `--apply`＋兩路不同內容 `--write-kept-list` 皆產出獨立不可混用且各自 SHA-256 吻合的 `runs/<run_id>-{kept.jsonl,summary.json}`）。
- **歷史誤刪已知／未知界線**：v1 清理時 `DEV-FIX-B35D37E9077FD32D-DEV` 13 份副本與 `DEV-FIX-B8BE93440BB7354F`（見 `released-reconciled.csv`）於當時狀態為 `in_progress` 且另有輪次執行，刪除當下之實際程序占用證據未留存，持續明列為「未知」不回填猜測；新版 `recover_release()` 遇舊版／缺身分／`deleting` 階段中斷亦一律以 `bytes: 0, reclaimed_unknown: true` 區分已知與未知。

## 驗證（v7 隔離測試與回歸）

| 檢查／測試 | 實跑數 | 失敗／錯誤／略過 | 耗時 | 備註 |
|---|---:|---:|---:|---|
| `repro_v21.py`（`d4340df0` → v7，死碼清理後重跑） | 6 類 | 修前 6/6 重現 → 修後 0/6 | <10s | 存於 `$ORCH_SCRATCH_DIR/repro_v21_{before,after}.json` |
| `uv run pytest .orchestrator/test_scratch_cleanup.py -k "V7RegressionTests or V6RegressionTests or V5RegressionTests"` | 30 | 0 / 0 / 0 | 1m16s | 負例／同步屏障／跨掛載預警／並發發布優先跑 |
| `uv run pytest .orchestrator/test_scratch_cleanup.py` | 136 / 236 subtests | 0 / 0 / 0 | 121.17s（elapsed 136s） | 180 fork warnings（既有測試 harness） |
| `uv run pytest .orchestrator/test_watch_events.py` | 23 / 97 subtests | 0 / 0 / 0 | 1032.70s（elapsed 1056s） | 含已合併差異與真實 `CodexAdapter` 三輪實測 |
| `uv run pytest .orchestrator/test_supervisor.py -k "worker_prompt or maintain_worker_scratch or scratch"` | 7 / 13 subtests | 0 / 0 / 0 | 15.51s（elapsed 34s） | 823 deselected |
| `uv run pytest .orchestrator/test_supervisor_watchdog.py .orchestrator/test_supervisor_scope_injection.py .orchestrator/test_worktree_cleanliness.py` | 114 / 447 subtests | 0 / 0 / 0 | 125.18s（elapsed 149s） | 1 warning（既有 `os.fork` 提醒） |
| `uv run ruff check`（4 檔）＋ `git diff --check` ＋ `check_code_boundaries.py`（1,788 檔） | 4 檔 / 1,788 檔 | 0 / 0 / 0 | 2m11s | 全數通過 |

- **差異規模（vs `d4340df0`）**：`4` 檔 `+2,512/-966`（再加本檔 v7 章節更新），未修改核准範圍外檔案；與 `origin/dev`（`359b6d61e0`）同步後僅含本任務 10 檔（5 修改＋5 未動歷史 CSV）。
- **尚待核實**：推送新 SHA 後重跑適用 CI 並交 `Codex` 同分支獨立審查；現場主機清理與線上 runtime 切換依 v14／v19 維持隔離驗證，不在本輪執行。

### 裁定 v21【完整盤點】逐項對照

- **驗收 1（逐項盤點與程序占用）**：已修補多層相對別名（`././link`）及同 UID 不可讀／root 持有節點 fail-closed（含真實 `prctl(PR_SET_DUMPABLE=0)` 測試）；各保留原因皆補齊 Git 狀態或明確 `unknown`。
- **驗收 2（可達提交、未保存內容及安全釋放）**：保留逐檔證明與替換歷史拒絕測試，捨棄就地逐檔拆除改採整份私有隔離區＋最終變更同步屏障（`threading.Barrier(2)`）＋租約與雜湊後複核，無法確證整份保留。
- **驗收 3（工作樹、歷次執行與不可刪資料）**：沿用全部輪次與封存更正保護；`_restore_parked()` 依回傳值保留 `parked_now` 與 `release-pending.json`，`_put_back()` 以 `renameat2(RENAME_NOREPLACE)` 拒絕覆蓋。
- **驗收 4（清理成因、四類占用與盤點延續）**：補齊跨輪替換／內容變動失效、分階段慢查詢與 `git_incomplete`、跨項硬連結與巢狀掛載單計、剩餘 deadline 傳遞，並維持四類原因與覆蓋率實測。
- **驗收 5（正式重審副本減量）**：`watch_events.py` 改用 `source_base...source_head` 並覆蓋已合併 PR；以真實 `CodexAdapter` 經 `BaseAdapter.spawn_cli_delivery` 配出每輪獨立 scratch，實測三輪 0 副本、0 bytes、1 工作樹重用。
- **驗收 6（磁碟預警及清理優先順序）**：`_disk_pressure_paths()` 對齊 `supervisor_watchdog.ROOT`，補齊不同掛載與 `84.9%`/`85.0%` 兩側測試，維持原 `95.0%` 硬碟與負載保護。
- **驗收 7（負例與中斷復原回歸）**：保留未提交、未推送、非 Git 未知檔、外部連結、使用中案例，並新增隔離區復原衝突、最終換名、隔離／刪除階段 `SIGKILL`、`Barrier(2)` 並發換檔／換目錄回歸，確認零誤刪與零未知 bytes 入帳。
- **驗收 9（前後用量、每日成長與交付對帳）**：保留既有每日取樣、v4／v5 原件與歷史誤刪已知／未知區分；補齊三程序並發不同內容發布各自不可混用且可獨立對帳的 `runs/<run_id>-{kept.jsonl,summary.json}`。
- **已完成（驗收 8 Docker 快取／磁碟區、驗收 10 部署與現場界線）**：維持既有紀錄與 v14／v19 限制，本輪未追加現場操作或調整角色政策／服務。

---

v6（合併裁定 v18、v19，對應退修 v16、v17 全部七項及驗收 5 擴檔）由協作代理 `Antigravity3` 接續 `a910858c3e84857e76e720d1fd75106919c66c6c`（保留 `Claude2` 原責任與 `Codex` 獨審），**嚴格維持 v14 現場限制**：僅在隔離暫存目錄與測試倉庫驗證，未對現場執行刪除、`--apply`、`--write-kept-list`、Docker 清理、停止程序或設定變更；亦未碰觸 `#2250` 持有的共用清冊、DEV-4 持有的 `worker_workspace.py`、`templates/wakeup.txt`、`supervisor_watchdog.py` 或任何既有 CSV。**目前的規則以「v6」各節為準**，v1–v5 歷史紀錄、v4（13,155 列）與 v5（6,768 列）清單原件、歷史誤刪已知／未知界線、告警、前後用量、每日成長、四類原因與保留清單皆完整保留。

## v6 修前重現與修後對照（`a910858c` → v6，隔離資料）

以 `$ORCH_SCRATCH_DIR/repro_v16_v17.py`（未寫入專案樹，不輸出真實程序環境或機密）對未修改 `a910858c`（`repro_v16_v17_before.json`）與修正後 v6（`repro_v16_v17_after.json`）執行同一組七類重現：

| 類別（v16／v17） | `a910858c`（修前） | v6（修後） |
|---|---|---|
| 1. 停放後 `refusal()` 期間換檔／換目錄 | 換入檔案與目錄皆被刪（`true`） | 皆保留不誤刪、不覆蓋（`false`） |
| 2. 一般符號連結別名、跨輪改指、無斜線相對值、無法讀取 `environ` | 四項全漏／誤刪（`true`） | 四項全擋下保留（`false`） |
| 3. 巢狀空目錄移除後 `SIGKILL`；`root_identity` 不符時搬動停放檔 | `pending` 被刪且 0 稽核；先搬檔再驗身分（`true`） | 記稽核列（`dirs>=1`）；先驗身分不搬檔、保留 `pending`（`false`） |
| 4. 本地 `git replace`／`.git/info/grafts` 冒充已推送歷史 | 兩者皆誤刪未推送檔（`true`） | 兩者皆保留為 `unproven`（`false`） |
| 5. 封存 `done` 更正為 `blocked`；`workers: null`／`tasks: null` | 更正後仍刪；錯型別空值放行（`true`） | 保留為 `open_task`；錯型別 fail-closed 為 `state_unknown`（`false`） |
| 6. settled 原因跳過、不可讀記為 0、寫報表失敗仍回 0 | `excluded` 未量、不可讀記 `0`、退出碼 `0`（`true`） | 全原因可量、不可讀為 `null`、退出碼 `1`（`false`） |
| 7. `watch_events.render_wakeup_message` 同 SHA 重用指引 | `review_ready_dispatch`／`status:review` 缺指引（`true`） | 兩分支皆含唯讀重用、禁全庫複製與獨立 scratch 指引（`false`） |

## v6 改了什麼（僅改核准五檔：`.orchestrator/scratch_cleanup.py`、`.orchestrator/test_scratch_cleanup.py`、`.orchestrator/watch_events.py`、`.orchestrator/test_watch_events.py` 與本檔）

1. **停放後身分核對與安全還原（v16 #1、#3）**：新增 `_ParkedItem` 與共用 `_verify_parked_file`／`_verify_parked_dir`。`os.rename` 停放後於 `_uninterrupted()` 內記錄實際 inode（使改名前被替換的新檔仍能安全放回，而 `refusal()` 期間換入的外來檔案／符號連結／目錄絕不會被刪或被 `_put_back` 搬動）。`os.unlink`／`os.rmdir` 前於同一個 `_uninterrupted()` 區段重核父目錄 `_is_in_place` 與停放項目 inode／內容／租約。`settle_release()` 還原前亦核對父目錄身分。`_refusal()` 掃描期間暫時納入頂層停放名。
2. **復原前身分核對與巢狀空目錄稽核（v16 #3）**：`_record_release()` 保存 `root_identity`、`root_parent_identity`、含 inode 的 `files` 與反向序 `dirs`。`recover_release()` 在觸碰任何停放項目之前先核實根是否在 scratch 範圍、父目錄與根身分；舊版 `worktree`、缺身分或身分不符者**絕不搬動停放檔**、只補記一次 `identity_unverified: true` 並保留 `release-pending.json`。缺失統計同時納入 `files` 與 `dirs`（巢狀空目錄移除後即使根目錄仍在且 0 檔遺失也會記稽核列）；復原未完成則保留 `release-pending.json` 並標 `recovery_incomplete: true`。
3. **每次重解的占用判斷與效能（v16 #2）**：移除跨掃描 `_names_in` 快取，改用嚴格單次掃描內快取（`scan_known`、`realpath_cache`、`missing_cache`、`dir_entries_cache`、`field_cache`、`cand_cache`），確保別名改指即時生效。所有絕對路徑與相對 `cwd`（含無斜線名稱）皆可解析符號連結；`_has_dotdot_segment` 僅匹配真實 `..` 路徑段。`proc`、`fd`、`cwd`、`cmdline`、`environ` 無法查證時記 `occupancy_unknown` 並保留（真實 `/proc` 僅豁免他帳號、root 持有項目與具 `CapPrm` 之系統程序，假 `/proc` 嚴格 fail-closed；不輸出任何環境內容）。實測真實 `/proc` 掃描（3 輪）：由初始 3.9s / 1.7s 降至 **0.870s、0.934s、0.823s**（`occ_err=None`）。
4. **封存更正與嚴格 schema（v17 #6）**：`_refresh_truth()` 移除 `or {}`／`or []` 錯型別轉空集合，強制驗證 `workers` 為 dict、`tasks` 為 dict list（且 `id` 為非空字串、`status` 若存在須為字串）；單一非 dict worker 項目仍由 `_run_ended()` fail-closed 為 `active_run`。封存查詢改經既有正式入口 `task_archive.load_archived_snapshot` 與 `task_archive.load_archived_task`，快取同時鍵合快照與更正檔簽章；live `done` 若存在更正檔亦 fail-closed 為 `blocked`。
5. **排除本地歷史替代與 Git 剩餘預算（v16 #4、v17 #7）**：`_git()` 一律帶 `--no-replace-objects`、`GIT_NO_REPLACE_OBJECTS=1`、`GIT_GRAFT_FILE=/dev/null` 並遵守剩餘 `deadline`；`_published()` 失敗／逾時回傳 `None`（視同無證明，全部保留），`_share_end` 補償亦受 `self.deadline` 約束。`_git_state()` 遵守剩餘盤點預算，逾時回 `{"unknown": "no time"}`。
6. **盤點公平性、延續量測、不可讀為 `null`、硬連結／子掛載對帳與並行發布（v16 #5、v17 #7）**：移除對 `SETTLED_REASONS` 的量測排除，排序改以 `(attempted_at, not undecided, entry.name)` 確保所有未走訪項目先獲得機會；`_measure()` 以 `cursor` 跨輪延續大項，遇不可讀子樹或子掛載一律記 `null`（`unreadable: true`／`submount_excluded: true`，絕不填 0），區分 `apparent_bytes` 與去重硬連結後的實體 `allocated_bytes`（`bytes`），輸出 `hardlink_duplicates`、`hardlink_duplicate_bytes`、`submounts_excluded` 與 `reconciliation` 區塊（不含絕對宿主路徑）。`_write_list()` 改用 `tempfile.NamedTemporaryFile` 唯一暫存並 `fsync` + `chmod 0644` + `os.replace`；寫入失敗標 `write_failed: true` / `kept_list.written: false` 並於 `main()` 回傳退出碼 `1`。
7. **驗收 5 接入正式審查喚醒（`watch_events.py`）**：於 `render_wakeup_message` 的 `review_ready_dispatch` 與 `status:review` 分支沿既有 `branch_work_guardrails` 加入同 SHA 重審指引（重用已核實唯讀工作樹、以 `git show <sha>:<path>`／`git diff origin/<base>...<sha>`／`git ls-tree -r <sha>` 唯讀查詢、禁止 `git archive`／`cp -r`／`git clone` 解包完整副本到 `$ORCH_SCRATCH_DIR` 或 `/tmp`、維持每輪獨立可寫 scratch、不同 SHA 仍以唯讀查詢核對差異）。未動 `templates/wakeup.txt` 與 `worker_workspace.py`，並刪除原 `test_scratch_cleanup.py` 中繞過正式派工的直接 `git show` 示範測試。

## v6 驗收 5 正式派工實測（`test_watch_events.py::test_two_round_same_sha_and_different_sha_review_dispatch_reuse_worktree`）

經正式 `watch_events.run_scan` → `supervisor.process_queue` → 真實 `prepare_worker_workspace`（`_PREPARE_WORKSPACE`）連跑三輪隔離審查（真實 git 倉庫與裸遠端）：

| 輪次 | 情境 | 正式喚醒含指引與 SHA | 指向同一核實工作樹 | 額外工作樹數 | 新增完整副本數 | 新增副本 bytes | 獨立 scratch |
|---|---|---|---|---:|---:|---:|---|
| Round 1 | `T-REVIEW` / `SHA1` | 是（`review_ready_dispatch` + `git show SHA1`） | `ws1`（`HEAD == SHA1`） | 1 | 0 | 0 | `codex-r1` |
| Round 2 | 同任務同 `SHA1` 重審 | 是（`review_ready_dispatch` + 重用唯讀工作樹） | `ws2 == ws1`（`HEAD == SHA1`） | 1 | 0 | 0 | `codex-r2`（保留 `r1` 筆記） |
| Round 3 | 同任務不同 `SHA2` 對照 | 是（`review_ready_dispatch` + `git show SHA2`） | `ws3 == ws1`（`HEAD == SHA2`） | 1 | 0 | 0 | `codex-r3`（`git diff SHA1..SHA2` 見 `+v2`） |

正式派工鏈無其他完整副本複製點：`adapters/base.py:146-170` 僅建立每輪獨立空 `ORCH_SCRATCH_DIR`，`worker_workspace.py` 重用同一任務工作樹（未修改）。

## 驗證（v6 隔離測試與回歸）

| 檢查／測試 | 實跑數 | 失敗／錯誤／略過 | 耗時 | 備註 |
|---|---:|---:|---:|---|
| 真實 `/proc` `_process_names()` 基準（3 輪） | 3 | 0 | 0.870s / 0.934s / 0.823s | `occ_err=None` |
| `repro_v16_v17.py`（`a910858c` → v6） | 7 類 | 修前 7/7 重現 → 修後 0/7 | ~15s / <5s | 存於 `$ORCH_SCRATCH_DIR/repro_v16_v17_{before,after}.json` |
| `uv run ruff check`（4 檔）+ `check_code_boundaries.py`（1,788 檔）+ `git diff --check` | 4 檔 / 1,788 檔 | 0 | 39s | 全數通過 |
| `uv run pytest .orchestrator/test_scratch_cleanup.py` | 124 / 263 subtests | 0 / 0 / 0 | 101.56s | 含 `V6RegressionTests` 全組（v5 為 113 / 213.9s） |
| `uv run pytest .orchestrator/test_watch_events.py` | 22 / 97 subtests | 0 / 0 / 0 | 375.80s | 含正式喚醒三輪重審整合測試 |
| `uv run pytest .orchestrator/test_supervisor.py -k "worker_prompt or maintain_worker_scratch or scratch"` | 7 / 13 subtests | 0 / 0 / 0 | 4.35s | 823 deselected |
| `uv run pytest .orchestrator/test_supervisor_watchdog.py .orchestrator/test_supervisor_scope_injection.py .orchestrator/test_worktree_cleanliness.py` | 114 / 447 subtests | 0 / 0 / 0 | 82.51s | 相關模組未動，1 warning（既有 `os.fork` 提醒） |

- **前版 `a910858c` CI 狀態**：GitHub Actions 全數通過或依條件略過（無失敗 job）；唯一失敗項目為退修觸發的 `task-review-gate`。新 SHA 將於推送送審後核對必要 CI 與 `Codex` 獨審。
- **現場限制與歷史原件保留**：v6 未操作現場暫存／Docker／服務／設定，未重寫 `v4`（`live-kept-merged.jsonl`，13,155 列）或 `v5`（`last-kept.jsonl`，6,768 列）清單原件。

---

v5（合併裁定 v11、v12）接續 `053b3ec0395ee688012afa7417cf1186549d0df7`，只在隔離資料上驗證刪除行為；現場只執行嚴格唯讀的 `--write-kept-list --listing-seconds 240`（不帶 `--apply`，詳見 v5 紀錄），未清理現場、未操作 Docker、未停止他人程序、未修改 CSV 或設定。v4 接續 `1fbccf5c`（裁定 v7），只在隔離資料上驗證刪除行為；現場只做了唯讀盤點，沒有刪除、移動或改寫任何檔案。v3 接續 `c8ba59e5`，只在隔離資料上驗證，沒有清理現場、操作 Docker、停止他人程序或改設定。v2（接續 PR `#2322` / `df5f81a4078479c9173cb6725dc0ed9aaeb25af3`）**未**再次清理現場資料、**未**操作 Docker 資源、**未**停止任何程序，也**未**修改 `supervisor_watchdog.py`、`docs/audits/code-boundary-inventory.csv` 或既有的四份 CSV（`inventory-before.csv`、`released.csv`、`kept.csv`、`idle-volumes.csv`）。

## 結果

| | 可用空間 | 使用率 |
|---|---|---|
| 開卡時（卡片記載） | 4.2 | 99% |
| v1 開工 07:21Z | 8.1 | 97% |
| 清 Docker 建置快取後 07:29Z | 22.0 | 91% |
| v1 清理全部完成 08:06Z | 32.3 | 87% |
| v2 唯讀量測 08:52Z（watchdog 指標） | 30.03 | 87.54% |
| v3 唯讀量測 10:39Z（watchdog 指標） | 22.91 | 90.5% |
| v4 唯讀量測 12:37Z（watchdog 指標） | 19.23 | 92.0% |

- `df -h /`（08:52Z 前後唯讀確認）：242G 總量、212G 已用、31G 可用、88%（`df -B1 /`：258,906,374,144 total / 226,640,044,032 used / 32,249,552,896 avail）。
- 建置快取（v1 記錄）：清掉 2 小時以上沒用過的 13.68 GB；v2 未操作 Docker。
- 映像（v1 記錄）：移除 7 個沒有容器使用的舊甘特圖映像，約 3.1；v2 未操作 Docker。
- 暫存（v1 記錄）：釋放 25 份專案副本與 9 個閒置項目，共 9.9，見 `released.csv`；v2 未觸動現場暫存。
- **新程式尚未上線。** 線上派工器仍使用舊版 runtime，合併後由 Ops 切換 runtime 才會生效。**更正：** v2 寫「現場尚未設定、預設停用」不正確。`config.local.json` 已啟用（`enabled: true`、`protected_idle_hours: 720`、12 個排除名稱），切換後會直接使用新規則。

## 自動清理為什麼跟不上

v1 盤點時共 1,568 項、67.5（不重複計算硬連結，所以比 `du` 小），見 `inventory-before.csv`（10 MiB 以上逐項列出；其餘 1,416 項合計 0.57）。

| 保留原因 | 項數 | 佔用 | 內容 |
|---|---|---|---|
| excluded | 471 | 23.7 | worker 工作樹 20.1、Claude 工作階段 2.3、設定排除的 `codex-scratch` 1.4 |
| in_use | 134 | 23.4 | 見下 |
| recent | 591 | 10.3 | 24 小時內有變動 |
| unsaved_git | 336 | 7.2 | 有未提交或未推送內容 |
| mentioned | 30 | 2.7 | 看板或狀態檔提到 |

`in_use` 是舊報告看不出來的主因：

- **12.7：已結束的 run 或 `/tmp` 裡登記的 git 工作樹（28 個）**。
- **5.1：測試遺留的 postgres（20 項）**，只有環境變數帶著 `ORCH_SCRATCH_DIR`。

## v2 修前重現（隔離 `TemporaryDirectory` 證據，未觸動現場）

以未修改的 `df5f81a4` `.orchestrator/scratch_cleanup.py` 執行 `$ORCH_SCRATCH_DIR/repro_df5f81a4.py`，三組退修問題皆重現：

1. **無 Git 副本含 1 個不可證明已保存的檔案（`src/unproven.py`）**：
   - `Sweep.run()` 30h / 80h：`unproven_exists=false`、`copy_exists=false`、`removed=1`、`copies=0`、`bytes=28672`、`kept={}`。
   - `Sweep._guarded()` 30h / 80h：`unproven_exists=false`、`copy_exists=false`、`removed=1`、`copies=0`、`bytes=28672`、`kept={}`。
   - `maintain_worker_scratch()` 子程序（`idle_hours=0, protected_idle_hours=0`）：`rc=0`、`unproven_exists=false`、`copy_exists=false`、`removed=1`、`copies=0`、`kept={}`。
2. **進行中／審查中任務多輪 run、不同代理、狀態變動、查詢失敗**：
   - `in_progress` 2h 與 `review` 2h：`_current_runs` 僅保留每代理最新輪，較舊已完成 run `claude-1` 的副本進入部分釋放（`copies=1`）。
   - `in_progress` 30h 與 `review` 30h：`consider()` 完全不檢查進行中／審查中任務，`claude-1`、`claude-2`、`codex-1` **三份全部整項刪除**（`removed=3`、`copies=0`、`kept={}`）。
   - 掃描中途 `status_file` 由 `done` 轉為 `in_progress`：`consider()` 未重讀，`run_exists=false`、`removed=1`。
   - 缺少 `task_status` 對照表（`None`）但 `worker.task_id="T-1"`：`run_exists=false`、`removed=1`。
   - 子程序 `status_file` 損毀（`{corrupt json`）：`rc=1`、`run_exists=true`、`removed=0`、`errors=["JSONDecodeError: ..."]`。
3. **未保存 Git 內容跨 `protected_idle_hours`（`unpushed`、`modified`、`stashed`、`untracked`）**：
   - 30h：四項均保留（`kept={"unsaved_git": 4}`）。
   - 80h：**四項全部整項刪除**（`removed=4`、`kept={}`，與舊測試 `test_unsaved_git_work_gets_the_longer_period` 錯誤期待一致）。

## v5 修前重現與修後對照（合併裁定 v11、v12；隔離倉庫、真實子程序、同步屏障、正式入口）

以 `$ORCH_SCRATCH_DIR/repro_v11.py` 透過正式入口 `maintain_worker_scratch` → `Sweep` 對未修改的 `053b3ec0`（`repro_v11_before.json`）與修正後的 v5（`repro_v11_after.json`）執行同一組案例：

| 案例 | `053b3ec0`（修前） | v5（修後） |
|---|---|---|
| 1a. 已登記工作樹：`.git` unlink 後真實子程序 `chdir` 進入 | `holder_entered=true`，根目錄與登記皆被移除（`reproduced_bug=true`） | 工作樹永不進入刪除（`holder_entered=false`），根目錄、`.git` 與登記完整一致（`reproduced_bug=false`） |
| 1b. 一般副本：最後 `refusal()` 掃描後真實子程序 `chdir` 進入 | 仍刪 1 檔（4 → 3，`reproduced_bug=true`） | 停放後重查 `refusal()` 擋下並還原，4/4 檔保留（`reproduced_bug=false`） |
| 2a. 工作樹：`.git` unlink 至 `rmdir` 之間 `SIGTERM` | 根目錄在、`.git` 消失、登記仍在、`pending` 被清（`reproduced_bug=true`） | 未進入刪除路徑，根目錄、`.git` 與登記皆完整（`reproduced_bug=false`） |
| 2b. 工作樹：`.git` unlink 至 `rmdir` 之間 `SIGKILL` | 根目錄在、`.git` 消失、登記仍在，復原未還原 `.git`（`reproduced_bug=true`） | 未進入刪除路徑，根目錄、`.git` 與登記皆完整（`reproduced_bug=false`） |
| 2c. 舊 `release-pending.json`（`worktree` 缺身分，根目錄消失且任務已改 `in_progress`） | 盲呼叫 `git worktree remove` 並清掉 `pending`（`reproduced_bug=true`） | 登記與 `pending` 皆保留，補記一次 `identity_unverified=true`（`reproduced_bug=false`） |
| 3. 真實複製 `postgres` 執行檔，僅 `environ` 含 `ORCH_SCRATCH_DIR` 與機密值 | 副本被刪（`copy_exists=false`、`reproduced_bug=true`） | `in_use` 保留，`used_by` 含 `environ`，機密值零外洩（`reproduced_bug=false`） |
| 4. argv/env 折返路徑與編碼（`a/../t`、`other/../scratch/t`、`file://.../%2e%2e/`、相對 `../scratch/t`） | 4 項全被刪（`removed=4`、`reproduced_bug=true`） | 4 項全以 `in_use` 保留（`removed=0`、`kept.in_use=4`、`reproduced_bug=false`） |
| 5. 短盤點預算，固定順序 `[u-1-huge, u-2-small, u-3-small, u-4-small]` | 首輪未走訪的 `u-2..u-4` 全被寫入時間戳（`reproduced_bug=true`） | 首輪未走訪項目零寫入時間戳；次輪 `u-2..u-4` 全數取得預算量測（`reproduced_bug=false`） |

## v5 改了什麼（僅改 `.orchestrator/scratch_cleanup.py`、`.orchestrator/test_scratch_cleanup.py` 與本檔）

入口不變：`supervisor.run_once` → `maintain_worker_scratch` → `Sweep`。

1. **捨棄無法安全證明的已登記工作樹逐檔拆除與根目錄消失即清登記捷徑。** 移除 `_prove_worktree`、`_delete_registration`、`SPARSE_SETUP`、`Registration`、`progress["worktrees"]` 及 `recover_release()` 中的 `git worktree remove`。已登記工作樹（`own_git`）永不進入 `_delete()`，一律整份保留為 `worktree`（自 `SETTLED_REASONS` 移除，以便量測並於 `last-kept.jsonl` 輸出唯讀 git 狀態與 `registration` 身分／連結一致性；含受保護檔名者標 `{"unknown": "protected_body"}` 且不呼叫 Git）。一般無 Git 副本（`files`）與已關閉卡片的完整項目（`entry`）保留安全可重建正例。
2. **封閉最後掃描後至實際刪除前的占用／換檔窗口。** `_unlink()` 與 `_remove_directory()` 先在短 `_uninterrupted()` 區段停放（`parked_now`），確認身分、租約與 `_is_in_place()` 後再次呼叫 `refusal()`；任一條件不符即以 `_put_back()` 還原（目錄還原前先確認原名不存在，絕不覆蓋）並立即停止釋放。並將 `os.unlink(parked)`、`release.parked_now = None` 與 `release.files`/`deleted`/`bytes` 更新合併至單一 `_uninterrupted()` 區段，消除 `AuditTests` 抓到的 `SIGTERM` 計數視窗。`settle_release()` 會先還原殘留的 `parked_now` 再結算。
3. **安全復原 `release-pending.json`。** `_record_release()` 寫入 `root_identity` 與反向序 `dirs`（含根目錄）。`recover_release()` 永遠不呼叫 `git worktree remove`；若遇到舊版 `worktree` 紀錄、缺 `root_identity` 或既有根目錄 inode 已變動，會先還原已停放檔案／目錄、若尚未入帳則補記一次 `partial: true, stopped: "killed", recovered: true, identity_unverified: true`（不重複、不漏記），**保留 `release-pending.json` 並拋錯停止後續寫入刪除**。
4. **移除 `postgres` 程序名稱豁免。** 刪除 `_leftover_database()` 與 `leftover_database` 原因；所有 `cwd`、`exe`、`fd/*`、`cmdline`、`environ` 引用一律視為 `in_use`，並在 `last-kept.jsonl` 僅記錄類別名稱（`used_by`），絕不記錄環境變數內容。
5. **依 argv/env 實際邊界解析路徑。** 以 NUL 分界並保留 `surrogateescape`；處理 `KEY=` 前綴、冒號清單、引號、跳脫字元、`file://` 與兩層 URL 解碼、`..` 折返（含每個 `..` 前綴的中間目標）、依 `proc_cwd` 補全相對路徑及 `realpath()`，保留原路徑與折返目標及歧義前綴，不輸出敏感內容。
6. **盤點預算公平性與受控唯讀清單。** 新增 `LISTING_ITEM_SECONDS = 30.0`（於 `LISTING_SECONDS = 300.0` 內），以 `(not undecided, len(reasons)==1, attempted_at, entry.name)` 固定順序輪替；預算已盡時絕不更新未走訪項目的 `at`/`attempted_at`，並標記 `files: null, bytes: null, unvisited: true`（不填零）。逾時項目僅更新 `attempted_at` 以輪轉到後方。新增 `--write-kept-list` 與可選 `--listing-seconds`，可嚴格唯讀地原子輸出 `last-kept.jsonl`（mode `0644`）。
7. **唯讀清單自檢補強。** 本輪以 `--write-kept-list` 驗證時抓到 `_append_log()` 僅判斷 `self.report_dir is None` 而未擋 `not self.apply`，導致模擬刪除 3 個空目錄時在現場 `20270101.jsonl` 寫入 3 筆 `applied: false` 紀錄（`files: 0, bytes: 0`，未刪除任何檔案）。已修正為 `if not self.apply or self.report_dir is None: return True`，並在 `test_write_kept_list_flag_is_strictly_read_only` 加入可模擬空目錄回歸驗證。

### 受控完整保留清單 `last-kept.jsonl` 與對帳（v5）

- **受控路徑**：`$PANTHEON_STATUS_ROOT/.orchestrator/worker-runtime/scratch-cleanup/last-kept.jsonl`（mode `0644`，不提交至 Git、不含環境變數或機密內容）。
- **產生方式**：以 `ORCH_STATUS_ROOT="$PANTHEON_STATUS_ROOT"` 與 `--request`（`repo_root="$PANTHEON_STATUS_ROOT"`、`max_runtime_seconds=240`）執行嚴格唯讀 `--write-kept-list --listing-seconds 240`（無 `--apply`），耗時 7m14s，結束碼 `0`，`error_count: 0`。
- **版本與雜湊**：`.orchestrator/scratch_cleanup.py` blob `e2605a53ba475fb7d285c228991fcbb3e641b98f`（其後 `_append_log` 1 行修正版 blob 為 `a06f43e6000c990cfffb630b47c5be2adf93edad`）；完成時間 `2027-01-01T14:04:37Z`；2,477,000 bytes、**6,768 列**；SHA-256 `011589aadc3327651e2a30704fe5ffa628b7b51135c5a5d04be9241800057abc`（與 `kept_list.sha256` 位元組相符）。
- **對帳總計**：`items=6,768`、`files=138,846`、`bytes=9,327,263,744`、`unmeasured=2,945`、`unvisited=2,257`（逐列加總與每個 `because` 分項全數相等）。`in_use` 的 `used_by` 分布：`('environ',): 21`、`('cmdline', 'environ', 'exe'): 2`；`worktree` 的 `registration` 分布：`(registered=true, link_consistent=true): 9`、`(null, null): 16`（未量測／未走訪／上層列）。
- **現場其他檔案核對**：`last-report.json`、`sweep.lock`、`stderr.log`、`20261225.jsonl`–`20261231.jsonl` 均未變動；`20270101.jsonl` 因修正前的 `_append_log` 缺陷新增 3 筆 `applied: false` 模擬列（`14:00:07Z–14:00:09Z`，均為 `files: 0, bytes: 0, dirs: 1`，未刪除任何檔案，已於本版修正，不回改既有紀錄）。
- **與 v4 13,155 筆清單區隔**：v4 的 `live-kept-merged.jsonl` 原件仍獨立保存於 `$PANTHEON_STATUS_ROOT/.orchestrator/worker-runtime/scratch/claude2-20270101T111150Z-e127ab10/live-kept-merged.jsonl`（SHA-256 `3134c21c7cfc69e660fe1fe20c1ac626eab3d634d699718d8b1cf4833143607b`，13,155 列，三時點合併快照），**未以 v5 新盤點冒充**。v5 為有界唯讀快照，`unvisited=2,257` 項目保持 `files: null, bytes: null, unvisited: true`，待上線後隨跨輪 `attempted_at` 輪替補齊。

| 保留原因 | items | files | bytes | unmeasured | unvisited |
|---|---:|---:|---:|---:|---:|
| `git_checkout` | 387 | 79,476 | 5,105,254,400 | 149 | 149 |
| `worktree` | 25 | 55,541 | 3,970,985,984 | 8 | 4 |
| `unproven` | 4,798 | 3,526 | 245,014,528 | 1,272 | 1,272 |
| `recent` | 71 | 160 | 3,031,040 | 69 | 0 |
| `beside_unsaved` | 13 | 113 | 2,977,792 | 3 | 3 |
| `owner_unknown` | 827 | 0 | 0 | 827 | 827 |
| `excluded` | 476 | 0 | 0 | 476 | 0 |
| `open_task` | 113 | 0 | 0 | 113 | 0 |
| `external_symlink` | 32 | 30 | 0 | 2 | 2 |
| `in_use` | 23 | 0 | 0 | 23 | 0 |
| `active_run` | 3 | 0 | 0 | 3 | 0 |
| **合計** | **6,768** | **138,846** | **9,327,263,744** | **2,945** | **2,257** |

### 驗收 5：同任務重審減量證據與最小擴檔需求（不把 done 後清理當作重審減量）

- **隔離實測（`V5RegressionTests.test_two_round_same_sha_readonly_review_creates_zero_new_copies`）**：同一任務與同一 `HEAD` SHA 連續兩輪審查（`codex-20261231T090000Z-11111111`、`codex-20261231T091000Z-22222222`），重用既有唯讀工作樹並以 `git show <sha>:<path>` 讀碼，不解包完整副本；結果：兩輪新增完整副本數 **`[0, 0]`**、新增副本用量 **`[0, 0]` bytes**，且各自可寫暫存目錄獨立保留、兩輪在途狀態皆受保護。
- **既有入口限制與實際產生點（已核對 `origin/dev`，需交回原卡決定是否擴檔）**：v7 範圍僅限 `scratch_cleanup.py`、`test_scratch_cleanup.py` 與本檔，**無法**從源頭強制 reviewer 不解包副本，也**不將** `done` 後釋放視為重審減量。實際建立與引導副本的既有入口如下：
  1. `.orchestrator/adapters/base.py:146-170`（`spawn_cli_delivery`）：每輪以 `new_runtime_id` 建立獨立 `ORCH_SCRATCH_DIR`（必須保持每輪獨立，不可共用可寫暫存）。
  2. `.orchestrator/watch_events.py:334-345, 391-398` 與 `.orchestrator/templates/wakeup.txt:11, 26`：審查喚醒詞目前未明令「同 SHA 重審優先以唯讀 `git show`/`git diff` 檢視既有工作樹、禁止解包完整副本，臨時檔名須帶 run id」。
  3. `.orchestrator/worker_workspace.py:4691-4920`（`prepare_worker_workspace` / `_lease_worker_workspace`）：管理任務工作樹租約；最小擴檔需求是配合 `watch_events.py`／`wakeup.txt` 明確指示重審唯讀 Git 查詢規範（與可選的 `/tmp` 命名帶 run id）。

### 舊版 `053b3ec0` 唯一失敗檢查查明

- 查詢 `gh pr view 2322 --json statusCheckRollup` 與 commit status（`053b3ec0395ee688012afa7417cf1186549d0df7`）：
  - **唯一失敗項目**：`task-review-gate`（StatusContext，`state=FAILURE`，`description="Review rejected or reopened. Task status is in_progress"`，於 `2027-01-01T13:13:11Z` / `13:23:44Z` / `13:39:12Z` 隨退修更新）。
  - **GitHub Actions CI**：30 項 rollup 中 **19 項 `SUCCESS`、10 項 `SKIPPED`（依條件略過 product-*）、0 項 `FAILURE`**。本版送審新 SHA 將重跑全部必要 CI。

### 驗證（v5 隔離測試與回歸）

| 檢查／測試 | 實跑數（方法／JUnit 案例） | 失敗／錯誤／略過 | 耗時 | 備註 |
|---|---:|---:|---:|---|
| `uv run ruff check .orchestrator/scratch_cleanup.py .orchestrator/test_scratch_cleanup.py` | 2 檔 | 0 | <1s | All checks passed |
| `python3 delivery_toolchain/governance/check_code_boundaries.py` | 1,788 檔 | 0 | <2s | passed |
| `git diff --check` | 3 檔 | 0 | <1s | passed |
| `repro_v11.py`（`053b3ec0` → v5） | 5 大類（8 子項） | 修前 8/8 重現 → 修後 0/8 | 22s / 24s | `repro_v11_before.json` / `repro_v11_after.json` |
| `uv run pytest .orchestrator/test_scratch_cleanup.py` | 113 / 361 | 0 / 0 / 0 | 213.9s | v4 為 106 項；含 `_append_log` 修正後重跑 |
| `uv run pytest .orchestrator/test_supervisor_watchdog.py .orchestrator/test_supervisor_scope_injection.py .orchestrator/test_worktree_cleanliness.py` | 114 / 561 | 0 / 0 / 0 | 70.4s | watchdog 47（含原 19 項）、scope 6、cleanliness 61 |
| `uv run pytest .orchestrator/test_supervisor.py` | 830 / 1,629 | 0 / 0 / 6 | 545.6s | 6 項略過同 v2 基準 |
| `uv run pytest .orchestrator/test_worktree_authority.py` | 204 / 758 | 0 / 0 / 0 | 1,335.6s | 全檔通過（v4 本機未完成全檔） |

- **v5 執行前漏跑或差異**：未重跑 `v4` 42 項變異測試腳本與 Docker/現場清理（裁定限定隔離回歸，不操作現場）；`test_supervisor.py` 6 項 skipped 為既有環境條件略過。

### 四輪退修與【完整盤點】核對表

- **驗收 1（先盤點再刪）**：補齊未走訪項目（`unvisited: true`，`files/bytes` 保持 `null` 不填零）、環境引用類別（`used_by`）與登記身分／連結一致性（`registration`）。
- **驗收 2（只清已證明內容）**：重驗部分副本、`.pyc`、未推送標籤與 reflog、HEAD/index/模式、忽略檔與已發布內容替換；已登記工作樹整份保留。
- **驗收 3（保護全部輪次、tmp、未知歸屬與復原登記）**：取消工作樹逐檔拆除與根目錄消失即移除登記；`recover_release()` 永遠不呼叫 `git worktree remove`，舊 `pending` 與 inode 變動保留待核。
- **驗收 4（自動清理原因與公平性）**：保留 v1 分項數據與持鎖未啟動測試；補齊 `LISTING_ITEM_SECONDS` 與不刷新未走訪 `at` 的跨輪輪替。
- **驗收 5（減少產生量）**：隔離兩輪同 SHA 唯讀 Git 查詢實證 0 新副本／0 bytes；明確列出 `adapters/base.py`、`watch_events.py`、`templates/wakeup.txt`、`worker_workspace.py` 既有入口與最小擴檔需求交回原卡，不把 `done` 後清理當減量。
- **驗收 6（85% 預警與 watchdog 保護）**：保留 85% 與 30 分鐘壓力週期，`supervisor_watchdog.py` 未動，相關 47 項測試全數通過。
- **驗收 7（負例測試）**：保留原六類負例，補齊最後掃描後 cwd（檔案與目錄）、真實 `postgres` 環境引用、折返路徑／編碼／非 UTF-8／歧義、巢狀換檔、掛載、`SIGTERM`/`SIGKILL` 復原（含停放目錄）及舊 `pending`。
- **驗收 8（Docker 與磁碟區）**：保留 v1 紀錄與 `idle-volumes.csv`，v5 未操作 Docker。
- **驗收 9（前後用量、完整明細、稽核、獨審與 CI）**：保留每日用量與歷史異常（已知／未知區分）、新增受控 `last-kept.jsonl` 對帳、修復 `_unlink` 與 `_append_log` 兩項稽核缺陷；待新 SHA 重跑必要 CI 並交 Codex 獨審。
- **驗收 10（不碰 staging／正式環境／他人程式／角色政策）**：完全遵守，僅改 v7 核准 3 檔。

## v4 修前重現（同一支腳本、正式入口、隔離目錄）

`maintain_worker_scratch` 啟動子程序，同一支腳本分別載入 `1fbccf5c` 與本版。

| 情境 | `1fbccf5c` | 本版 |
|---|---|---|
| 工作樹：刪掉一個 tracked 檔 | 工作樹與登記都刪除 | 保留 |
| 工作樹：tracked 檔改成另一個已推送的內容 | 刪除 | 保留 |
| 工作樹：未追蹤檔，內容已推送過 | 刪除 | 保留 |
| 工作樹：忽略檔，內容已推送過 | 刪除 | 保留 |
| 工作樹：只改執行權限 | 刪除 | 保留 |
| 第二次雜湊途中有程序進入（真實程序與 `/proc`） | 再多刪 1 檔才停 | 0 檔 |
| 第二次雜湊途中原路徑換成未保存的檔案 | 未保存的檔案被刪 | 保留 |
| 只有環境變數提到、名稱含空格的路徑 | 刪除 | 保留 |
| `/tmp` 副本，卡片審查中 | 刪除 | 保留 |
| `/tmp` 副本，查不到所屬執行 | 刪除 | 保留 |
| 最舊的副本比對超過整輪時間，連跑三輪 | 後面的副本三輪都沒輪到 | 第一輪就釋放後面的 |
| 另一個清理持鎖，沒有啟動 | 壓力清理延後 30 分鐘 | 維持到期 |
| 25 個沒有提交的小檔 | 列出 0 個路徑 | 列出 25 個 |
| 正例：可重建副本、乾淨工作樹、整項 | 3 份都釋放 | 3 份都釋放 |

## v4 改了什麼（僅 `.orchestrator/scratch_cleanup.py` 與其測試）

入口不變：`supervisor.run_once` → `maintain_worker_scratch` → `Sweep`。

1. **工作樹要和 HEAD、index 三方一致。** HEAD、index、實際檔案的路徑、模式與內容逐一相同才算已保存。多出的檔案（含忽略檔）、少掉的檔案、暫存區差異、權限差異、中繼資料多出的檔案都保留。派工時自動產生的 sparse 設定檔要和預期內容相同才算已知。唯一允許缺少的是 git 自己排除的受保護路徑，以及本程式前一輪刪掉並有紀錄的檔案。即使提交沒推送，工作樹的差異仍逐項列出。
2. **刪掉的一定是剛比對過的那個檔案。** 每個檔案依序：取得核心的獨占租約（`F_SETLEASE`，有任何程序開啟或映射就拿不到，其他帳號也算）→ 重算雜湊 → 重查任務、占用、提及、掛載、工作樹登記 → 移離原名 → 核對身分、租約和上層目錄 → 刪除。任一步不符就放回原名，放回時不會覆蓋後來出現的檔案。
3. **含空格的路徑。** 命令列與環境以 NUL 為界，逐一對照現有名稱，並處理引號、跳脫字元、網址編碼、多餘斜線和符號連結別名。只記名稱，不記環境內容。
4. **`/tmp` 和 run 暫存同一套歸屬規則。** 名稱帶有唯一的 run id，而且所有檔案都在該輪執行期間產生，才算有歸屬，再看卡片狀態。其餘記 `owner_unknown`，保留並列清單。
5. **卡片 `done` 才釋放，且該卡沒有任何一輪在跑。** v3 對 `blocked`／`todo` 提早釋放的例外已拿掉。
6. **單候選 300 秒，掃描、比對、刪除都算在內。** 超時就保留並換下一項。大型副本用一半時間比對、一半刪除，所以每輪都會變小。整輪時間不夠時，下一輪從沒輪到的開始。
7. **跨輪接續。** 前一輪刪到一半的副本會被記住，不會因為目錄剛被本程式改動就再等 1 小時，也不會因為少了檔案就認不得。工作樹另記刪了哪些檔，期間有人再刪別的檔仍會認出來並保留。被 SIGKILL 中斷的工作樹無法分辨是誰刪的，一律保留。
8. **持鎖沒啟動就不更新 `last_started_at`。** 鎖由派工器取得後直接交給子程序，中間沒有空檔。啟動失敗 5 分鐘後重試。
9. **完整保留清單** `worker-runtime/scratch-cleanup/last-kept.jsonl`，見下節。

### 保留清單格式與對帳

每列一項：`path`、`because`、`files`、`bytes`、`run`、`run_finished_at`、`task`、`task_status`；儲存庫另有 `git`（分支、提交、已改、未追蹤、忽略、未推送、stash 數）。各列不重疊，檔數與位元組加起來等於磁碟上留下的量，測試逐檔核對。報告的 `kept_list` 有各原因小計、總計與清單的 SHA-256。

- 沒有大小下限，也不限筆數；報告裡的前 20 大只是摘要。
- 原因自明的項目（使用中、近期變動、卡片未關閉、設定排除等）有列名稱、原因與歸屬，但例行清理不量大小（`files`、`bytes` 為空，計入 `unmeasured`）。手動執行不加 `--apply` 時全部都量。
- 查不到歸屬的項目每 6 小時量一次，中間沿用並標 `measured_at`。
- `node_modules` 這類快取目錄列為一項，附檔數與大小。

### 限制

- **`/tmp` 目前幾乎不會自動釋放。** 現場 `/tmp` 沒有任何名稱帶 run id，所以全部列入清單，等使用者決定。要恢復自動清理，得在喚醒提示要求暫存名稱帶 run id，那不在本卡可改範圍。`pytest_keep_runs`、`protected_idle_hours` 兩個設定保留相容，已無作用。
- 最後一次占用檢查到刪除之間仍有極短空隙。這時才切換工作目錄進來的程序，最多會看到少一個檔案，而那個檔案的內容在遠端提交內；已開啟或正要開啟的檔案由租約擋下。
- 檔案系統不支援租約時不刪除。本機 ext4 與 tmpfs 已確認支援。

### 現場唯讀盤點（2027-01-01 11:37Z 至 12:38Z）

以本版規則判斷現場，不刪除、不移動、不取租約；刪除步驟以唯讀判斷代替。第一輪看全部項目，改了工作樹的逐項列示後，第二輪重看 run 暫存並補量第一輪沒量到的項目。設定排除的項目最後另外只量大小。這是三個時點合併的結果，不是同一瞬間的快照。

**目前可釋放：1 項，是空目錄（`run/codex-20261231T120931Z-b785ffa2`），0 檔、0 位元組。** 其餘各有保留原因。

| 保留原因 | 說明 | 項數 | 檔數 | GiB |
|---|---|---|---|---|
| `excluded` | 設定或內建排除 | 474 | 1,465,632 | 51.10 |
| `owner_unknown` | `/tmp` 中查不到所屬執行 | 3,360 | 539,560 | 24.47 |
| `open_task` | 所屬卡片未關閉 | 111 | 110,123 | 9.79 |
| `recent` | 近期有變動 | 84 | 144,978 | 5.09 |
| `git_checkout` | 已關閉卡片留下的獨立 clone | 387 | 89,009 | 5.02 |
| `in_use` | 有程序使用 | 8 | 91,495 | 3.09 |
| `active_run` | 該輪或該卡仍在執行 | 3 | 35,735 | 2.68 |
| `unpushed` | 工作樹的提交沒有推送 | 6 | 35,291 | 2.66 |
| `checkout_recent` | 副本近期有變動 | 1 | 48,545 | 1.91 |
| `beside_unsaved` | 內容已推送，但所在項目或工作樹另有未保存內容 | 19 | 29,652 | 1.72 |
| `worktree` | 含已登記的工作樹 | 12 | 5,260 | 0.52 |
| `unproven` | 沒有任何已推送的提交有這份內容 | 5,406 | 6,814 | 0.46 |
| `untracked` | 工作樹多出的檔案 | 2,439 | 2,439 | 0.04 |
| `leftover_database` | 遺留的測試資料庫仍帶著該路徑 | 15 | 117 | 0.03 |
| `modified` | 工作樹內被改過的檔案 | 795 | 795 | 0.03 |
| `external_symlink` | 連到外部的符號連結 | 34 | 34 | 0.00 |
| `protected_body` | 受保護檔名，不開啟 | 1 | 1 | 0.00 |
| 合計 | | 13,155 | 2,605,480 | 108.60 |

位元組合計 116,613,627,904；硬連結各名稱都計，所以大於 `du`，也不能和 v1 的 67.5 直接相比。完整逐項清單共 13,155 列，在本輪暫存 `live-kept-merged.jsonl`（run `claude2-20270101T111150Z-e127ab10`），SHA-256 `3134c21c7cfc69e660fe1fe20c1ac626eab3d634d699718d8b1cf4833143607b`。本卡限定只改本檔，所以沒有另外提交；程式上線後每輪會輸出同格式的清單。

請使用者決定的最大 20 項：

| 項目 | GiB | 原因 | 所屬卡片 | git 狀態 |
|---|---|---|---|---|
| `tmp/dev14r10-ck/old` | 4.37 | `owner_unknown` | 未知 | 含受保護檔名，未查 |
| `tmp/dev14r10-ck/repo` | 4.37 | `owner_unknown` | 未知 | 含受保護檔名，未查 |
| `tmp/odp-step58-codex-review.okUfqyFY` | 1.51 | `owner_unknown` | 未知 | - |
| `tmp/odp-bluegreen-cli.deSYih` | 1.50 | `owner_unknown` | 未知 | 含受保護檔名，未查 |
| `tmp/pytest-of-lupin` | 1.30 | `owner_unknown` | 未知 | - |
| `run/claude-20261227T142421Z-560a0ee3/clone` | 0.73 | `git_checkout` | ODP-STAGING-ADMISSION-P10-20261226-DEV（done） | 含受保護檔名，未查 |
| `tmp/rel-sim.6vdV/r` | 0.71 | `owner_unknown` | 未知 | 未推送 1、已改 0、未追蹤 0、忽略 12、stash 0 |
| `tmp/dpf-crt-full-8b021ce4a7506e1dfbbfcb00555097ea4eac6da6` | 0.49 | `owner_unknown` | 未知 | - |
| `tmp/claude2-dpf-verify-a2731c8` | 0.48 | `owner_unknown` | 未知 | 含受保護檔名，未查 |
| `tmp/intake-full-jLoW/repo` | 0.48 | `owner_unknown` | 未知 | 含受保護檔名，未查 |
| `run/claude-20261230T082439Z-10329ba7/combo` | 0.46 | `git_checkout` | DEV-FIX-4ACE82EA80864F6F（done） | 含受保護檔名，未查 |
| `tmp/dev14-r15/base` | 0.46 | `owner_unknown` | 未知 | 含受保護檔名，未查 |
| `run/claude2-20261230T174100Z-f8b8c535/old` | 0.45 | `git_checkout` | ODP-INTAKE-MIGRATION-CUTOVER-RETIRE-261221-DEV-14（done） | 含受保護檔名，未查 |
| `tmp/dfix42/compose-c3` | 0.45 | `owner_unknown` | 未知 | 未推送 1、已改 0、未追蹤 0、忽略 975、stash 0 |
| `tmp/dev-fix-42bd4f72-compose-c2` | 0.45 | `owner_unknown` | 未知 | 未推送 1、已改 0、未追蹤 0、忽略 571、stash 0 |
| `run/claude2-20261231T032214Z-05876ba7/old` | 0.45 | `git_checkout` | ODP-INTAKE-MIGRATION-CUTOVER-RETIRE-261221-DEV-14（done） | 含受保護檔名，未查 |
| `tmp/b8be-base` | 0.45 | `owner_unknown` | 未知 | - |
| `run/claude2-20261231T032214Z-05876ba7/sweep` | 0.45 | `git_checkout` | ODP-INTAKE-MIGRATION-CUTOVER-RETIRE-261221-DEV-14（done） | 含受保護檔名，未查 |
| `tmp/dev4_old` | 0.45 | `owner_unknown` | 未知 | 未推送 0、已改 3、未追蹤 0、忽略 0、stash 0 |
| `run/claude2-20261231T032214Z-05876ba7/replay` | 0.44 | `git_checkout` | ODP-INTAKE-MIGRATION-CUTOVER-RETIRE-261221-DEV-14（done） | 含受保護檔名，未查 |

## v3 修前重現（正式入口、隔離目錄、真實程序表）

對 `c8ba59e5` 的 `.orchestrator/scratch_cleanup.py` 由 `maintain_worker_scratch` 啟動真正的子程序，六個情境全部重現。新版用同一支腳本重跑，結果如下。

| 情境 | `c8ba59e5` | 本版 |
|---|---|---|
| 只有 `.orchestrator/` 和一個未保存檔案的老舊部分副本（80 小時） | 整項刪除 | 保留 |
| 副本內名為 `__pycache__/notes.pyc` 的未保存文字檔 | 刪除 | 保留，其餘 4 檔釋放 |
| 只有本機標籤可達的提交 | 整個 clone 刪除 | 保留 |
| 進行中的卡，該輪已被執行歷史裁剪，只剩 run status receipt | 4 檔全刪 | 保留 |
| 刪第 1 檔後立刻有程序進入副本（不推進時鐘） | 繼續刪完 4 檔，無 `partial` | 停在第 1 檔，餘 3 檔，`partial`／`in_use` |
| 刪目錄途中收到 SIGTERM | 4 檔已刪，稽核 0 筆 | 1 筆，`files=4`、`partial`／`terminated` |

## v3 改了什麼（第 3、4、6 項的做法已由 v4 加嚴；僅 `.orchestrator/scratch_cleanup.py` 與其測試）

入口不變：`supervisor.run_once` → `maintain_worker_scratch` → `Sweep`。

1. **只刪推送過的提交裡有的內容。** 整項與逐檔現在走同一個刪除函式 `_delete`。每個檔案的 blob 都要在 `refs/remotes/origin/*` 可達的物件內，比不到就保留。版型只決定「逐檔比」或「整項全有才刪」，年齡只決定何時開始看。
   - `.pyc`、`node_modules` 等快取沒有豁免，也保留。
   - 獨立 clone 一律保留。標籤、reflog、stash、設定與 hook 都不在推送過的提交裡。
   - 登記在本 repo 的 run 工作樹，除了每個檔案，還要比 HEAD、reflog、ORIG_HEAD 和 index 內的每個物件。
2. **先認受保護檔名，再做其他事。** 名稱落在保護範圍就不開檔，所在的工作樹也不執行任何 Git 命令。
3. **輪次身分以 run status receipt 為準。** `state.json` 只留 200 輪，更早的會被裁掉，收據還在。收據、`state.json`、看板、封存任何一個缺漏或互相矛盾，都保留（`run_unknown`／`task_unknown`）。
4. **每刪一個檔案或目錄之前都重查全部條件**（`_refusal`）：看板、執行狀態、收據、提及、掛載、工作樹登記、程序表。沒有快取秒數。任何一項不符就停，後面的檔案和空目錄都不動。刪檔前再比一次內容，並確認上層目錄沒有被換成連結。
5. **稽核先寫再刪。** 第一筆變動前先寫 `release-pending.json`（逐檔清單與大小），最後一筆稽核落盤後才移除。SIGTERM、例外、逾時、被占用都會寫 `partial` 與 `stopped` 原因。SIGKILL 由下一次清理照清單核對後補記，標 `recovered`。寫不出清單就不刪。
6. **不確定的列清單。** 報告新增 `undecided`：筆數、總量、最大 20 項與原因。

v3 的殘餘窗口（最後雜湊到刪除之間可能換檔、看不到其他帳號開啟的檔案）已由 v4 第 2 項處理。

### 同一任務多輪副本如何減少（驗收 5）

改在既有入口 `Sweep.release_checkouts` 的輪次收尾判斷。每輪目錄由 `adapters/base.py:149` 依 run id 建立，各輪不共用；任務工作樹由 `worker_workspace.py` 管理，與暫存分開。兩處都沒有修改。

| 卡片狀態 | 各輪暫存 |
|---|---|
| 不是 `done`（進行中、審查中、審查通過、`blocked`、`todo`、不明） | 每一輪都完整保留 |
| `done`，但該卡還有一輪在跑 | 每一輪都完整保留 |
| `done`，且沒有任何一輪在跑 | 輪次結束 1 小時後釋放副本，每輪自己的紀錄檔留著 |

隔離執行兩輪 Claude、一輪 Codex，各留 2 份副本（每份實際約 455 MiB，以此換算）：卡片 `done` 之前 6 份、約 2.7 GiB；`done` 後 0 份。副本大到一輪刪不完時分輪接續，不擋其他副本。

**這一項的限制：** 卡片關閉之前不會變少。要從源頭少產生，得改喚醒提示或 `worker_workspace.py`，讓審查沿用工作樹；那兩處不在本卡可改範圍，後者目前由 FIRST-PUSH-DEV-4 持有。

### 大型副本耗時（v3 量測）

`git archive` 一份本專案（5,897 檔、455 MiB），`state.json` 與看板做成與現場同大小，主機負載 11 至 13：

| | 空的程序表 | 真實程序表（723 個程序） |
|---|---|---|
| 逐檔比對 | 7.0 秒 | 7.0 秒 |
| 刪除 | 10.2 秒刪完 5,897 檔與 1,307 個目錄 | 50.8 秒刪 233 檔（368 MiB，81%），測試設定的時限到，標 `partial` |
| 條件重查 | 7,205 次 | 234 次 |
| 完整解析 `state.json`／看板／收據 | 各 1 次 | 各 1 次 |

- 檔案沒變就不重新解析，所以解析次數跟檔案數無關。
- 時間幾乎都花在讀程序表，每次約 0.1 至 0.2 秒。這一步不能省。
- 因此先刪最大的檔案：前 50 檔占 68%，前 800 檔占 90%。
- 每份副本每次最多用 300 秒，剩下的由之後的清理接著做。

v4 以同樣大小的登記工作樹（5,899 檔）重測，主機負載約 12：空的程序表、每輪 12 秒時限，第三輪起釋放 417、35、4 MiB，共 5 輪刪完並移除登記，前兩輪時間用在比對；真實程序表、每輪 15 秒時限，第二輪刪 26 檔、289 MiB。正式時限是 300 秒。

### 代價

- 以前閒置 24 小時就刪的零碎暫存（紀錄檔、測試資料庫、pytest 目錄、乾淨的 clone），現在內容不在提交裡就保留。12/26 到 12/31 舊規則每天整項刪除約 2 到 9 GiB，其中多少屬於這類沒有逐檔紀錄，無法回推。這些會出現在保留清單，需要使用者決定。
- `config.schema.json` 對 `idle_hours`、`protected_idle_hours` 的說明仍是舊的語意，該檔不在本卡範圍。

### 現場輪次（2027-01-01 10:38Z 唯讀統計，只讀狀態檔，未執行清理）

256 個 run 暫存目錄都有收據，其中 97 個已不在 `state.json`。

| 判定 | 數量 |
|---|---|
| 卡片已關閉，可進入內容比對 | 150 |
| 卡片未關閉，整輪保留 | 94 |
| 卡片 `blocked`，較早輪次的副本可進入內容比對（v4 改為保留） | 8 |
| 仍在執行 | 4 |

### 磁碟壓力預警

門檻、重複間隔與先清順序都沒有變，`supervisor_watchdog.py` 沒有修改（95%、2 GiB、`max_load_1m` 由測試固定）。

## v2 改了什麼（已由 v3 取代，僅留作歷史；僅 `.orchestrator/scratch_cleanup.py`、`.orchestrator/test_scratch_cleanup.py` 與本檔）

入口不變：`supervisor.run_once` → `maintain_worker_scratch` → `Sweep`。

1. **共用刪除前置檢查（`_entry_protection_reason`）**：整項刪除（`consider`）與部分釋放（`release_checkouts` / `_release_worktree` / `_release_files`）在評估前及實際變更前都重核：
   - 即時重讀並驗證 `state_file` / `status_file` schema（`_refresh_runtime_truth`）；無法讀取、解析或格式錯誤一律 fail-closed 記為 `state_unknown`。
   - 僅 `TERMINAL_WORKER_STATUSES` 視為已結束；未知／空／異常 worker 狀態一律視為 `active_run`。
   - 僅 `TERMINAL_TASK_STATUSES = {"done"}` 視為已結束任務；凡在看板上且非 `done`（含 `in_progress`、`review`、`review_approved`、`blocked`、`todo`、空值或未知狀態）的任務，**保護全部輪次與全部代理的 run**（取消只保護每代理最新輪的 `_current_runs`）。
   - 每次變更前重查程序占用（`busy(refresh=True)`）、看板提及、掛載與 `lstat` 身分（`st_dev`/`st_ino`/`st_mode`/`st_mtime_ns`/`st_ctime_ns`），任一變化即放棄刪除。
2. **年齡僅決定何時開始檢查，不再解除保護**：
   - 移除 `protected_idle_hours` 到期放行 `mentioned` 與 `unsaved_git` 的分支；保留該設定鍵僅為相容 `config.schema.json`。
   - `unsaved_git` 先呼叫 `git_metadata_source_refusal` 確認 `.git` 中繼來源安全，並檢查未提交修改、未追蹤檔、忽略的非常見快取檔、`assume-unchanged`/`skip-worktree`、未推送提交與 `stash`；任何錯誤或 `GIT_NO_LAZY_FETCH` 下無法確認皆視為未保存保留。
3. **封閉整項刪除繞過無 Git 逐檔證明的路徑**：
   - `consider` 在刪除目錄前執行 `_scan_entry_safety`（不開檔、不跟隨符號連結、移除原本 `depth < 4` 的 `.git` 搜尋限制）。
   - 偵測到非 Git 專案副本（含前次部分釋放留下的頂層目錄骨架 `_project_top_dirs`）時，**禁止整項刪除**，一律延後交由 `release_checkouts` → `_release_files` 逐檔與 `--remotes=origin` 可達物件證明；受保護路徑（`in_protected_body_domain`）不開啟並保留，外部符號連結不跟隨並保留，未證明檔案保留。
   - 若所有檔案皆可證明安全，仍可完整釋放（保留早期安全釋放正例）。
   - 目錄掃描失敗、`ls-tree HEAD` 失敗、含受保護路徑或外部符號連結時一律保留（`unknown` / `protected_body` / `external_symlink`）。
4. **`_blob_id` 與中斷稽核強化**：
   - `_blob_id` 以 `O_NOFOLLOW` 開啟後複核 `fstat` 身分與總讀取位元組數。
   - `_release_files` 在刪除迴圈內加入 `try/finally` 與即時狀態 `release_state`，發生例外時於拋出前補寫 `"partial": true` 稽核列並同步更新 `copies`、`bytes`、`entries`。
   - `main()` 安裝 `SIGTERM` handler 並於單檔 `unlink` 與計數更新臨界區暫緩 `SIGTERM`（無競態窗），確保 `SIGTERM` 中斷時仍立即寫出與實際磁碟刪除數完全一致的 `"partial": true` 紀錄（不偽造 `last-report.json`，維持 `-signal.SIGTERM` 退出碼）。
   - `main()` 的 `sweep.lock` 於 `finally` 明確關閉，消除 `ResourceWarning`。
5. **磁碟壓力預警與 watchdog 界線**：保留 85% 提早告警（每 6 小時重複、30 分鐘間隔先清建置快取與 run 暫存）；`supervisor_watchdog.py` 未更動（95% 使用率、2 GiB 可用空間、`max_load_1m` 保護維持原值，並由測試固定）。

### 為什麼是 85%

取自 12/15 以來的 watchdog 紀錄，門檻到 95% 之間的時間：

| 門檻 | 提早時數 | 超過門檻的時間比例 |
|---|---|---|
| 80% | 12、35 | 90%，幾乎一直在響 |
| **85%** | 6、9、22、30 | 67% |
| 90% | 1.7、2.4、3.4、4.3、7.4 | 25% |

## 歷史異常對帳（唯讀核實，不補造歷史紀錄）

### 異常一：`inventory-before.csv:88` 與 `released.csv:17`（`run/claude2-20261231T073300Z-b5eeb5ed`，68,722,688 bytes）

- **可核實事實**：
  - 該 run 所屬任務為 `DEV-FIX-B8BE93440BB7354F`（PR `#2250`），執行者 `claude2`；`started_at=2026-12-31T07:33:00Z`、`finished_at=2026-12-31T08:02:27Z`、`status=completed`、`exit_code=0`、`worktree_activity={head_sha: 66bd7ff094be7bb1643b63b77951af2f01bd90e3, dirty_path_count: 0}`。
  - 時間軸（核對 `inventory-before.csv:88`、`ai-activity-log.jsonl`、`20270101.jsonl`）：
    - 盤點時（約 07:30Z，`idle_hours=23.5`）：任務狀態 `in_progress`，暫存共 `203` 檔 / `68,722,688` bytes，因 `recent` 保留。
    - `2027-01-01T07:43:45Z`：`Claude2` 送審 PR `#2250`（`review`）。
    - `2027-01-01T07:55:27Z`：`Codex` 退修（`reopen` / `review_finding`）。
    - `2027-01-01T07:57:45Z`：`Orchestrator` 轉為 `blocked`（`review_churn_supervisor_decision_wait`）。
    - `2027-01-01T08:02:58Z`：v1 `consider()` 未複核任務狀態，逾 24h（`idle_hours=24.1`）後以 `whole entry` 整項刪除。
    - `2027-01-01T08:10:02Z`：`Orchestrator` 裁定 v225 轉回 `in_progress`（目前 PR `#2250` head 為 `d2922149c08c53217e17167308275b83ed8c6924`）。
  - 可確認仍完整保存：Git 提交 `66bd7ff094be7bb1643b63b77951af2f01bd90e3` 及後續提交仍在遠端／本機 git 內；runtime status JSON（`.orchestrator/worker-runtime/status/claude2-20261231T073300Z-b5eeb5ed.json`，5,579 bytes）仍完整存在。
- **未知與不可恢復風險**：
  - `.orchestrator/worker-runtime/scratch/claude2-20261231T073300Z-b5eeb5ed` 已不存在。刪除前未保留 203 個檔案的逐檔清單或內容雜湊，因此無法確認其中是否有非 git 暫存紀錄／測試輸出，亦無法恢復。**列為未決歷史損失風險，不得宣稱已恢復。**

### 異常二：v1 `README.md:87`（`run/claude2-20261228T192439Z-202f5be6/baseline`，2,273 個未入帳檔案）

- **可核實事實**（唯讀檢查，未開啟任何受保護檔案內容）：
  - `baseline/` 目錄仍存在，尚餘 `3,602` 個檔案（`276,566,016` bytes，`0` 個符號連結）：
    - `3,601` 檔雜湊可對應 `--remotes=origin` 可達提交（`0` 檔不符）；
    - `1` 檔屬於受保護領域（`docs/audits/external-source-ingestion-20260913/implementation-handoff/untracked/tests/sources/test_public_source_ingestion.py.txt`），未開啟並保持原狀；
    - `tests/support/native_intake_parser_timing.py` 確認仍存在（`19,167` bytes，`0o100600`）。
  - `candidate/` 尚餘 `1` 個檔案（`8,192` bytes，受保護檔）。
  - `20270101.jsonl` 中**沒有** `202f5be6/baseline` 的任何稽核列（僅有 `08:01:49Z` 的 `run/claude2-20261228T192439Z-202f5be6/candidate`：`files=5877, kept_files=1, bytes=474697728`）。
  - **更正：** v2 用 `3,602 + 2,273 = 5,875` 對上其他 baseline 的 `5,874 + 1`。那些是別的副本，不能當成這一份的清單，只能說數量相同。
  - 該 run 已不在 `state.json`，但 `.orchestrator/worker-runtime/status/claude2-20261228T192439Z-202f5be6.json`（5,152 bytes，`exit_code=0`，任務 `DEV-FIX-B35D37E9077FD32D-DEV`）仍存在。
- **未知與未核實風險**：
  - 因刪除中途被停止且無稽核紀錄與刪除前逐檔雜湊清單，無法獨立重新證明那 `2,273` 個已消失檔案的內容全部在 git 內。**不補造歷史紀錄，原文字宣稱保留為未核實／未入帳風險。**

### 異常三：同一張卡的 13 份副本，在卡片進行中被釋放（`released.csv:8、13、14、26–35`）

- **可核實**：`DEV-FIX-B35D37E9077FD32D-DEV` 的五輪（`202f5be6`、`0a3abe7f`、`dbfb6817`、`aa964d02`、`75cdc5c4`）共 13 份、約 5.8 GiB，在 08:01:49Z 至 08:04:59Z 釋放。
  - 盤點時記為 `blocked`，但活動紀錄顯示 07:32:30Z 已改為 `in_progress`，而且 `claude-20270101T073751Z-a12e79a9` 從 07:37:51Z 跑到 08:56:10Z。**釋放時卡片在進行中、另一輪正在執行，依驗收 3 應該保留。** 這比退修指出的 10 份多 3 份。
  - 每份的稽核列都在，未比對到的檔案（每份 1 至 2 個）現在仍在原處。
  - 在那一輪的執行紀錄檔中找不到被釋放的路徑（`pg-r13-src`、`pg-r13b-src`、`pg-r14-src`、`oldjudge/`、`preflight-archives`、`202f5be6/candidate`）。紀錄檔未必含每一道指令，只能當旁證。它引用的收據（`sf-*.log`、`gaps*`、`pg-r12*`、`pg-r13b`、`pg-r14`、`reread`、`real`）都還在。
- **未知**：刪除當下的程序占用沒有寫進稽核，無法還原。v1 程式沿用最多五秒內的程序掃描，不能當成「沒有人使用」的證明。逐檔內容雜湊也沒有留下。
- 逐列對帳見 `released-reconciled.csv`（34 列）。卡片已關閉的列有封存時間為證；`/tmp` 各列查不到所屬執行。

本版會擋下這 13 份（卡片 `in_progress`）和異常一（內容無法證明）。之後每筆稽核都帶任務、卡片狀態、輪次結束時間和重查次數。

## 每日用量（`.orchestrator/metrics/supervisor-watchdog.jsonl` 每小時取樣，GiB）

| 日期 | 寫入 | 釋放 | 淨變化 | 最低可用 | 最高使用率 | 期末可用 |
|---|---|---|---|---|---|---|
| 12-26 | 25.6 | 11.8 | -13.8 | 39.60 | 83.6% | 39.60 |
| 12-27 | 34.8 | 5.4 | -29.4 | 8.79 | 96.4% | 10.24 |
| 12-28 | 14.2 | 37.8 | +23.5 | 8.95 | 96.3% | 33.79 |
| 12-29 | 19.8 | 34.4 | +14.6 | 32.49 | 86.5% | 48.36 |
| 12-30 | 41.4 | 24.5 | -16.9 | 12.97 | 94.6% | 31.44 |
| 12-31 | 41.6 | 35.7 | -5.9 | 14.37 | 94.0% | 25.59 |
| 01-01（至 12:37Z） | 33.0 | 26.7 | -6.4 | 4.19 | 98.3% | 19.23 |

這是整台主機的量，包含 Docker。上線後的成長需待合併並由 Ops 啟用後量測。

## 驗證（v4 隔離測試）

- `test_scratch_cleanup.py` 全檔 106 項，pytest 分 4 組執行，結束碼都是 0，沒有失敗、錯誤或略過；各項耗時合計 296 秒，主機負載約 17。v3 是 84 項。
- `test_supervisor_watchdog.py` 19 項、`test_supervisor_scope_injection.py` 6 項通過；`check_code_boundaries.py` 與 ruff 通過。
- **提交本檔時沒有本機完整結果：** `test_worktree_authority.py` 分三組重跑，一組已全部通過，另兩組還在跑，結果寫在 PR `#2322` 留言；`test_supervisor.py` 沒有在本機執行。兩者以 CI 為準。
- 變異測試：拿掉 42 個檢查（每次一個），41 個讓測試失敗。剩下一個是「`/tmp` 名稱沒有 run id」的判斷，拿掉後仍會被執行期間的檢查擋下，結果相同。未改動的對照組通過。
- 中斷測試：在寫清單、移離原名、刪檔、刪目錄、寫稽核的前後逐一送 SIGTERM 與 SIGKILL，消失的檔案與稽核一致，移離原名的檔案會放回。
- `1fbccf5c` 的 CI 53127330283 已完成，沒有失敗項目。本版 CI 以送審 SHA 為準。

## 驗證（v3 隔離測試，歷史）

- `test_scratch_cleanup.py` 全檔 84 項通過（直接執行）。pytest 結果與必要 CI 以送審 SHA 為準。
- `test_supervisor_watchdog.py`、`test_supervisor_scope_injection.py` 通過；`check_code_boundaries.py`、ruff、`git diff --check` 通過。
- 中斷測試：在寫清單、每次刪檔、每次刪目錄、寫稽核、移除清單的前後逐一送 SIGTERM（整項與逐檔）和 SIGKILL（逐檔）。每一點都核對消失的檔案數、位元組與稽核相同，下一次清理補完後不重複、不遺漏。
- 占用測試：不推進時鐘，在每一次刪檔或刪目錄之後讓程序進入，整項與逐檔都不再多刪一項。另有一項用真實程序與真實 `/proc`。
- 巢狀變更：改寫、新增、目錄換成外部連結、新掛載、新工作樹登記，兩種刪除方式都測。掛載變更通知另在獨立 mount namespace 以真實 bind mount 手動驗證一次。
- 變異測試：拿掉 18 個檢查（每次一個），測試都會失敗；未改動的對照組通過。
- 沒有本機重跑 `test_supervisor.py`，由 CI 執行。

## 驗證（v2 隔離測試，歷史）

- 更新三支與原驗收衝突的舊測試：`test_unsaved_git_work_is_kept_past_all_idle_thresholds`、`test_path_mentioned_by_the_board_is_kept_past_all_idle_thresholds`、`test_all_runs_of_an_open_task_are_kept_across_all_ages`。
- 新增回歸覆蓋：無 Git 副本含未證明檔／頂層未證明檔跨 `30h` 與 `80h` 及連續兩次掃描；`_guarded()` 直測與全推正例；`pytest-of-<user>/pytest-1` 巢狀非 Git 副本保留並計入 `kept["checkout_unsaved"]`；受保護檔案不開啟與外部符號連結跨 `80h`；深層巢狀 Git／非 Git 副本；途中任務狀態翻轉、`state_file`/`status_file` 損毀與非法 schema fail-closed、未知 worker 狀態；六類原負例跨 `30h` 與 `80h`；`_release_files` 途中例外、途中占用與確定性 `READY` 同步 `SIGTERM` 稽核計數一致性；`maintain_worker_scratch` 子程序端到端週期；watchdog 預設門檻固定檢查。
- 測試結果（詳見最終 commit trailers 與 PR CI）：
  - `python3 .orchestrator/test_scratch_cleanup.py`：76 passed（OK）
  - `python3 .orchestrator/test_supervisor_watchdog.py`：19 passed（OK）
  - `python3 .orchestrator/test_supervisor_scope_injection.py`：6 passed（OK）
  - `uv run pytest .orchestrator/test_supervisor.py -q`：exit 0（log 計 824 `.` / 6 `s`；在無衝突合併 `origin/dev` #2318 與最後 `_guarded` 巢狀 `kept` 計數微調前啟動，無關檔案範圍外未重跑）
  - `uv run ruff check .orchestrator/scratch_cleanup.py .orchestrator/test_scratch_cleanup.py`：All checks passed
  - `git diff --check`：通過
  - 遠端必要 CI：以本版送審 SHA 為準。

## 保留清單，請使用者決定

v1 當時的清單見 `kept.csv`（50 MiB 以上、72 項）與 `idle-volumes.csv`；目前的完整清單由程式每輪輸出，格式見「保留清單格式與對帳」。v2 起未對下列項目執行任何刪除或停止動作。

| 項目 | 佔用 | 為何保留 |
|---|---|---|
| 63 個閒置磁碟區 | 7.7 GB | 內容都是測試資料庫，但查不到是誰建立的 |
| `/tmp/dev14r10-ck` | 4.8 | 一個未推送的合併提交、一支未追蹤測試檔 |
| `/tmp/codex-scratch` | 2.8 | 設定明列排除 |
| 8 個 `combo`／`compose` 工作樹 | 約 3.7 | HEAD 是本機的試合併提交，沒有推送 |
| `/tmp` 中 4 個乾淨的工作樹（`odp-sorc-devcheck`、`oday-order-step58-*`、`oday-resume-*`、`odp_mqvb_base`） | 約 1.6 | 已推送，但不確定是否有人要用 |
| 遺留的 postgres 程序 | 每個約 0.06 | 不是本卡啟動的程式，卡片不允許停止 |
| 異常一（`b5eeb5ed`，203 檔 / 68,722,688 bytes） | 已刪 | 歷史無逐檔清單，無法確認非 git 內容是否遺失 |
| 異常二（`202f5be6/baseline`，2,273 檔） | 已刪 | 歷史無稽核紀錄與刪除前雜湊清單，無法獨立核實 |
