# ODP 20 項 structural remediation：結案 ledger

- 任務：`ODP-STRUCTURAL-REMEDIATION-CLOSEOUT-001`（owner Claude2，reviewer Codex）
- 編製日：2026-12-01（檔名沿用計畫日期 2026-09-03，以對應原計畫與待裁決清單）
- 凍結候選：`206dca5b850487a4935b4476d3b4ddadcc87cf6f`（`origin/dev`，PR #1801 merge；tree `b7d22beae5afc33776609894fe56a9d21303438a`）
- 來源：[修正計畫](../plans/ODP_REMEDIATION_PLAN_2026-09-03.md)、[待裁決事項](../plans/ODP_OPEN_DECISIONS_2026-09-03.md)、[處理結果](ODP_STRUCTURAL_REMEDIATION_2026-09-01.md)、[NetPlan 限制類別](../design/ODP_NETPLAN_CONSTRAINT_CLASSES_2026-09-01.md)、[需求裁決登錄表](../governance/ODP_REQUIREMENT_DISPOSITIONS.md)

## 結論

**Structural remediation 尚未完成，不得宣稱全案結案。** 20 項中：

| 狀態 | 項數 | 項目 |
|---|---:|---|
| `VERIFIED` | 11 | 1、2、4、5、6、9、13、14、16、17、18 |
| `DECIDED`（引用正式裁決） | 1 | 19 |
| `BLOCKED_BY_EVIDENCE` | 3 | 3（AVM 折舊 runtime 綁定）、7（Prediction Drift production 收據）、20（SHARED-008 與四條 NFR） |
| `OPEN` | 5 | 8（`root_cause` 裁決 §8 未定）、10（`ODP-SHARED001-DURABLE-ATOMIC-261201` 未完成）、11（#1802／#1803 未合併）、12（#1804 未合併）、15（`ODP-INT001-CDC-WAIVER-261201` 未合併；`EVENT` 仍缺證據） |

第 3、7、8、10、15 項不在 2026-12-01 指派時已知的三張未合併 PR（#1802／#1803／#1804）之內。第 10、15 項已有 2026-12-01 負責人正式裁決，但工程與治理清冊尚未跟上，各由具名 task 處理；第 3、7、8 項沒有被 2026-12-01 負責人裁決涵蓋，本文件不代為裁決或豁免。

NetPlan production solve → Operator UI → approval receipt E2E 與四類 governance／DB 閘在凍結 SHA 為綠（見「凍結 SHA 上的閘」）；這兩項驗收已滿足，但不改變上表的未結項目。

## 狀態用語

沿用[待裁決事項](../plans/ODP_OPEN_DECISIONS_2026-09-03.md)與[登錄表 §2](../governance/ODP_REQUIREMENT_DISPOSITIONS.md)：`OPEN`、`BLOCKED_BY_EVIDENCE`、`DECIDED`、`IMPLEMENTATION_READY`、`VERIFIED`。本文件把登錄表仍為 `IMPLEMENTATION_READY` 而裁決尚未作成的第 8 項記為 `OPEN`，因原待裁決清單 §8 本身仍為 `OPEN`。

「合併 PR」欄的 merge commit 已以 `git merge-base --is-ancestor <merge> 206dca5b` 逐一確認為凍結 SHA 的祖先（全部回傳 0）。

## 20 項 ledger

| # | 發現 | 狀態 | 實作／處置 | 合併 PR（merge → 核准 head） | 可重現 selector／收據 |
|---:|---|---|---|---|---|
| 1 | `Prediction.confidence` 預設 1.0 | `VERIFIED` | `ODP-CANONICAL-MEASUREMENT-NULLABLE-CUTOVER-001`：六個 canonical model 原子切 nullable，migration 000026 去掉替代 default 並加 `measurement_schema_version` | #1327 `e0d0726fac` → `2ea7cab0ce` | `tests/domain/test_canonical_measurement_nullable.py`、`tests/integration/test_canonical_measurement_production_paths.py`、`tests/integration/test_canonical_measurement_postgresql.py`（pgserver；不在 `requires_live_env` selector 內，本文件未單獨證實其 CI job）；lineage 見 [`ODP_CANONICAL_MEASUREMENT_LINEAGE_2026-09-03.md`](ODP_CANONICAL_MEASUREMENT_LINEAGE_2026-09-03.md) |
| 2 | SiteScore `average_confidence`／`data_quality_score` | `VERIFIED` | `ODP-SITESCORE-QUALITY-NULLABLE-001` | #1171 `901b4348ad` → `7b3536c883` | `tests/integration/test_sitescore_decision.py`、`modules/sitescore/tests/test_sitescore_production_runtime.py` |
| 3 | AVM `quality_score` 與折舊 | `BLOCKED_BY_EVIDENCE` | 品質分數：`ODP-AVM-QUALITY-NULLABLE-001` 已驗。折舊：`ODP-AVM-DEPRECIATION-CONTRACT-001`、`ODP-AVM-DEPRECIATION-INTEGRATION-001` 已合併，但登錄表 §4.9 與 manifest `ODP-FR-AVM-001/DEPRECIATION` 仍為 `BLOCKED_BY_EVIDENCE`：缺 Finance 核准綁定為 active policy 的 `DepreciationCutoverEvidence`、模型 registry／promotion／rollback 讀回與 production 以 `depreciation_applied=true` 執行的讀回（evidence owner：Finance Analytics Lead / AVM Domain Lead）。2026-10-09 #1446 的附條件核准明文不取代上述技術閘 | #1149 `2bfa3985f2` → `25aa291d17`；#1148 `739cbab19`（`ODP-AVM-DEPRECIATION-CONTRACT-001`）；#1295 `898c192d59` → `196f3acd43` | `tests/integration/test_avm_valuation.py`、`modules/avm/tests/test_avm_depreciation_contract.py`、`tests/governance/test_avm001_disposition.py`（只證實程式與 disposition 形狀，不證實 runtime 綁定） |
| 4 | `ModelReadyRecord` 兩個分數 | `VERIFIED` | `ODP-MODELREADY-QUALITY-NULLABLE-001`；production entry 與持久化補正 `ODP-MODELREADY-A4-REMEDIATION-001` | #1168 `10d47d17a7` → `a2a8d9c235`；#1290 `6218337fbe` → `a9b6cbbf28` | `tests/integration/test_model_ready_materialization.py`、`tests/integration/test_learninghub_dataset_snapshot_api.py`、`modules/learninghub/tests/test_learninghub_production_runtime.py` |
| 5 | canonical model 其餘五個 | `VERIFIED` | 與第 1 項同一 task、同一答案（計畫第 3 批不可拆） | #1327（同第 1 項） | 同第 1 項；`check_measurement_defaults` 不再有 `shared/domain/models.py::` 條目 |
| 6 | 三份租戶檢查的 `PLATFORM_ADMIN` 不一致 | `VERIFIED` | `ODP-TENANT-PLATFORM-ADMIN-FAILCLOSED-001`：fail closed 統一 | #1164 `541eb1fe2d` → `b678c18f20` | `tests/security/test_tenant_isolation_guard.py`、`tests/integration/test_market_data_facade.py` |
| 7 | Prediction Drift（`LH-005`） | `BLOCKED_BY_EVIDENCE` | `ODP-LH-PREDICTION-DRIFT-001` 程式與 worker 接線已合併；登錄表 §4.6 與 manifest `ODP-FR-LH-005/PREDICTION_DRIFT` 仍為 `BLOCKED_BY_EVIDENCE`：缺對 PRODUCTION alias 模型、真實 reference／current snapshot 與受治理 DecisionPolicy 執行 `monitor_prediction_drift` 並讀回 `MonitoringEvaluation` 的 production 收據（evidence owner：ML Monitoring Lead；登錄的 next review 2026-10-17 已過） | #1154 `0cbc5330f6` → `a7f7b7d9d1` | `modules/learninghub/tests/test_prediction_drift.py`（離線正反兩向；不是 production 收據） |
| 8 | `root_cause` 無生產者（`FCT-004`） | `OPEN` | `ODP-FCT-ROOT-CAUSE-CONTRACT-001` 已把欄位標為 `RESERVED (unproduced)`。凍結 SHA 另含 `61ae630c4`（`ODP-OPERATOR-R7-PARITY-INTEGRATION-001`）導入的 `ScopedDiagnosticEvidenceReader`：只保留不可變診斷事實，域層拒絕填 `cause_candidates`，Store Ops 讀取回 `ROOT_CAUSE_CANDIDATE_UNPRODUCED`，與 `RESERVED (unproduced)` 一致，不是根因推導。登錄表 §4.8 為 `IMPLEMENTATION_READY`（Wave 5+），並明載原待裁決清單 §8「保留或刪除」仍為 `OPEN`；治理未收到正式 amendment／waiver | #1155 `ee05af41b8` → `ec662b2ad3` | `tests/contract/test_root_cause_contract_disposition.py`、`tests/integration/test_forecastops_root_cause_evidence.py`（本機 37 passed，見下） |
| 9 | 人工校正無寫入路徑（`INT-006`） | `VERIFIED` | `ODP-INT-MANUAL-CORRECTION-AUDIT-001`：寫入路徑連同稽核 | #1175 `f02960fa81` → `0b3e1987d4` | `tests/contract/test_manual_correction_contract.py`、`tests/integration/test_manual_correction_persistence.py`（不在 `requires_live_env` selector 內，本文件未單獨證實其 CI job） |
| 10 | `PARTIAL` 無生產者（`SHARED-001`） | `OPEN` | 裁決：2026-12-01 負責人正式修訂（`DECIDED`）—— per-item partial 只限既有批次匯入路徑（XLSX／207 multi-status），durable `JobStatus` job 維持 all-or-nothing 加重試（見「2026-12-01 負責人裁決」）。工程現況與修訂不符：現行 `/api/v1/jobs` → default worker registry → `apps/worker/oday_worker/handlers.py::handle_batch_listing_intake` 仍逐列 commit 並寫 durable `PARTIAL`（`ODP-DURABLE-PARTIAL-IMPL-001` PR #1285 `91dd050ad1`），因此既不能寫「無 producer」，也不能寫「已符合 all-or-nothing」。修正由 `ODP-SHARED001-DURABLE-ATOMIC-261201`（2026-12-01 編製時 `todo`，未有 PR）處理；XLSX／207 路徑保留。repo 內登錄表 §4.5 與 manifest 仍為 `BLOCKED_BY_EVIDENCE` | #1319 `4298fc1527` → `a8c25a70fe`（disposition）；#1285 `91dd050ad1`（現行 durable PARTIAL） | `tests/governance/test_job_partial_disposition.py`；裁決記錄見下 |
| 11 | `SITE-001` Brand Transfer／Format Conversion | `OPEN` | 2026-12-01 負責人裁決為「以標明 SIMULATED 的輸入實作」，不是 waiver。實作未合併：Brand Transfer = `ODP-BRAND-TRANSFER-IMPLEMENTATION-001` PR [#1802](https://github.com/alfloop-dev/odayplus/pull/1802)（OPEN，review_approved，merge 排隊中）；Format Conversion = `ODP-FORMAT-CONVERSION-IMPLEMENTATION-001` PR [#1803](https://github.com/alfloop-dev/odayplus/pull/1803)（OPEN，in_progress）。manifest 兩成員仍 `absent`／`BLOCKED_BY_EVIDENCE` | 前置 #1316 `1e0f00b37c` → `ec36073c48`（disposition） | `tests/governance/test_site001_disposition.py`（只驗目前缺口形狀） |
| 12 | `NET-002` 租約限制 | `OPEN` | LEASE：2026-12-01 負責人裁決為以 3–5 家試點門市 SIMULATED 租約實作；`ODP-NET002-LEASE-IMPLEMENTATION-001` PR [#1804](https://github.com/alfloop-dev/odayplus/pull/1804)（OPEN，in_progress）。SEQUENCING 已在 manifest 為 `DECIDED`（登錄表 §4.1 正式 waiver），不影響本項仍 `OPEN` | 前置 #1321 `a04010cde2` → `8247088456`（disposition） | `tests/integration/test_net002_lease_disposition.py`（只驗目前缺口形狀） |
| 13 | `HZ-006` 熱區合併／拆分 | `VERIFIED` | `ODP-HZ006-MERGE-SPLIT-IMPLEMENTATION-001` | #1170 `eed8d51bb8` → `0585dd4997` | `tests/models/test_heatzone_merge_split.py`、`tests/integration/test_heatzone_composition_api.py`、`tests/ops/test_heatzone_composition_migration.py` |
| 14 | `PRICE-006` Bandit + Gate | `VERIFIED` | `ODP-PRICE006-BANDIT-GATED-001`：bandit 與 gate 同批 | #1179 `470f495d95` → `282a88fb88` | `tests/integration/test_priceops_bandit_gating.py`、`tests/unit/test_pricing_bandit.py`、`tests/contract/test_price_exploration_gate_schema.py` |
| 15 | `INT-001` CDC 接入 | `OPEN` | 裁決：2026-12-01 負責人具期限 waiver（到 2027-03-01，`DECIDED`）——來源為每日批次，在有來源需要 sub-daily freshness 前 CDC 不適用。寫回既有治理清冊由 `ODP-INT001-CDC-WAIVER-261201`（2026-12-01 編製時 `in_progress`，未合併）處理；在此之前登錄表 §4.7 與 manifest 的 `CDC` 仍為 `BLOCKED_BY_EVIDENCE`。`EVENT` 成員不在此 waiver 內，依原證據維持 `BLOCKED_BY_EVIDENCE`（scoped sensor `STOPPED`、機台事件 lifecycle 欄位與 live 實測仍缺）。前置 `ODP-INT001-CDC-DISPOSITION-001` 已合併；scoped adapter（#1340）已在 repo | #1317 `fa9cfb4a36` → `062dd0075b` | `tests/integration/test_int001_cdc_disposition.py`；裁決記錄見下 |
| 16 | `INTV-006` Adjust | `VERIFIED` | `ODP-INTV006-ADJUST-WORKFLOW-001`：stop-plus-recreate 與 lineage；營運實務由負責人 2026-10-09 確認（#1446 收據） | #1159 `ccb7c34d96` → `ea7b6cae2d` | `tests/integration/test_intervention_workflow.py`、`tests/governance/test_remediation_truth_reconciliation.py` |
| 17 | `LH-003` Backtest 發布閘 | `VERIFIED` | `ODP-LH003-BACKTEST-RELEASE-GATE-001` | #1165 `d3e344353a` → `ce7a3fadd7` | `modules/learninghub/tests/test_backtest_release_gate.py`、`tests/ops/test_backtest_migration.py` |
| 18 | `OPS-002` 留言 | `VERIFIED` | `ODP-OPS002-DECISION-COMMENTS-001` | #1158 `c1371572af` → `54e8c8f37d` | `tests/integration/test_operator_comments_api.py`、`apps/web/features/operator/__tests__/DecisionCommentsPanel.test.tsx` |
| 19 | merge queue 批次 | `DECIDED` | 2026-12-01 負責人裁決：工程參數，非產品需求；數值由 H08 記錄（2026-10-02 批次參數、2026-11-27 `check_response_timeout_minutes` 60→90）治理，見 [`docs/runbooks/dev-merge-queue.md`](../runbooks/dev-merge-queue.md) 第 44–45 行與 [`ODP-MERGE-QUEUE-H08-ACTIVATION-001`](human-decisions/ODP-MERGE-QUEUE-H08-ACTIVATION-001/README.md)。2026-11-27 核准由 Claude 轉錄，非負責人親簽（runbook 已載明）。2026-12-01 唯讀讀回 ruleset `20508144`（`dev-merge-queue`，active）：`check_response_timeout_minutes=90`、`min_entries_to_merge=2`、`min_entries_to_merge_wait_minutes=10`、`grouping_strategy=ALLGREEN` | #1777 `8a207604e0` → `032344930b`（`ODP-DEV-MERGE-QUEUE-CHECK-TIMEOUT-261123`） | `tests/contract/test_merge_queue_batch_policy.py`、`tests/security/test_branch_protection_policy.py` |
| 20 | `SHARED-008` 與 PERF／BATCH／AVAIL／RPO | `BLOCKED_BY_EVIDENCE` | `ODP-NFR-RUNTIME-EVIDENCE-001` 的 [`disposition.json`](runtime/ODP-NFR-RUNTIME-EVIDENCE-001/disposition.json)（2026-09-29）五項全為 `BLOCKED_BY_EVIDENCE`，`rollout_precondition.met=false`（dev／staging 無 admitted deploy 成功、production 零 deployment）；evidence owner 均為 Human/Ops，next review 2026-10-06 已過，之後 repo 內沒有新的 runtime 收據。凍結 SHA 的自動 dev release [run 46628841017](https://github.com/alfloop-dev/odayplus/actions/runs/46628841017) 在 build 階段 failure，deploy 被 skip | #1380 `a631b8c793` → `f6f4ac9cfa` | `docs/evidence/runtime/ODP-NFR-RUNTIME-EVIDENCE-001/verify_nfr_runtime_disposition.py` |

## 2026-12-01 負責人裁決

第 10、11、12、15、19 項引用的裁決只存在 canonical status root 的封存記錄，repo 內尚無對應收據檔：

- 記錄：`ai-task-archive/tasks/HUMAN-ODP-OPEN-REQUIREMENT-DISPOSITIONS-001.json`（status `done`，sha256 `d7eb57fd3a81260092d70e71e8950456088e7db3e2c5833a9108fc25e691fb4e`，於 2026-12-01 編製時讀取）；對應 `ai-activity-log.jsonl` 的 `superseded` 事件 `2026-12-01T06:32:26Z`。
- 內容：decider 蔡尚志、decision_date 2026-12-01、risk_owner 蔡尚志、review／expiry 2027-03-01；每項 reopen trigger 為「真實資料可得或負責人修訂」。
- 該事件由 agent `Claude` 轉錄負責人的決定，不是負責人在 repo 內的親簽收據。依登錄表 §3.2，本文件只引用，不代簽、不補欄位。

repo 內的 [`requirement-disposition-approval-receipt.json`](human-decisions/HUMAN-ODP-OPEN-REQUIREMENT-DISPOSITIONS-001/requirement-disposition-approval-receipt.json) 是 2026-10-09 的另一份核准（INTV-006 Adjust、AVM finance cutover），不包含 2026-12-01 的六項。

## 凍結 SHA 上的閘

### Hosted CI（push 到 `dev`，exact SHA `206dca5b`）

[CI run 46622560004](https://github.com/alfloop-dev/odayplus/actions/runs/46622560004)：`orchestrator`、`product`、`product-db`、`product-api-contract`、`product-node`、`product-lint-unit`、`product-e2e-gate`、`product-security`、`performance-gate` 全部 `success`。逐 job 讀 steps 確認步驟確實執行、不是被 scope skip：

| 閘 | job／step | 結論 |
|---|---|---|
| measurement defaults | `orchestrator` step 12「Refuse bounded scores that default to perfect」 | success |
| requirement members | `orchestrator` step 13「Check set-valued requirements against their member lists」 | success |
| vocabularies | `orchestrator` step 14「Check governed vocabularies for drift and new forks」 | success |
| DB 合約／migration／schema | `product-db` step 12「Test database contracts, migrations and schema gates」（`pytest -m requires_live_env tests/contract tests/ops tests/integration`） | success |
| product E2E | `product-e2e-gate` step 20「Run product E2E dev merge gate」 | success |

同一 SHA 另有 [merge_group CI 46615244518](https://github.com/alfloop-dev/odayplus/actions/runs/46615244518) 與 [review gate 46615244771](https://github.com/alfloop-dev/odayplus/actions/runs/46615244771) success；merge_group run 的 `product-*` 子 job 為 skipped，因此以 push run 為準。

### NetPlan production solve → Operator UI → approval receipt E2E

- Playwright：artifact `product-e2e-evidence-46622560004-1`（id 15474569924，digest `sha256:5e5b9f4b618d0b8ef100851d9999ffe88cde3be6e00bee85e28690a3f0f9c7b2`）內 `PRODUCT_E2E_EXECUTION_RECEIPT.json`：`tested_source.commit_sha=206dca5b…`、`status=passed`、`exit_code=0`、139/139 passed（playwright 130、pytest 9）、`normalized_receipt_sha256=a99653cf53d464b7b6181ba017813789a6df4ede3d6863447b221addcf28bb3c`。場景 `E2E-NET-001`「NetPlan scenario, solver alternatives, and approval」綁定 `tests/e2e/operator-network-rebalance.spec.ts::AVM + NetPlan workflow persists selected scenario and creates Govern approval without execution`，chromium 首次即 passed（retry 0）。該 spec 斷言未建模限制類別的 disclosure、無可 acknowledge 類別時不提供 acknowledgement 表單，以及 server 以 disclosure policy 拒絕送出。
- Python E2E（本機，凍結 SHA）：`tests/integration/test_netplan_disclosure_ui_e2e.py` 涵蓋 production solve → operator projection → durable approval receipt、未建模類別在 submission boundary fail closed、未授權／空理由 acknowledgement 被拒、HTTP payload 與 console fixture 一致；結果見下方本機收據。

### 本機重跑（凍結 SHA，`uv run --frozen`，Python 3.12）

主批次 2026-12-01T13:43:03Z–13:56:29Z，PostGIS 重跑與第 8 項於其後同日補跑；`git rev-parse HEAD` = `206dca5b850487a4935b4476d3b4ddadcc87cf6f`，執行時 worktree 除本文件外無修改。結果以各命令自身 exit code 與 JUnit 為準；JUnit 只存在執行機 `/tmp`，未提交，sha256 供同機比對。

| 命令 | exit | 結果 |
|---|---:|---|
| `uv run python delivery_toolchain/governance/check_measurement_defaults.py` | 0 | 5 known（sql 5）、5 筆具 owner 豁免；next expiry 2027-01-31 |
| `uv run python delivery_toolchain/governance/check_requirement_members.py` | 0 | 9 項 set-valued requirement、47 成員（42 satisfied、5 absent 有註記；BLOCKED_BY_EVIDENCE=8、DECIDED=1、IMPLEMENTATION_READY=1、VERIFIED=37） |
| `uv run python delivery_toolchain/governance/generate_vocabularies.py --check` | 0 | 3 governed、2 既有 fork、無新 fork |
| `pytest -q delivery_toolchain/governance/test_check_measurement_defaults.py delivery_toolchain/governance/test_check_requirement_members.py delivery_toolchain/governance/test_generate_vocabularies.py` | 0 | 136 tests、0 failure（JUnit sha256 `64f2da7c…70b6`） |
| `pytest -q tests/integration/test_netplan_disclosure_ui_e2e.py tests/governance/test_netplan_disclosure_policy.py tests/integration/test_netplan_hard_constraints.py tests/integration/test_netplan_production_constraints.py` | 0 | 77 tests、0 failure（JUnit sha256 `f1bd696b…c1fe05`） |
| 各項 regression：依上表 selector 選出的 21 個非 web 檔（見下方完整命令） | 1 | 408 tests、405 passed、3 failed；3 支皆為 `tests/integration/test_avm_valuation.py::test_postgresql_durable_avm_repository_*`，錯誤 `extension "postgis" is not available`（本機內建 pgserver 無 PostGIS）（JUnit sha256 `75988561…edfc74b`） |
| `pytest -q tests/contract/test_root_cause_contract_disposition.py tests/integration/test_forecastops_root_cause_evidence.py`（第 8 項） | 0 | 37 tests、0 failure（JUnit sha256 `e8a54668…f732159`） |
| 同 3 支，`env INTAKE_TEST_DATABASE_URL=<本機 postgis/postgis:16-3.5 容器>` | 0 | 3 tests、0 failure（JUnit sha256 `21c5c093…d4be9d`）；3 支皆為 `requires_live_env`，亦在 hosted `product-db` step 的 selector 內 |

各項 regression 完整命令：

```bash
uv run --frozen pytest -q \
  tests/domain/test_canonical_measurement_nullable.py \
  tests/integration/test_canonical_measurement_production_paths.py \
  tests/integration/test_sitescore_decision.py \
  tests/integration/test_avm_valuation.py \
  modules/avm/tests/test_avm_depreciation_contract.py \
  tests/integration/test_model_ready_materialization.py \
  tests/security/test_tenant_isolation_guard.py \
  modules/learninghub/tests/test_prediction_drift.py \
  tests/contract/test_root_cause_contract_disposition.py \
  tests/contract/test_manual_correction_contract.py \
  tests/models/test_heatzone_merge_split.py \
  tests/integration/test_priceops_bandit_gating.py \
  tests/integration/test_intervention_workflow.py \
  modules/learninghub/tests/test_backtest_release_gate.py \
  tests/integration/test_operator_comments_api.py \
  tests/governance/test_avm001_disposition.py \
  tests/governance/test_site001_disposition.py \
  tests/governance/test_job_partial_disposition.py \
  tests/governance/test_remediation_truth_reconciliation.py \
  tests/integration/test_int001_cdc_disposition.py \
  tests/integration/test_net002_lease_disposition.py
```

本機未跑：web vitest（`*.test.tsx`）、Playwright、完整 `requires_live_env` DB selector；這些以上方 hosted CI 收據為準。綠燈只證明程式與離線契約，不證明第 3、7、20 項要求的 production／runtime 收據。

## 未完成、未驗證或不在本任務範圍

1. 第 3、7、20 項缺 production／runtime 收據；第 8 項缺正式裁決；第 10 項待 `ODP-SHARED001-DURABLE-ATOMIC-261201` 讓 durable job 符合修訂；第 15 項待 `ODP-INT001-CDC-WAIVER-261201` 寫回清冊，且 `EVENT` 仍缺證據；第 11、12 項的實作 PR #1802／#1803／#1804 未合併。任一項未關閉前，本 ledger 不得改寫為全案完成。
2. 第 10、15 項的 2026-12-01 裁決尚未對帳進 `docs/governance/ODP_REQUIREMENT_DISPOSITIONS.md` 與 `delivery_toolchain/governance/set_valued_requirements.json`（兩者仍為 `BLOCKED_BY_EVIDENCE`）。本任務 owned path 只有本文件，未改動登錄表或 manifest；寫回由上列 task 處理。
3. `measurement_default_exemptions.json` 剩下的 5 筆是 migration 000004 的歷史 DDL 條目，全部 `expires: 2027-01-31`；屆時 `check_measurement_defaults` 會因過期豁免失敗，需在到期前決定處理方式。
4. 本文件未執行 staging／production 部署、未讀取 GCP runtime，也未改動 GitHub 設定；第 19 項的 ruleset 只做唯讀讀回。
