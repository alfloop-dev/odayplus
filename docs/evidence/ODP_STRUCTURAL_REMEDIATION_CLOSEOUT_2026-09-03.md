# ODP 20 項 structural remediation：結案 ledger

- 任務：`ODP-STRUCTURAL-REMEDIATION-CLOSEOUT-001`（owner Claude2，reviewer Antigravity；2026-12-09 由 Codex 改派）
- 編製日：2026-12-01；2026-12-09 依現行 dev 兩度重新盤點（檔名沿用計畫日期 2026-09-03，以對應原計畫與待裁決清單）
- 性質：**分階段 closeout（staged）**。依 2026-12-09 負責人決定，本版只把已合併的清冊寫回與 §8 裁決反映進 ledger，缺 live／production 收據、真實資料與具名簽核的項目照實維持 `BLOCKED_BY_EVIDENCE`；不是全案結案，也不是 GO
- 凍結候選：`206dca5b850487a4935b4476d3b4ddadcc87cf6f`（`origin/dev`，PR #1801 merge；tree `b7d22beae5afc33776609894fe56a9d21303438a`）
- 現行 dev 讀回（2026-12-09 第二次）：`a03cc51b05dd4061f200840c96b9beb657fcb3cd`（`origin/dev`，PR #1887 `ODP-STRUCTURAL-REGISTRY-WRITEBACK-261209` merge；tree `6c15d361f3007646a0da8106197c90497542ceab`）。各項狀態以此 SHA 的 `set_valued_requirements.json`、登錄表與待裁決清單為準；本分支仍以凍結候選為基底，未合併或 rebase dev
- 前一次 dev 讀回（2026-12-09 第一次）：`d3485177fc45c7d850f4e71c866f06d42bc6ba59`（PR #1851 merge；tree `ea8d4160c1f5615e0b2d310e188f64fa2ac0c0c8`），保留於「前一次 dev 讀回的閘」
- 來源：[修正計畫](../plans/ODP_REMEDIATION_PLAN_2026-09-03.md)、[待裁決事項](../plans/ODP_OPEN_DECISIONS_2026-09-03.md)、[處理結果](ODP_STRUCTURAL_REMEDIATION_2026-09-01.md)、[NetPlan 限制類別](../design/ODP_NETPLAN_CONSTRAINT_CLASSES_2026-09-01.md)、[需求裁決登錄表](../governance/ODP_REQUIREMENT_DISPOSITIONS.md)

## 結論

**Structural remediation 尚未完成，不得宣稱全案結案。** 20 項中：

| 狀態 | 項數 | 項目 |
|---|---:|---|
| `VERIFIED` | 11 | 1、2、4、5、6、9、13、14、16、17、18 |
| `DECIDED`（引用正式裁決） | 2 | 8（2026-12-09 負責人 requirement amendment：`root_cause` 維持 `RESERVED (unproduced)`）、19 |
| `BLOCKED_BY_EVIDENCE` | 7 | 3（AVM 折舊 runtime 綁定）、7（Prediction Drift production 收據）、10（durable job 已改 all-or-nothing；缺 drain／live queue／H06）、11（Brand Transfer／Format Conversion 已以 SIMULATED 實作並寫回清冊；缺真實 H03／H04 資料與具名簽核）、12（LEASE 已以 SIMULATED 實作並寫回清冊；缺真實 H05 資料與具名簽核）、15（CDC 已 waiver；`EVENT` 仍缺 lifecycle 欄位與 live 實測）、20（SHARED-008 與四條 NFR 缺 runtime 收據） |
| `OPEN` | 0 | — |

**本任務驗收第一條（20 項皆 `VERIFIED` 或有效正式處置、無 `OPEN`／`BLOCKED_BY_EVIDENCE`）未達成**：仍有 7 項 `BLOCKED_BY_EVIDENCE`。它們缺的是 live／production 收據、真實資料或具名人類簽核，repo 內的程式或測試補不出來；本文件不偽造這些收據，也不把 `satisfied`（程式已交付）讀成 `VERIFIED`。

2026-12-01 編製時的五項 `OPEN` 都已離開 `OPEN`：
- 第 10、11、12、15 項的前置已合併：#1802（`f3366948d2`）、#1803（`db39f9a876`）、#1804（`5849860379`）、#1812（`59eb367a1a`，CDC waiver 寫回）、#1814（`ca7e0a40cb`，durable job 原子化）。合併後改由清冊本身的 `BLOCKED_BY_EVIDENCE` 擋住，不是 `VERIFIED`。
- 第 11、12 項上一版記錄的「清冊未回寫、無負責 task」缺口已由 `ODP-STRUCTURAL-REGISTRY-WRITEBACK-261209`（#1887，merge `a03cc51b05`）補上：三個成員改為 `status: satisfied`（程式已交付），disposition 仍為 `BLOCKED_BY_EVIDENCE`，history 新增 2026-12-09 一筆（`observed_ref` = `d3485177…`，`source_sha` 分別為三個實作 merge）。
- 第 8 項由 2026-12-09 負責人裁決轉為 `DECIDED`（正式 requirement amendment），同樣由 #1887 寫回待裁決清單 §8、登錄表 §4.8 與 manifest。裁決紀錄與寫回補欄的揭露見「2026-12-09 負責人裁決」。

上述六個 merge commit 均以 `git merge-base --is-ancestor <merge> a03cc51b05dd4061f200840c96b9beb657fcb3cd` 確認為現行 dev 的祖先（全部回傳 0）。第 3、7 項沒有被 2026-12-01 或 2026-12-09 負責人裁決涵蓋，本文件不代為裁決或豁免。

NetPlan production solve → Operator UI → approval receipt E2E 與四類 governance／DB 閘在凍結 SHA、前一次與現行 dev 都為綠（見「凍結 SHA 上的閘」與「現行 dev 上的閘」）；這兩項驗收已滿足，但不改變上表的未結項目。

## 狀態用語

沿用[待裁決事項](../plans/ODP_OPEN_DECISIONS_2026-09-03.md)與[登錄表 §2](../governance/ODP_REQUIREMENT_DISPOSITIONS.md)：`OPEN`、`BLOCKED_BY_EVIDENCE`、`DECIDED`、`IMPLEMENTATION_READY`、`VERIFIED`。清冊成員的 `status`（`satisfied`／`absent`）只表示程式是否交付，與 disposition 分開：`satisfied` + `BLOCKED_BY_EVIDENCE` 是「程式已交付、證據未齊」，不是 `VERIFIED`。

「合併 PR」欄 2026-12-01 編製時列出的 merge commit 已以 `git merge-base --is-ancestor <merge> 206dca5b` 逐一確認為凍結 SHA 的祖先（全部回傳 0）。凍結 SHA 之後才合併的 #1802、#1803、#1804、#1812、#1814、#1887 不在凍結 SHA 內，改以現行 dev `a03cc51b` 確認（見「結論」）。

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
| 8 | `root_cause` 無生產者（`FCT-004`） | `DECIDED` | 2026-12-09 負責人蔡尚志裁定採原待裁決清單 §8 的「標成保留欄位」：以 requirement amendment 處置 `ODP-FR-FCT-004::ROOT_CAUSE_CANDIDATE`，`root_cause` 正式維持 `RESERVED (unproduced)`，不接 Heuristic 假生產者、不刪欄位。現行 dev（`a03cc51b`）：待裁決清單 §8 錨點 `fct004-root-cause-amendment-2026-12-09`、登錄表 §4.8 與 manifest 成員皆為 `DECIDED`（`previous_state: OPEN`；成員 `status` 維持 `absent`），`formal_decision_ref` = `docs/plans/ODP_OPEN_DECISIONS_2026-09-03.md#fct004-root-cause-amendment-2026-12-09`，expiry `2027-12-09`，scope 只涵蓋本成員、明載不宣稱根因推導存在。工程面：`ODP-FCT-ROOT-CAUSE-CONTRACT-001` 已把四個契約標 `RESERVED (unproduced)`；凍結 SHA 的 `ScopedDiagnosticEvidenceReader`（`61ae630c4`）只保留不可變診斷事實、域層拒絕填 `cause_candidates`、Store Ops 讀取回 `ROOT_CAUSE_CANDIDATE_UNPRODUCED`，與 amendment 一致。限制：裁決紀錄是 coordinator 轉錄（非 repo 內親簽），且 scope／risk_owner／expiry／reopen_trigger 由寫回任務補填、待負責人確認（見「2026-12-09 負責人裁決」） | #1155 `ee05af41b8` → `ec662b2ad3`（契約）；#1887 `a03cc51b05` → `1697388e12`（`ODP-STRUCTURAL-REGISTRY-WRITEBACK-261209`，裁決寫回） | `tests/contract/test_root_cause_contract_disposition.py`、`tests/integration/test_forecastops_root_cause_evidence.py`、`tests/governance/test_remediation_truth_reconciliation.py`；`check_requirement_members.py` 於 `a03cc51b` exit 0（見「現行 dev 上的閘」） |
| 9 | 人工校正無寫入路徑（`INT-006`） | `VERIFIED` | `ODP-INT-MANUAL-CORRECTION-AUDIT-001`：寫入路徑連同稽核 | #1175 `f02960fa81` → `0b3e1987d4` | `tests/contract/test_manual_correction_contract.py`、`tests/integration/test_manual_correction_persistence.py`（不在 `requires_live_env` selector 內，本文件未單獨證實其 CI job） |
| 10 | `PARTIAL` 無生產者（`SHARED-001`） | `BLOCKED_BY_EVIDENCE` | 裁決：2026-12-01 負責人正式修訂（`DECIDED`）—— per-item partial 只限既有批次匯入路徑（XLSX／207 multi-status），durable `JobStatus` job 維持 all-or-nothing 加重試（見「2026-12-01 負責人裁決」）。工程：`ODP-SHARED001-DURABLE-ATOMIC-261201` 把 `apps/worker/oday_worker/handlers.py::handle_batch_listing_intake` 從 #1285 的逐列 PARTIAL 改為單一 `engine.transaction()` 原子執行，同步 `POST /api/v1/intake-batches`（207）與 XLSX commit 保留逐列結果。現行 dev manifest `ODP-FR-SHARED-001/PARTIAL` 為 `status: absent`、disposition `BLOCKED_BY_EVIDENCE`（2026-12-01 history）：仍缺核准的 cutover 前 production drain、live queue／worker 收據與 H06 具名確認（evidence owner：Platform Infrastructure Lead）。manifest 未把 2026-12-01 負責人修訂列為 `formal_decision_ref`；是否以該修訂取代 H06 由負責人決定，本文件不代為判斷 | #1814 `ca7e0a40cb`（`ODP-SHARED001-DURABLE-ATOMIC-261201`）；#1319 `4298fc1527` → `a8c25a70fe`（disposition） | `tests/reliability/test_durable_partial_batch.py`、`tests/integration/test_assisted_listing_postgresql_runtime.py`、`tests/governance/test_job_partial_disposition.py`（SQLite 與隔離 PostgreSQL 的合成資料；不是 live 收據） |
| 11 | `SITE-001` Brand Transfer／Format Conversion | `BLOCKED_BY_EVIDENCE` | 2026-12-01 負責人裁決為「以標明 SIMULATED 的輸入實作」，不是 waiver。實作已合併：Brand Transfer = `ODP-BRAND-TRANSFER-IMPLEMENTATION-001`（migration 000037／Alembic 0030）；Format Conversion = `ODP-FORMAT-CONVERSION-IMPLEMENTATION-001`（migration 000038／Alembic 0031）。清冊已由 #1887 寫回：現行 dev（`a03cc51b`）manifest 兩成員為 `status: satisfied`（程式已交付）、disposition `BLOCKED_BY_EVIDENCE`，2026-12-09 history 記 `source_sha` `f3366948d2…`／`db39f9a876…`；登錄表與待裁決清單第 11 項同步更新。成員 note 明載端到端只跑在 SIMULATED 資料、未做 live／production 驗證，且「Satisfied as code only; not VERIFIED」。仍缺：真實 H03 跨品牌資料、真實 H04 轉型事件與財務參數，以及具名 Product Owner、ML Risk、來源 owner／Store Operations、Finance／Real Estate 與業務驗收簽核（evidence owner：Market Intelligence Lead / Commercial Strategy Lead；Retail Operations Lead / Site Economics Lead） | #1802 `f3366948d2`；#1803 `db39f9a876`；#1887 `a03cc51b05`（清冊寫回）；前置 #1316 `1e0f00b37c` → `ec36073c48`（disposition） | `tests/integration/test_brand_transfer_observations.py`、`tests/integration/test_format_conversion.py`、`tests/governance/test_site001_disposition.py`、`tests/ops/test_migration_backfill.py`（SIMULATED／離線；`a03cc51b` 本機結果見「現行 dev 上的閘」） |
| 12 | `NET-002` 租約限制 | `BLOCKED_BY_EVIDENCE` | LEASE：2026-12-01 負責人裁決為以 3–5 家試點門市 SIMULATED 租約實作；`ODP-NET002-LEASE-IMPLEMENTATION-001` 已合併（`solver/netplan/lease.py`、migration 000039／Alembic 0032，Operator 方案卡顯示 SIMULATED 揭露）。清冊已由 #1887 寫回：現行 dev（`a03cc51b`）manifest `ODP-FR-NET-002/LEASE` 為 `status: satisfied`、disposition `BLOCKED_BY_EVIDENCE`，2026-12-09 history 記 `source_sha` `5849860379…`。`enforce_lease_admissibility` 預設關閉時 `LEASE` 仍列於 `unmodelled_constraint_classes`；solve metadata 以 `data_provenance` 區分 `SIMULATED_ONLY`／`AUTHORITATIVE`。仍缺：真實 H05 租約主檔與候選檔期、以 `AUTHORITATIVE` 資料在兩個求解器開啟限制的讀回，以及具名 Product Owner、ML Risk、Store Ops、Real Estate Finance 與業務驗收簽核（evidence owner：Store Operations Lead / Real Estate Finance Lead / Data Platform Lead）。SEQUENCING 已在 manifest 為 `DECIDED`（登錄表 §4.1 正式 waiver） | #1804 `5849860379`；#1887 `a03cc51b05`（清冊寫回）；前置 #1321 `a04010cde2` → `8247088456`（disposition） | `tests/solver/test_lease_admissibility.py`、`tests/integration/test_net002_lease_disposition.py`、`tests/integration/test_netplan_hard_constraints.py`、`tests/integration/test_netplan_production_constraints.py`（SIMULATED／離線） |
| 13 | `HZ-006` 熱區合併／拆分 | `VERIFIED` | `ODP-HZ006-MERGE-SPLIT-IMPLEMENTATION-001` | #1170 `eed8d51bb8` → `0585dd4997` | `tests/models/test_heatzone_merge_split.py`、`tests/integration/test_heatzone_composition_api.py`、`tests/ops/test_heatzone_composition_migration.py` |
| 14 | `PRICE-006` Bandit + Gate | `VERIFIED` | `ODP-PRICE006-BANDIT-GATED-001`：bandit 與 gate 同批 | #1179 `470f495d95` → `282a88fb88` | `tests/integration/test_priceops_bandit_gating.py`、`tests/unit/test_pricing_bandit.py`、`tests/contract/test_price_exploration_gate_schema.py` |
| 15 | `INT-001` CDC 接入 | `BLOCKED_BY_EVIDENCE` | `CDC`：2026-12-01 負責人具期限 waiver（到 2027-03-01）已由 `ODP-INT001-CDC-WAIVER-261201` 寫回；現行 dev manifest `ODP-FR-INT-001/CDC` 為 `DECIDED`，`formal_decision_ref` = `docs/evidence/ODP_INT001_CDC_DISPOSITION_2026-09-03.md#int001-cdc-waiver-2026-12-01`，scope 明載不驗證 live CDC、不涵蓋其他成員。`EVENT` 成員不在此 waiver 內，manifest 仍為 `BLOCKED_BY_EVIDENCE`（2026-10-03：scoped `device_log` consumer 已合併於 #1340，缺 lifecycle 欄位與 live 實測），因此整項仍不能結案 | #1812 `59eb367a1a`（CDC waiver）；#1317 `fa9cfb4a36` → `062dd0075b`（disposition） | `tests/integration/test_int001_cdc_disposition.py`、`tests/governance/test_remediation_truth_reconciliation.py` |
| 16 | `INTV-006` Adjust | `VERIFIED` | `ODP-INTV006-ADJUST-WORKFLOW-001`：stop-plus-recreate 與 lineage；營運實務由負責人 2026-10-09 確認（#1446 收據） | #1159 `ccb7c34d96` → `ea7b6cae2d` | `tests/integration/test_intervention_workflow.py`、`tests/governance/test_remediation_truth_reconciliation.py` |
| 17 | `LH-003` Backtest 發布閘 | `VERIFIED` | `ODP-LH003-BACKTEST-RELEASE-GATE-001` | #1165 `d3e344353a` → `ce7a3fadd7` | `modules/learninghub/tests/test_backtest_release_gate.py`、`tests/ops/test_backtest_migration.py` |
| 18 | `OPS-002` 留言 | `VERIFIED` | `ODP-OPS002-DECISION-COMMENTS-001` | #1158 `c1371572af` → `54e8c8f37d` | `tests/integration/test_operator_comments_api.py`、`apps/web/features/operator/__tests__/DecisionCommentsPanel.test.tsx` |
| 19 | merge queue 批次 | `DECIDED` | 2026-12-01 負責人裁決：工程參數，非產品需求；數值由 H08 記錄（2026-10-02 批次參數、2026-11-27 `check_response_timeout_minutes` 60→90）治理，見 [`docs/runbooks/dev-merge-queue.md`](../runbooks/dev-merge-queue.md) 第 44–45 行與 [`ODP-MERGE-QUEUE-H08-ACTIVATION-001`](human-decisions/ODP-MERGE-QUEUE-H08-ACTIVATION-001/README.md)。2026-11-27 核准由 Claude 轉錄，非負責人親簽（runbook 已載明）。2026-12-01 唯讀讀回 ruleset `20508144`（`dev-merge-queue`，active）：`check_response_timeout_minutes=90`、`min_entries_to_merge=2`、`min_entries_to_merge_wait_minutes=10`、`grouping_strategy=ALLGREEN` | #1777 `8a207604e0` → `032344930b`（`ODP-DEV-MERGE-QUEUE-CHECK-TIMEOUT-261123`） | `tests/contract/test_merge_queue_batch_policy.py`、`tests/security/test_branch_protection_policy.py` |
| 20 | `SHARED-008` 與 PERF／BATCH／AVAIL／RPO | `BLOCKED_BY_EVIDENCE` | `ODP-NFR-RUNTIME-EVIDENCE-001` 的 [`disposition.json`](runtime/ODP-NFR-RUNTIME-EVIDENCE-001/disposition.json)（2026-09-29）五項全為 `BLOCKED_BY_EVIDENCE`，`rollout_precondition.met=false`（dev／staging 無 admitted deploy 成功、production 零 deployment）；evidence owner 均為 Human/Ops，next review 2026-10-06 已過，之後 repo 內沒有新的 runtime 收據。凍結 SHA 的自動 dev release [run 46628841017](https://github.com/alfloop-dev/odayplus/actions/runs/46628841017) 在 build 階段 failure，deploy 被 skip。2026-12-09 另有 `ODP-DEV-MANUAL-REDEPLOY-261204` 的 dev 手動部署 [run 48233977902](https://github.com/alfloop-dev/odayplus/actions/runs/48233977902) success（部署 `f3d96eb6c8`，非本文件任一 SHA；超出 lease 範圍部分由 #1889 記錄負責人追認），但那只是 dev 部署，沒有產生 SHARED-008 或 PERF／BATCH／AVAIL／RPO 收據；現行 dev 的 `disposition.json` 未變，`rollout_precondition.met` 仍為 `false` | #1380 `a631b8c793` → `f6f4ac9cfa` | `docs/evidence/runtime/ODP-NFR-RUNTIME-EVIDENCE-001/verify_nfr_runtime_disposition.py` |

## 2026-12-01 負責人裁決

第 10、11、12、15、19 項引用的裁決原始記錄在 canonical status root 的封存檔。現行 dev 只有第 15 項由 #1812 轉錄進 repo（`docs/evidence/ODP_INT001_CDC_DISPOSITION_2026-09-03.md#int001-cdc-waiver-2026-12-01` 與 manifest `decision_record`），其他各項 repo 內尚無對應收據檔：

- 記錄：`ai-task-archive/tasks/HUMAN-ODP-OPEN-REQUIREMENT-DISPOSITIONS-001.json`（status `done`，sha256 `d7eb57fd3a81260092d70e71e8950456088e7db3e2c5833a9108fc25e691fb4e`，於 2026-12-01 編製時讀取）；對應 `ai-activity-log.jsonl` 的 `superseded` 事件 `2026-12-01T06:32:26Z`。
- 內容：decider 蔡尚志、decision_date 2026-12-01、risk_owner 蔡尚志、review／expiry 2027-03-01；每項 reopen trigger 為「真實資料可得或負責人修訂」。
- 該事件由 agent `Claude` 轉錄負責人的決定，不是負責人在 repo 內的親簽收據。依登錄表 §3.2，本文件只引用，不代簽、不補欄位。

## 2026-12-09 負責人裁決（第 8 項）

- 記錄：canonical status root 中本任務的 activity note `2026-12-09T12:25:46Z`（actor Antigravity，coordinator 記錄）第 (1) 項：Open Decisions §8（`ODP-FR-FCT-004` `root_cause`）正式裁定為 `RESERVED (unproduced)`／amendment，不接假生產者。同一 note 第 (3) 項要求本任務在寫回合併後提交分階段 closeout，並把缺 live 收據的第 3、7、10、15、20 項明確標為 `BLOCKED_BY_EVIDENCE`。
- 寫回：`ODP-STRUCTURAL-REGISTRY-WRITEBACK-261209`（#1887，head `1697388e12`，merge `a03cc51b05`，2026-12-09T16:30:06Z 合併）把裁決寫入待裁決清單 §8 錨點、登錄表 §4.8 與 manifest `decision_record`。
- 揭露（照抄 #1887 的 `writeback_disclosure`）：裁決紀錄只載明結果與日期；scope、risk_owner（`蔡尚志 (負責人 / Owner)`）、expiry（`2027-12-09`）與 reopen_trigger 是寫回任務依最窄解讀補填，待負責人確認。該紀錄是 coordinator 轉錄，不是負責人在 repo 內的親簽收據。本文件依清冊把第 8 項記為 `DECIDED`，但若負責人不確認補填欄位，第 8 項應回到 `OPEN`。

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

## 現行 dev 上的閘（`a03cc51b`，2026-12-09 第二次讀回）

### Hosted CI

[merge_group CI 48338096023](https://github.com/alfloop-dev/odayplus/actions/runs/48338096023)（`headSha` = `a03cc51b05dd…`）：`orchestrator`、`product`、`product-db`、`product-api-contract`、`product-node`、`product-lint-unit`、`product-e2e-gate`、`product-security`、`performance-gate` 全部 `success`；同 SHA 的 [review gate 48338095846](https://github.com/alfloop-dev/odayplus/actions/runs/48338095846) success。逐 step 讀回：

| 閘 | job id／step | 結論 |
|---|---|---|
| measurement defaults | `orchestrator` 148424723119 step 12「Refuse bounded scores that default to perfect」 | success |
| requirement members | `orchestrator` 148424723119 step 13「Check set-valued requirements against their member lists」 | success |
| vocabularies | `orchestrator` 148424723119 step 14「Check governed vocabularies for drift and new forks」 | success |
| DB 合約／migration／schema | `product-db` 148424963423 step 12「Test database contracts, migrations and schema gates」 | success |
| product E2E | `product-e2e-gate` 148424963574 step 20「Run product E2E dev merge gate」 | success |

NetPlan E2E：artifact `product-e2e-evidence-48338096023-1`（id 16303113743，digest `sha256:bff76afef8b83ea1943ea6944336d3a5c54cfff6967657e301a79f1d38cb2a8e`）內 `PRODUCT_E2E_EXECUTION_RECEIPT.json`（檔案 sha256 `73223e8d4c464178298fae237c94f107a9312724d66dbbbbb7cbdc4d82c918c2`）：`tested_source.commit_sha=a03cc51b…`、tree `6c15d361…`、`status=passed`、`exit_code=0`、139/139 passed（playwright 130、pytest 9）、`normalized_receipt_sha256=a2df9e9478e08bb898aaa42ccb54ee81d22581bb98bb124b26f3d60aa8fe05db`；`E2E-NET-001` 綁定 `tests/e2e/operator-network-rebalance.spec.ts::AVM + NetPlan workflow persists selected scenario and creates Govern approval without execution`，chromium 首次即 passed（retry 0）。

同 SHA 的 push [CI 48349824524](https://github.com/alfloop-dev/odayplus/actions/runs/48349824524) 在 2026-12-09T17:15Z 讀回時仍 `in_progress`，本文件不引用其結論。

### 本機重跑（`a03cc51b`，`uv run --frozen --python 3.12`）

2026-12-09T17:16:22Z–17:26:06Z，在另建的 detached worktree（`git rev-parse HEAD` = `a03cc51b05dd4061f200840c96b9beb657fcb3cd`，無修改）執行；本分支未簽出 dev。JUnit 只存在執行機 `/tmp`，未提交，sha256 供同機比對。

| 命令 | exit | 結果 |
|---|---:|---|
| `uv run python delivery_toolchain/governance/check_measurement_defaults.py` | 0 | 5 known（sql 5）、5 筆具 owner 豁免；next expiry 2027-01-31 |
| `uv run python delivery_toolchain/governance/check_requirement_members.py` | 0 | 9 項 set-valued requirement、47 成員（44 satisfied、3 absent 有註記；BLOCKED_BY_EVIDENCE=7、DECIDED=3、VERIFIED=37）。與凍結 SHA 相比，SITE-001 兩成員與 NET-002 `LEASE` 由 absent 轉 satisfied，`ROOT_CAUSE_CANDIDATE` 由 `IMPLEMENTATION_READY` 轉 `DECIDED`，`INT-001/CDC` 由 `BLOCKED_BY_EVIDENCE` 轉 `DECIDED` |
| `uv run python delivery_toolchain/governance/generate_vocabularies.py --check` | 0 | 3 governed、2 既有 fork、無新 fork |
| `pytest -q` governance 三支測試檔（同凍結 SHA 的命令） | 0 | 136 tests、0 failure（JUnit sha256 `7d5062b2facbe040c5669efc3d0c699f0381b784ecca952ff264ce7680e3004f`） |
| `pytest -q` NetPlan 四支測試檔（同凍結 SHA 的命令） | 0 | 77 tests、0 failure（JUnit sha256 `8e61e42dde2498d36e6cd25964bed720b61935913490284be32a5be155544a57`） |
| 第 3、8、10、11、12、15 項 selector：見下方完整命令 | 1 | 271 tests、262 passed、9 errors；9 支皆為 `tests/integration/test_format_conversion.py::test_pg_*`（`requires_live_env`），錯誤 `extension "postgis" is not available`（本機內建 pgserver 無 PostGIS）（JUnit sha256 `0acb8d8752202575661a2b25be02e5d0182361255e6f91def367c38eec97989f`） |
| 同 9 支，`env INTAKE_TEST_DATABASE_URL=<本機自建 postgis/postgis:16-3.5 臨時容器>` | 0 | 9 tests、0 failure（JUnit sha256 `ee344f171830747d8c4baa62556292517064e464992bd7268ee8457af7010b91`）；容器用後即停止 |

第 3、8、10、11、12、15 項 selector 完整命令：

```bash
uv run --frozen --python 3.12 pytest -q \
  tests/contract/test_root_cause_contract_disposition.py \
  tests/integration/test_forecastops_root_cause_evidence.py \
  tests/reliability/test_durable_partial_batch.py \
  tests/governance/test_job_partial_disposition.py \
  tests/integration/test_brand_transfer_observations.py \
  tests/integration/test_format_conversion.py \
  tests/governance/test_site001_disposition.py \
  tests/solver/test_lease_admissibility.py \
  tests/integration/test_net002_lease_disposition.py \
  tests/integration/test_int001_cdc_disposition.py \
  tests/governance/test_remediation_truth_reconciliation.py \
  tests/governance/test_avm001_disposition.py
```

這些綠燈只證明 SIMULATED／離線契約、清冊形狀與 disposition 一致，不是第 3、7、10、11、12、15、20 項要求的 live／production 收據、真實資料或簽核。本機未在 `a03cc51b` 重跑其餘 VERIFIED 項的 selector、web vitest 與 Playwright；這些以上方 hosted CI 收據為準。

## 前一次 dev 讀回的閘（`d3485177`，2026-12-09 第一次讀回）

[merge_group CI 48285216236](https://github.com/alfloop-dev/odayplus/actions/runs/48285216236)（`headSha` = `d3485177fc45…`）：`orchestrator`、`product`、`product-db`、`product-api-contract`、`product-node`、`product-lint-unit`、`product-e2e-gate`、`product-security`、`performance-gate` 全部 `success`，`product-*` 子 job 本次確實執行（未被 skip）。逐 step 讀回：

| 閘 | job id／step | 結論 |
|---|---|---|
| measurement defaults | `orchestrator` 148238015306 step 12「Refuse bounded scores that default to perfect」 | success |
| requirement members | `orchestrator` 148238015306 step 13「Check set-valued requirements against their member lists」 | success |
| vocabularies | `orchestrator` 148238015306 step 14「Check governed vocabularies for drift and new forks」 | success |
| DB 合約／migration／schema | `product-db` 148238221813 step 12「Test database contracts, migrations and schema gates」 | success |
| product E2E | `product-e2e-gate` 148238221905 step 20「Run product E2E dev merge gate」 | success |

NetPlan E2E：artifact `product-e2e-evidence-48285216236-1`（id 16274847653，digest `sha256:bd284164889c63502f9fd662613f60c5ef1a4a4136ca974b685dd41b7f8ba122`）內 `PRODUCT_E2E_EXECUTION_RECEIPT.json`（檔案 sha256 `885d80c8eee292b5ed23101e3bf291818bc43a0dc89b39a3a776ef4e5ff2e7df`）：`tested_source.commit_sha=d3485177…`、tree `ea8d4160…`、`status=passed`、`exit_code=0`、139/139 passed、`normalized_receipt_sha256=cddefaaf82398c3dd773186b2769bed883e8a68f14a7cdc08254220ebe0b09c4`；`E2E-NET-001` 綁定同一支 `tests/e2e/operator-network-rebalance.spec.ts::AVM + NetPlan workflow persists selected scenario and creates Govern approval without execution`，raw result `passed`。

同 SHA 的 push [CI 48294234893](https://github.com/alfloop-dev/odayplus/actions/runs/48294234893) 在 2026-12-09 第一次讀回時仍 `in_progress`，本文件不引用其結論。第 10、11、12、15 項 selector 在此 SHA 未本機重跑，已改在 `a03cc51b` 重跑（見上節）；它們是否落在 hosted job 的 selector 內，本文件未逐檔證實。

## 未完成、未驗證或不在本任務範圍

1. 仍為 `BLOCKED_BY_EVIDENCE` 的 7 項與各自缺的證據：
   - 第 3 項：Finance 核准綁定為 active policy 的 `DepreciationCutoverEvidence`、模型 registry／promotion／rollback 讀回、production 以 `depreciation_applied=true` 執行的讀回。
   - 第 7 項：對 PRODUCTION alias 模型、真實 snapshot 與受治理 DecisionPolicy 執行 `monitor_prediction_drift` 並讀回 `MonitoringEvaluation` 的 production 收據。
   - 第 10 項：cutover 前 production drain、live queue／worker 收據與 H06 具名確認（或負責人明示以 2026-12-01 修訂取代 H06）。
   - 第 11 項：真實 H03／H04 資料，以及具名 Product Owner、ML Risk、來源 owner、Store Operations、Finance／Real Estate 與業務驗收簽核。
   - 第 12 項：真實 H05 租約資料、`AUTHORITATIVE` 雙求解器讀回與具名簽核。
   - 第 15 項：`EVENT` 的 lifecycle 欄位與 live 實測。
   - 第 20 項：可信 rollout 後的 SHARED-008 與 PERF／BATCH／AVAIL／RPO runtime 收據。

   任一項未關閉前，本 ledger 不得改寫為全案完成或 GO。
2. 第 8 項的 `DECIDED` 依賴 #1887 補填的 scope／risk_owner／expiry／reopen_trigger 經負責人確認；未確認前這是本 ledger 唯一建立在轉錄紀錄上的正式處置（第 10、11、12、15、19 項引用的 2026-12-01 裁決同樣是轉錄，見上）。
3. 第 10、11、12、15 項的清冊現況已由 #1812、#1814、#1887 寫回現行 dev。本任務 owned path 只有本文件，未改動登錄表、manifest 或產品程式。
4. `measurement_default_exemptions.json` 剩下的 5 筆是 migration 000004 的歷史 DDL 條目，全部 `expires: 2027-01-31`；屆時 `check_measurement_defaults` 會因過期豁免失敗，需在到期前決定處理方式。
5. 本文件未執行 staging／production 部署、未讀取 GCP runtime，也未改動 GitHub 設定；第 19 項的 ruleset 只做唯讀讀回。
