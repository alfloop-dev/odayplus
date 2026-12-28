# 原生無版本工程 blocker 的精確裁決

- 任務：DEV-FIX-E85D1F2BE36DA7AB；owner Pi；指定獨審 Codex。
- 基準：`b0c385360760ced4fee41853db00d540374107c0`（origin/dev）。
- 實作 anchor：`fa5e3197478c07ad957b2187b250caa7068389b8`；其後本次提交僅補回歸及本文，未再改實作。
- 原卡：DEV-FIX-616B9C8B365363B0；本交付不操作原卡，不代表其已復工或完成外部驗收。

## 證據與接回位置

唯讀核對原卡 2026-12-27T21:26:29Z blocker：task_id、owner、waiting_for=Orchestrator、message、status=open、created_at，沒有事件版本。其原始活動列只有 ts、agent、type=blocker、task_id、`Blocked on Orchestrator: <完整 message>`。目前版原生 blocker 已有版本，不需改寫。

`TaskEventPersistenceTests.seed_legacy_blocker` 在暫存看板重建此時間及無版本形狀，訊息改用合成的 NativeParserConflict 診斷，不複製原卡候選或狀態。修正前同一原生交易案例在 `_parse_note_decision_binding_flags` 以 `Unknown event reference` 拒絕；修正後精確裁決並拒絕重播。

接回既有 `command_note → _parse_note_decision_binding_flags → _settle_orchestrator_decision_wait`。使用既有 `--legacy-event-id` namespace：`legacy:blocker:<既有 _blocker_identity_ref 的 legacy_blocker_fingerprint>`。此值只表示身分，不是權限或核准。沒有新增管理角色、命令、repository、批次解除或 fallback。

只有 Orchestrator 的明確逐筆裁決可使用此入口；必須同時證明：

1. 完整既有指紋唯一對應一筆完全無事件欄位的 open blocker；半成品版本不得降級。
2. 卡仍 blocked 且等待 Orchestrator；blocker 無其他 kind／人工或獨審義務；blocker owner 與現任 owner 一致，建立時間有效。
3. 現行 canonical activity log 中，卡號、owner、時間、完整原始訊息恰有一筆無版本來源。缺檔、輪替缺證、壞列、重複或版本不符均拒絕，不搜尋 archive 補權限。

既有 settlement 繼續負責只解除指定身分、保留其他 blockers、handoffs、未決 note/reopen、人工／獨審 gate 與候選／審查資料。普通留言即使寫「approved」仍不解除任何 blocker。版本化事件沿原入口逐筆裁決。

## 實跑收據（2026-12-28）

本機 Python 3.12；直接使用原生交易、暫存 status root 和 production dispatcher；網路/provider/worker launch 邊界有替身，沒有操作現役服務。初次未指定 Python 的 uv 命令因預設 3.14 無 pgserver wheel 而 exit 2；改用專案支援的 3.12，沒有將依賴錯誤算成測試結果。

| 驗證 | 結果 |
| --- | --- |
| 修正前 `uv run --python 3.12 pytest -q scripts/test_ai_status.py::TaskEventPersistenceTests::test_legacy_native_blocker_exact_decision_and_replay` | exit 1，Unknown event reference |
| 同案例修正後 | exit 0 |
| `uv run --python 3.12 pytest -q scripts/test_ai_status.py --junitxml="$ORCH_SCRATCH_DIR/native-full.xml"` | exit 0；476 testcase、0 fail/error/skip；含 subtests 的 JUnit tests=1460；499.175s |
| `uv run --python 3.12 pytest -q .orchestrator/test_blocker_recovery_authority.py .orchestrator/test_dispatch_engine.py .orchestrator/test_supervisor.py --junitxml="$ORCH_SCRATCH_DIR/dispatch-full.xml"` | exit 0；1143 testcase 中 1137 通過、6 既有 skip，0 fail/error；含 subtests 的 JUnit tests=1960；322.684s |
| `uv run --python 3.12 ruff check scripts/ai_status.py scripts/test_ai_status.py .orchestrator/test_blocker_recovery_authority.py` | exit 0 |
| `git diff --check` | exit 0 |

六項 skip 均是既有 `QuarantineAndPreserveDirtyWorktreeTests`：dirty worktree recovery lease 已移除，與本修改無關。supervisor 原有 fork 測試產生兩筆 DeprecationWarning。

日誌、JUnit 及同 shell 捕捉的退出碼保存於本輪 scratch：`/home/lupin/odayplus/.orchestrator/worker-runtime/scratch/pi-20261228T155251Z-95c1b137/`（legacy-before.log、legacy-after.log、native-full.log/.xml/.exit、dispatch-full.log/.xml/.exit）。完成判定來自工具正常返回及 exit code；統計只讀既有 JUnit，未為統計重跑。

新增回歸涵蓋同文字不同時間、重複 board/log、來源 owner／卡號／時間／全文不符、現任 owner 改變、輪替與壞 log、半成品版本、未決 note/reopen、人工與獨審等待、並行寫入 gate、重播及版本化事件。連續派工矩陣 10 案（legacy/v1 × 無其他義務／人工／獨審／note／reopen）全部實跑：合法裁決後無其他義務只排一次；其餘全部不排工。

## 未完成與不在範圍

- 同版 GitHub CI 與 Codex 獨審須以最終 PR head 的收據為準；本文不預先聲稱成功。
- 管理器事件參數、失效批次呼叫仍由其既有維護入口修正。
- 未操作原卡、未改現役服務／設定、未進行產品 E2E 或原卡的外部驗收。
