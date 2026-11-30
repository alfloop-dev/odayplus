# #1783：production DB 證據判讀索引

- Task：`ODP-CORE-OPS-DB-EVIDENCE-REVIEW-1783`；撰寫 Pi；指定獨立 reviewer Codex2（由 Supervisor／PR 審查，本文不是審查核准）。
- 判讀日期：2026-11-30；repo 基準：`origin/dev` = `07d3c2354ab79c6ed8faeca5ce4def61e1a77625`。
- **結論：HOLD。** 已有當下 catalog 查核的公開報告，但未證明期間沒有 DDL／migration；不可據此恢復首次發布。本文僅回接 [#1783](https://github.com/alfloop-dev/odayplus/issues/1783)，不關閉事故、不是 admission input、GO、lease 或環境操作授權；不改寫 [原核准封存](../ODP-PRODUCTION-ADMISSION-9DE70F949-001/README.md)。

## 1. 可追溯證據與可信範圍

本次只讀 GitHub 公開可引用證據及上述 git tree；未呼叫 live cloud、讀取客戶資料列／憑證、建立 clone／Job、部署或變更 IAM／policy／workflow／lease。以下「獨立核對」指直接讀取 hosted artifacts／Actions metadata，不表示重新查過 production。

| 證據 | 本次判讀與限制 |
| --- | --- |
| [12:40 DB 查核報告（7278770655）](https://github.com/alfloop-dev/odayplus/issues/1783#issuecomment-7278770655) | **執行者報告，非獨立 DB 驗證**。公開內容提供時間、目標、結果與兩個雜湊，未附原始 SQL、CSV 或可獨立讀取的 operation 回條；無法重算或驗證查詢至輸出的完整綁定。DBA 放寬身分、暫存桶授權／撤銷／清理、登入清單不變與 Jobs=0 亦屬該報告，未由本次重查。 |
| [08:22 inventory／歷史報告（7272835547，08:40 修訂）](https://github.com/alfloop-dev/odayplus/issues/1783#issuecomment-7272835547) | **執行者報告**：08:13Z ODay API/Web absent、Jobs/executions/triggers=0；截至 08:18:31Z 的 `_Required` 37 筆事件及 production store generation 核對。未提供可獨立重查的完整雲端輸出，不能把同一人的後續留言當成交叉驗證；控制面／請求日誌也不是 SQL DDL 歷史。附 SQL 是限權交易查核提案，不是後來 managed export 實際 SQL 的證明。 |
| [原 manifest，build run 45995201655 / artifact 15196495929](https://github.com/alfloop-dev/odayplus/actions/runs/45995201655/artifacts/15196495929)；[absence 15305194765](https://github.com/alfloop-dev/odayplus/actions/runs/46250084828/artifacts/15305194765)；[admission 15305204707](https://github.com/alfloop-dev/odayplus/actions/runs/46250084828/artifacts/15305204707)；[promotion 15314398909](https://github.com/alfloop-dev/odayplus/actions/runs/46250084828/artifacts/15314398909) | **已直接下載、讀取原 artifacts**，均可取得，未改原件。release/candidate/manifest、四個 image digest 相符；migration 與 worker 共用 image。可支持下節原 run 時序，不是今天的 inventory、DB 歷史或對 durable store 的新驗證。 |
| [run 46250084828 / attempt 1，deploy job 141306491921](https://github.com/alfloop-dev/odayplus/actions/runs/46250084828/job/141306491921) | **已直接讀 jobs/steps 與失敗 log**，獨立支持 capture parser 失敗及後續 skipped。GitHub production deployments API 另讀得三筆（8137217655、8143387071、8143399225），與兩次嘗試的報告相容；GitHub deployment 記錄不涵蓋所有手動 SQL／雲端變更。 |
| [11/27 DR 原 receipt](../ODP-PRODUCTION-ADMISSION-9DE70F949-001/production-dr-drill/production-dr-drill-receipt.json) | git tree 內原件記載來源 `oday` baseline 的 `schema_table_counts={}`；restore operation DONE、instance RUNNABLE。但也明載還原端 SQL probe 因參數切分而未查詢，`pitr_clone_executed=false`。其 `result=pass`／`rpo_observed_minutes=0` 不能擴張為還原資料比對成功，更不能覆蓋 11/29–30 的 schema 歷史。 |

## 2. 原 admission 與故障時序（UTC）

- 舊 release `odp-9de70f949915`，candidate `9de70f949915706d1bad1bc25c24b681eeb902e9`，manifest `sha256:964d00090d8516b30d6329dcc5e0550cbab0342f9d32567b651003aa12ef0ccd`。run 的 event/head SHA 是 `17084b4bc35d14e4268eb5ad9287758bfb6cee5d`，**不是 candidate SHA**。
- `2026-11-29T10:00:37Z` absence 只觀察 `odayplus-prod-20260826 / asia-east1` 的 API/Web 與三個候選 SHA-suffixed Jobs，共五個 target absent。不能排除其他 release 或後來建立再刪除。receipt 的 sealed `target_environment=staging` 與實際 `environment=production`、production absence_readback 是不同欄位，不是將 staging inventory 冒充 production。
- admission 記錄 `admitted=true`、lease `lease-547a2a9ef047662299e27dd32fb45c8d`、task `ODP-PROD-DEPLOY-9DE70F949-002`，於 `10:00:59.246854Z` consumed；不能退回 issued 或把它當新版許可。
- deploy step 19 promotion 成功（`14:24:07Z`）；step 21 capture 於 `14:24:08Z` 失敗。log 顯示 Python 3.14 在 `_build_parser()` 註冊 switch 的 `100% traffic` help 時拋出 `ValueError: badly formed help string`，不是完成了 production snapshot。
- step 23 Cloud SQL backup、step 25 Deploy Cloud Run（含 migration／切流）均 **skipped**，watch/cleanup job 亦 skipped。驗證報告上傳成功不等於部署成功。這排除了**該 run 這些步驟**的執行，不能排除其他 run、手動 SQL 或更早 serving blue。

## 3. 當下 SELECT 能／不能證明什麼

[最新報告](https://github.com/alfloop-dev/odayplus/issues/1783#issuecomment-7278770655) 將目標綁為 `odayplus-prod-20260826:asia-east1:oday-prod-foundation-sql` / `oday`，操作起訖 `2026-11-30T12:38:11.843Z–12:38:22.849Z`，DB 時鐘 `12:38:12.177497Z`。此 UTC 落在操作窗內，時序相容；但 `current_database()` 只能識別庫名，不能單獨識別 instance。來源仍依賴所報管理面核對，且該 operation 未回顯 SELECT 全文。

報告稱 `public.oday_plus_alembic_version`、`public.alembic_version`、`odp_runtime.schema_migrations`、`core.tenants` 四個 relation absent，非系統 schema 的普通／分割／外部表（`relkind r/p/f`）合計 0。若來源／SQL 綁定成立，這只支持**該時點、該庫、該範圍**未見這些關係及表；不代表所有資料庫、所有 schema 物件（view、sequence、function 等）皆空，也不是 migration ledger 內容查證，更不能證明從未建表後刪除。

實際採用 managed CSV export，**不是**原限權 reader／私網 Job。`transaction_read_only=off`，只能稱固定語句為 SELECT，不能稱交易或身分強制唯讀；也不能沿用提案中 `BEGIN ... READ ONLY`、REPEATABLE READ、timeout／ROLLBACK 的保證。公開的 SQL 雜湊 `2cf78296485c62723045cc6d6cbd7199a3881dafdfc8ca31b153903641999fba` 與 CSV 雜湊 `963b5e476e30ec7b2b84cb6da8cd37cb7efa545c6d079bbb3f42eebb5d07e9c5` 是後續比對參照，不是本次已驗證的內容；08:40 提案 SQL 的雜湊亦不可替代實際 export SQL。

## 4. 歷史缺口與最小下一決策

尚無本次可取得、足以覆蓋 `2026-11-29T10:00:37Z` 至 `2026-11-30T12:38:12.177497Z` 的 authoritative SQL／DDL chronology。公開報告已明說 PgAuditEntry／DDL 篩選零匹配但有一般 PostgreSQL 日誌；沒有證明 audit 在全區間啟用、涵蓋所有身分／DDL、完整保留且查詢可見。**零匹配不是零變更。** 若需排除更早 serving release，還須另覆蓋其部署 lineage；11/27 baseline 也不是連續歷史。

PITR 啟用、保留七天或任何幾個時間點的 snapshot，都不是完整的 DDL 稽核：兩個同樣空的 snapshot 之間仍可能 create/drop；本次沒有新建／還原 clone，原 DR 也沒有 PITR clone。Actions skipped、控制面備份成功與一次 catalog 空清單無法補上這個缺口。

**最小下一步是請原 release owner／DBA 作證據可得性決定，不是再申請同一登入或直接重跑查核：**能否從既有紀錄提出上述起訖、instance/DB、記錄來源、啟用／保留／查詢範圍及權限限制均可追溯的 DDL／migration 變更時間線（包括手動路徑）？若能，另供獨立 reviewer 判讀；若不能，明確確認「歷史不可重建」並交 Human/Ops 與產品 reviewer 決定是否另開事故／復原設計評估，**保持 HOLD，不以風險接受留言當 manual GO**。目前亦沒有執行有效期限或查核後無競態的證明。

依 [§8.5.1（NOT ENABLED）](../../../deployment/EPHEMERAL_STAGING_PRODUCTION_ROLLOUT_PLAN.md#851-已准入但未切流復原提案not-enabled)，完整 inventory/history、原紀錄身分綁定、無衝突與 fresh readback 仍各自必要。既有 `check_runtime_admission.py::initial_release_admission_errors` → `release_manifest.py::initial_release_lineage_errors` 仍拒絕其他 manifest 已 consumed 的首次發布；本文未新增例外。確有 serving blue 才評估 §8.4；[core-ops runbook §6](../../../runbooks/core-ops.md#6-首次-release-已-commit-後的下線負責人決定-d2026-11-27) 只適用已 `DEPLOYMENT_COMMITTED=true`，不能套在本次 pre-cutover 失敗。

## 5. 三條事實不可混用

- **當前 production**：最新公開 DB 報告是點時觀察；雲端 inventory／DDL 歷史未由本次重新驗證，仍不足放行。
- **dev CLI 修正**：[PR #1784](https://github.com/alfloop-dev/odayplus/pull/1784) 已合併至 `dccf2983397488c3185cef1e0d6444244f36f5ba`，本次直接核對 PR metadata 及 origin/dev 的 `100%%` 修正；dev 成功或 source fix 不代表 production 已部署。
- **舊 admission**：只綁舊 SHA／manifest／digests 與 consumed lease；沒有可據此虛構的 serving predecessor，不准換 source、補寫原 receipt 或重用舊 GO。本 task 交正常 PR 給 Codex2 獨立審查後回報 #1783，事故保持開啟。

## 6. 提請 Human/Ops 決策：保留舊狀態的新基準前滾（僅設計，未授權）

`ODP-CORE-OPS-RECOVERY-BASELINE-OPTIONS-1783`；Pi 提案，待 Codex2 獨立審查。2026-11-30 以 `origin/dev=cbb7a9dbbd3bfe006911fcddc533893fa197a4a1` 核對下列既有入口；本節只追加決策，不改 §1–5 裁決、§8.5.1、任何 admission input 或原核准。未呼叫雲端／credentials／客戶資料，未建立 clone、資源、shadow deployment 或執行切換／清理。

**承接而非翻案。** [PR #1786](https://github.com/alfloop-dev/odayplus/pull/1786) 的 Codex2 獨立裁決針對 exact head `555a299bcb45f648be9522aae4cb1293127dbbcf`，原文為「HOLD 保留；由原 release owner/DBA 決定能否提出完整 DDL/migration chronology，不能則明列歷史不可重建交 Human/Ops 與產品 reviewer。此核准僅限 evidence note，不是 admission input 或部署授權。」[13:30Z Monitoring 補充](https://github.com/alfloop-dev/odayplus/issues/1783#issuecomment-7279938735) 不在該 approved head：有活動計數，但 UTILITY=1 無語句／身分、下一桶 6 跨越觀察時點，不能認定 DDL，也不能排除 DDL。已老化的點時 catalog 與這些計數均不補歷史。以下是在**歷史仍未知／可能不可重建**下的待評估選項，不宣稱不可重建已獲 DBA 確認；不再要求同一登入或重查空庫。若後來有 authoritative chronology，回交 [原 §8.5.1](../../../deployment/EPHEMERAL_STAGING_PRODUCTION_ROLLOUT_PLAN.md#851-已准入但未切流復原提案not-enabled) 判讀，不在此重製例外。

### 6.1 請負責人現在選什麼

| 選項 | 可核准／駁回的決定與代價 |
| --- | --- |
| A：繼續 HOLD | 不派工程、不建立新基準、不切換。保留既有 DB、release、staging、consumed lease 與證據；發布延後，既有保留／儲存成本仍在。提議 24 小時內由 Human/Ops 指定下一決策時間與保存責任人；不是到期自動放行或刪除。 |
| B：接受新基準前滾的設計方向（建議） | **production 仍 HOLD**；僅同意另案提出工程 scope／獨立審查與演練成本上限，不同意建庫或部署。新基準須有正向可識別的建立／來源、schema／資料契約與自建立起的變更紀錄，保全舊狀態但不替舊歷史洗白。可否承接既有業務、是否需要資料移轉／對帳、可否成為新 production target，均待資料及相依 workload owners 明確核准；不能預設空庫可取代。 |

**建議給 Human/Ops（`bjoe734@gmail.com`）：選 B 的「設計方向」，不是 GO；先讓 release owner 提出下述最小工程變更給產品／架構／Ops 獨立審查。若無法證明資料保全、唯一發布流程能拒絕錯誤目標及安全停止，選 A，不付費試錯。** 新基準不是 serving predecessor；不得偽造 rollback、重置 production lineage/store、改名環境或把它偽裝成另一個首次發布。

### 6.2 現行程式能否支援：不能直接執行，最低另審範圍

- **既有 read／validation owner**：[Runtime Release](../../../../.github/workflows/deploy-dev.yml) admission 呼叫 [probe_release_target_absence.py::verify_manifest_recovery](../../../../delivery_toolchain/release/probe_release_target_absence.py) 與 [check_runtime_admission.py::initial_release_admission_errors / admit_release](../../../../delivery_toolchain/release/check_runtime_admission.py)，由 [release_manifest.py::validate_release_admission / initial_release_lineage_errors](../../../../delivery_toolchain/release/release_manifest.py) 判讀。production store 已 consumed 其他 manifest，連新的 staging initial-release admission 也拒絕；現行只有真實 rollback binding 或 initial-release recovery，**沒有「未知 DDL 歷史的新基準復原」契約**。換 DB／secret 不改此判斷；absence probe 只讀五個 Cloud Run target，更不證明 DB lineage。
- **最低工程提案一：同一 owner 的復原契約與授權整合。** 另案設計如何在既有 manifest validator／唯一 admission reader 內，綁定原事故、原 consumed 紀錄、新 baseline 身分與來源、exact SHA／digests、允許動作及失敗後保全方式；保留簽章、期限、來源／租戶／環境核對及 CAS，不能以通用 override 或假 rollback 滿足 schema。未知舊歷史不能套用 §8.5.1 的「已排除 runtime/migration」前提；若 reviewer 不接受此新語意，硬性 no-go。本節不選 schema、不新增 release 分支／第二套 validator，也不啟用例外。
- **最低工程提案二：資料目標與保全的端到端綁定。** 現行 [deploy_cloud_run_waji.sh](../../../../product_ops/deployment/deploy_cloud_run_waji.sh) 先跑 [validate_cloud_run_live_deployment.py::preflight_checks](../../../../product_ops/deployment/validate_cloud_run_live_deployment.py)，再以 `ODAY_DATABASE_URL_SECRET` 注入 migration／API（Web 也綁同一引用）。workflow 的 `Take pre-migration production Cloud SQL backup` 只核對 `GCP_CLOUD_SQL_INSTANCE` 的 project／region、唯一 description 與 `ON_DEMAND/SUCCESSFUL`；preflight 的設定／secret-reference 存在性與 Job image 驗證**不能證明實際 DSN 就是被備份的 instance/DB**。須沿這些既有入口補上部署前可信身分讀回及拒絕條件：備份來源、migration DSN、API／worker／scheduler 實際連線與核准 baseline 相同，secret 固定版本且不得在查證後漂移；不公開值、不只比庫名。restore 驗證與失敗保全亦接回既有 rehearsal／validation owner。
- **migration owner 不可繞過**：腳本的 migration Job → [cloud_run_job_entrypoint.py::run_migration](../../../../product_ops/deployment/cloud_run_job_entrypoint.py) → [ops.py::build_migration_run](../../../../apps/cli/oday_cli/ops.py)（Alembic upgrade 加 assisted-intake upgrade）→ [infra/db/migrations/env.py::database_url / version_table_for](../../../../infra/db/migrations/env.py)。保留 foreign history 不動，以及 mixed／untracked application schema 的拒絕，不 stamp、改名或刪 ledger；`_verify_runtime_schema` 的 bootstrap 也可能寫入，不能把 validation 當純讀。工程 PR 至少沿 [既有 lineage 回歸](../../../../tests/release/test_first_release_staging_production.py) 覆蓋 second-first-release、壞歷史、錯 DB／備份、過期／競態、失敗後原紀錄不變；本次不改工具、不跑 runtime 測試。

### 6.3 未來另案的停止點（接回原 §8，不是新狀態機）

| 原流程接點 | 未來要交付的證明／停止條件 |
| --- | --- |
| §8.1 前，尚未寫入 | Release owner 與 DB／其他 workload owners 確認舊 DB 的所有 consumers、其他 databases/schema 物件、業務資料／tenant、排程及保留義務；不可由 0 tables 或抽樣連線=0 推論無人使用。建立舊／擬新 target 對照：project、region、instance 完整身分／建立資訊、DB、schema revision／checksums、secret reference/version、runtime principal、tenant/bucket/job/trigger identities、UTC 及證據有效期限。未識別 consumer、不可保全資料或未取得 target 使用許可即停；舊 DB 不做 DDL、刪除或原地 restore，其他工作負載不改連線；即使只備份或同 instance 新增 DB，也可能有 I/O、儲存、連線及 quota 壓力，須先由共用 instance/workload owners 核准負載上限，不能稱零影響。 |
| 隔離付費 rehearsal，尚不進 staging/prod | 工程審查通過且另獲資源／資料處理授權後，才可分別驗證舊狀態保全所需的備份及新 baseline 的 backup → **另一隔離 target** restore（各自綁 source/target；不得覆寫舊庫），以管理面 operation/source/target 身分配合還原端實際 SQL 核對 `current_database()`、UTC、catalog／migration revision、預先核准的測試資料與完整性摘要；查詢須有起訖、限時、原 SQL/輸出雜湊及成功 exit。禁止業務資料外洩。`DONE/RUNNABLE`、空 counts、未執行 SQL 或只有應用 smoke 都不算 restore 成功（§1 的 11/27 假陽性不可沿用）。[staging_lifecycle.py](../../../../product_ops/deployment/staging_lifecycle.py) 現有 `backup_restore_drill` 是同 release DB 的 clean export/import，不等於這個獨立 target 的 SQL 比對；須在同 owner 另審整合，不能照搬到舊 production DB。失敗保留鑑識證據並 HOLD，不自動重試／晉級。 |
| §8.1 admission → §8.2 capture／backup／migration 前 | Supervisor 協調原 production concurrency（`cancel-in-progress=false`）及 staging 跨環境／手動 SQL writers；workflow lock 不涵蓋 DBA，須另確認排他變更窗與可停止的 owner。以 generation/version、UTC 重新核對 lineage、完整 inventory、baseline、secret/DSN/backup 身分，於每個寫入停止點再讀；過期、漂移、不可讀、衝突皆停。工程審查須先訂新證據 TTL／最長變更窗；現行 absence 的 600 秒只適用該 probe，不能當 DB/history 證據有效期。仍走唯一 Runtime Release、新 sealed manifest、分別的新 staging／production lease + environment review，絕不還原舊 lease。 |
| §8.2 migration → §8.3 switch → watch | 先由既有 `bluegreen_release.py capture-state` 保存真實 traffic／scheduler 身分，再完成**正確 DSN 所在 instance**的 backup；成功備份不等於已可還原。核准的 baseline/manifest/image/principal/tenant/DB/secret version 需在 migration 後、0% smoke、切流後及 watch 再比對，API/Web 依 [core-ops §2](../../../runbooks/core-ops.md#2-驗證-release-identity) 讀 release identity，Jobs／triggers 另讀 image/target/state。0% 不隔離 DB writes。若無 serving blue，不允許 snapshot rollback 假稱可還原；須先審清 candidate 保全／停止策略，否則不得進寫入。migration、bootstrap、one-shot 與新業務寫入不是 traffic 回切能撤銷；寫入後故障立刻停下一階段、由授權 Ops 暫停候選 writers／排程並保留新舊資料，另決定修復／對帳，不執行 down migration 或 restore 覆寫舊 DB。 |

Human/Ops 是事故停止／恢復決策 owner；release/on-call、DB 與受影響 workload owner 任一發現身分不符、資料風險或競態均可要求立即 HOLD／中止下一步；實際停 job／撤權／切流仍僅由該次具名、已授權 Ops 身分執行，worker 不自行擴權。方向／預算提案可撤回，尚未承接業務寫入的隔離資源可在另准清理後撤除；備份與切流可補償不代表已寫入資料可逆，舊 secret 指回去也不是資料回滾。中止不自動重開；現有 SLO/watch 與 §8.4 真實 blue rollback 照原規則，首次 release 已 commit 的下線僅在適用時走 core-ops §6。無法在第一筆不可逆寫入前證明保全與可停止性，**硬性 no-go**。

### 6.4 資源、費用、時限與授權分開

- **本文件／方向核准**：零新增雲端資源；不代表工程、付費演練、staging 或 production 已准。建議方向核准後 2 個工作日內交工程 scope、owner、預算上限與成功／停止驗收，逾期回 Human/Ops 重定時程，不自動 dispatch。
- **工程**：需另派有 scope 的任務與獨立 PR 審查；通過也只表示程式可候選，不准建立 baseline、改 secret 或跑 rehearsal。無法在既有 owners 完成上述綁定／負向驗證則維持 A。
- **付費隔離演練**：另由 Human/Ops 核准 billing/quota、資料範圍、具名操作人及費用上限。可能需新 baseline 用的隔離 DB（若共享 instance 無法保證隔離則獨立 instance）、另一 restore target、受限 bucket/backup storage、短期身份／secret 版本及 one-shot Job；不是本次資源申請。成本由 instance tier/運行時數、storage/I/O、backup/retention、Job 時間、logs/egress 決定，未估價。提議單次操作窗 ≤4 小時、臨時資源 TTL ≤24 小時（非成功保證；非既有 gate），需事前算入 SQL restore 時間；超窗即停，延長須人類重核成本／身分／新鮮度。僅清理該次已核准的臨時資源，保全證據後另授權執行；絕不把 TTL 套在舊 DB／staging／release 證據上。未來正式 baseline 若採用則另估常駐費用。
- **staging**：需工程及隔離驗證證據均通過，Human/Ops 另准 exact SHA + manifest digest、Supervisor 新 lease 與 environment review，沿既有 lifecycle create/verify/hold；舊 staging 不動。staging 成功不是 production GO。
- **production**：需再獨立核准同一 sealed artifact 的 target／資料承接／停機與不可逆風險、新 lease、environment required review 及當次操作窗，才回 [原 §8](../../../deployment/EPHEMERAL_STAGING_PRODUCTION_ROLLOUT_PLAN.md#8-production-blue-green-詳細步驟) capture → backup → deploy → live gate → 人工 watch／closeout。新 target 若仍未獲准切入，或任一上列條件不成立，維持 HOLD。

**請回覆 #1783：選 A 或 B（僅方向），指定 release／資料 owner、工程提案期限及是否允許提出隔離演練預算；不要回「GO」代替逐項授權。** 此提案走正常 worker finalize／獨立 review／merge queue；事故保持開啟，舊 release/DB/staging、原 receipts、consumed admission 與 production 不變。
