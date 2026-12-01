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

## 7. B 已選定：工程範圍、驗收與隔離演練估價（只交提案）

`ODP-CORE-OPS-BASELINE-SCOPE-BUDGET-1783`；Pi，指定獨立 reviewer Codex2。依 [已收到的 B 決定（7282726334）](https://github.com/alfloop-dev/odayplus/issues/1783#issuecomment-7282726334)，**不用再選 B**；承接 §6 的保全與逐階授權邊界，不重述或啟用它。目標交付／獨立審查期限為 **2026-12-02 18:00 Asia/Taipei**，逾期仍 HOLD。2026-11-30 fetch 後核對 `origin/dev=7d80cea8e30151bf87603cc15b5575277821d0ba` 與下列實際 caller／實作／測試；只追加本節，沒有程式、workflow、policy、DB、lease、IAM 或環境變更，也沒有 runtime 測試、cloud API、登入／憑證、客戶資料、備份、clone 或付費操作。本節核准也只代表提案通過；#1783 不關閉，production HOLD，dev 修正不是 production 已部署。

### 7.1 最小工程包與先決依賴（全部尚未授權）

以下 owner 是**既有責任角色／待具名**，不是本提案已派工；Supervisor 應先核對責任持有人與互斥檔案。Release owner／DBA 不能代替未識別或未同意的其他 consumer/workload owners。原 DB、其他 databases/schema/consumers、舊 staging/release/receipts 與 consumed lease 均不動。

| 包／責任 owner | 既有入口 → 最小候選修改／交付 | 依賴與停工線 |
| --- | --- | --- |
| W0 契約及單一整合：release/admission owner；架構、Security 與產品 reviewer | [Runtime Release](../../../../.github/workflows/deploy-dev.yml) → `probe_release_target_absence.py::verify_manifest_recovery` → [admit_release / initial_release_admission_errors](../../../../delivery_toolchain/release/check_runtime_admission.py) → [validate_release_admission / initial_release_lineage_errors](../../../../delivery_toolchain/release/release_manifest.py) → [release_lease.py::admit_and_consume](../../../../delivery_toolchain/release/release_lease.py)。只在這些 owners 內定義事故原紀錄 + 正向新 baseline 來源／完整 target identity + exact candidate SHA/manifest/components + 允許動作、證據期限及停止保全的共同契約；schema 與授權語意需先獨立接受，才進實作。 | 原 §2 lineage（含 event SHA ≠ candidate SHA）及 consumed 紀錄不可改寫。新 baseline 不是 blue；現行沒有此復原語意。一般 second-first-release 仍拒絕；不以更換 DB/環境、同 manifest 換程式、假 rollback、通用 override 或第二 validator/workflow 過關。未知舊 DDL 歷史不能冒用 §8.5.1 的已排除 migration 前提；新語意未接受即停。 |
| W1 寫入前身分綁定：deployment integration owner + DBA/runtime owners | workflow 的 `Take pre-migration production Cloud SQL backup` → [deploy_cloud_run_waji.sh](../../../../product_ops/deployment/deploy_cloud_run_waji.sh) → [preflight_checks / job_secret_binding_checks](../../../../product_ops/deployment/validate_cloud_run_live_deployment.py)。在**備份之前**以受信管理面 instance 建立資訊／connection identity 配合真正連線身分，綁核准 project/region/instance/database、schema/revision、principal/tenant 與數字 secret version；備份 source/operation、migration 及 API/worker/scheduler（Web binding 亦核對）沿同一契約再讀。只能留 reference/identity/hash，不輸出 DSN 或 secret 值。 | 依 W0。現有 workflow 先備份、後進 deploy-script preflight，不能只把新檢查放在後者；`GCP_CLOUD_SQL_INSTANCE` attachment 與 backup SUCCESSFUL 不證明實際 DSN 同源。現行 preflight 主要查配置存在，`_usable_secret_version` 還接受 `latest`/alias，不是 immutable numeric binding。須拒絕漂移、重建同名 instance、過期／不可讀身分；不能靠庫名 `oday`、IP 或公開健康檢查單獨認定。 |
| W2 migration／不可逆寫入：migration owner + release/on-call；DBA 核准資料契約 | migration Job → [run_migration / _verify_runtime_schema](../../../../product_ops/deployment/cloud_run_job_entrypoint.py) → [build_migration_run](../../../../apps/cli/oday_cli/ops.py) → [env.py::database_url / version_table_for](../../../../infra/db/migrations/env.py)。守住 Alembic 實際配置優先序、assisted-intake upgrade 及 bootstrap 的所有有效連線；在第一筆寫入前驗證 W1 綁定，不讓第二個 URL/config 覆蓋通過檢查的目標。 | 依 W0/W1 與 §6.3 的 consumer/保全許可。保留 recognized legacy、foreign ledger；mixed、雙 application ledger、untracked schema 都拒絕，不 stamp/rename/drop。Alembic 成功後 assisted-intake 或 bootstrap 仍可能另寫入／失敗，不能宣稱整段可一次 rollback。寫入後失敗：禁止下一階段，由授權 Ops 停候選 writer/排程、保全兩端，再另審修復／對帳；不做 down migration 或覆寫舊 DB。 |
| W3 隔離 restore 證明：既有 staging/rehearsal owner + DBA；Ops 負責操作／保留 | [staging_lifecycle.py::make_live_rehearsal_executor / verify_ephemeral_staging](../../../../product_ops/deployment/staging_lifecycle.py) 的 `backup_restore_drill` 接回現有 validation/receipt owner。候選能力為合成 source A → backup → **不同隔離 target B** → B 的實際 SQL 比對；不另建 release/rehearsal 管線。保留 source/target/backup/operation、起訖 UTC、SQL/輸出 hash、exit、schema/revision、非空合成唯一標記／row count／checksum 與 manifest binding。 | 依 W0–2；付費執行另准。目前是同 release DB 的 `--clean --if-exists` export/import，不能當獨立 target restore。新驗收不照搬到 production 或舊 staging。合成成功只證明工具在該 fixture 上能用；**不證明舊資料已保全**。舊資料全範圍、相依 consumers、備份可還原／容量與合法處理許可，仍是承接業務前的獨立硬前提，未知即 HOLD。 |

**競態不能被一句 CAS 消掉：**現有 GCS lease transition 以該 lease object 的 `if_generation_match` 做 issued→consumed CAS，失敗不得 deploy；它不鎖整份 lineage、多個不同 lease、另一環境或手動 SQL writer。W0/W1 必須接回 Supervisor 現有協調與 production concurrency（`cancel-in-progress=false`），定義可證明的跨環境／DBA 排他變更窗、重新讀取 generation/version 與失效機制；無法排除 competing writer 就在寫入前拒絕，而不是新建一套 lock/state machine。新 DB evidence TTL／最長窗由工程審查明訂，不能沿用 absence 的 600 秒作 DB/history 保證。admission 後到 backup、migration/啟動、0% smoke、switch/watch 各接點再核對；0% 流量不是 DB write isolation。新增檢查不取代來源／租戶／授權／前後身分等必要信任邊界。

### 7.2 回歸矩陣（未執行；既有測試與待補案例分開）

下表是未來工程 PR 的選擇，不是本次通過清單。以真實 CLI/shell caller 及 mutation spy 驗證「拒絕後未進下一筆寫入」，不能只測新 helper。每筆 receipt 綁 exact head、原命令、exit/時長/selection；mock 不冒充 live 證據。實際 DB/還原只在另案核准的合成隔離演練執行。

| 選擇／既有測試接點 | 正向保留 | 必補負向／可判定結果 |
| --- | --- | --- |
| `tests/release/test_first_release_staging_production.py`：`test_a_first_release_is_admitted_and_the_lease_consumed`、`test_a_retry_of_the_same_first_production_release_is_admitted`、`test_every_refusal_leaves_the_production_lease_unspent`、`test_staging_reads_production_history_from_production_s_store` | 原合法首次發布、同 manifest + 新有效 lease 重試仍守 fresh readback；真實有 blue 的普通 release 不回退為首次發布。 | 其他 manifest consumed、未知／損壞 history、dev seal、stale/future/wrong environment/digest/target 仍拒絕。新 baseline 契約缺原紀錄、來源、target、consumer 授權任一項都拒絕；原紀錄逐位元不改、未准入 lease 不消耗。 |
| `tests/release/test_runtime_admission.py`：valid-lease、replay、expired、wrong-key/task/action、substituted-digest/transported-manifest 案例；同既有 lease owner 的 `tests/release/test_release_lease.py::test_gcs_state_store_uses_generation_cas`、`test_a_blocked_release_does_not_burn_the_lease` | 唯一 admission 的完整 CLI、簽章及 exact artifact handoff 正常。 | 保留既有 generation CAS/replay 回歸，另補同 lease competing consumers 至多一個 CAS 成功；不同 lease/跨環境 lineage 查完後改動亦不得繼續寫入。原 consumed 永不回 issued；簽章/期限/tenant/來源不符 fail closed。CAS race 不偽稱通過；待補跨資源競態案例，不宣稱原 CAS 已涵蓋。 |
| `tests/contract/test_runtime_release_workflow.py`：`test_the_promotion_runs_after_admission_and_before_any_production_mutation`；`tests/ops/test_cloud_run_live_deployment.py` preflight、jobs-secret、migration-compatibility；沿原 shell caller 補 spy | staging seal → admission → 同 digest promotion → capture → backup → migration → live gate 次序不變（新增 DB check 必須早於 backup）。 | **兩個 instance 都有 `oday`**、backup A/DSN B、migration config override、wrong principal/tenant、重建同名 instance、查完後換數字 version／alias 漂移、超時或不可讀 identity：backup/migration/startup 尚未發生即拒絕。部署後 runtime binding 漂移則停下一階段並 HOLD；不得洩漏 secret。 |
| `tests/ops/test_cloud_run_job_entrypoint.py`：`test_migration_receipt_propagates_failure`、`test_migration_receipt_requires_successful_runner`；沿此既有 migration caller 補 env.py 真正路徑覆蓋 | 空的新合成 baseline／recognized application legacy 可 upgrade；純 foreign ledger 原封保留，使用獨立 application ledger。 | mixed legacy、雙 ledger、untracked core schema、Alembic→assisted-intake→bootstrap 任一後段失敗／不可逆寫入，不進 services/worker/scheduler/switch，不用 traffic rollback 假稱資料已撤回；保全失敗前後資料及原 history。 |
| `tests/ops/test_ephemeral_staging_lifecycle.py`：`test_sql_rehearsal_uses_bare_verified_foundation_name`、`test_sql_rehearsal_refuses_without_the_release_database_user`、hold／exact-label cleanup | 已有同 DB drill 語意維持明確；擬新增 A/B 非空 fixture 的真正 schema/revision/marker/checksum 比對，正常失敗可 hold。 | DONE/RUNNABLE 但 **零 SQL、空 counts、查錯 A、非零 exit、超時、缺 hash、marker/checksum/revision 不符**均 fail；不得 publish pass/晉級。cleanup 名單含舊 DB、其他 release/active sibling 或未核准 retention 就拒絕；保留鑑識，不因 TTL 自動取得刪除權。 |

### 7.3 公開價格獨立核算與單次新增雲端 envelope（已授權 USD 0）

**價格證據。** 2026-11-30 15:22Z 僅以無認證 HTTP GET 讀 [官方 Cloud SQL pricing](https://cloud.google.com/sql/pricing#mysql-and-postgresql-pricing) 的 MySQL/PostgreSQL → Enterprise **General Purpose** → Taiwan (`asia-east1`) on-demand hourly 及 Storage 區域資料；不是只抄初稿或預設 Iowa 畫面。頁面內 Taiwan 對應表確認 CPU **0.0413 USD/vCPU·h**、RAM **0.007 USD/GiB·h**、非 HA PD_SSD **0.000232877 USD/GiB·h**、Backups (used) **0.000109589 USD/GiB·h**。原 HTML SHA256：`fdb88aa585f37a134cdef7061aaf04d7d5a70d7e3ef75a232dcc703a0378d08e`（公開頁會變，未來開跑須重核當時 SKU/幣別，不是鎖價）。不用 CUD、free credit 或既有折扣抵銷風險；不是 N4/Hyperdisk、Enterprise Plus、HA 或 replica 的報價。

**與既有 DR 的差別。** git 內 [dr-src-describe.json](../ODP-PRODUCTION-ADMISSION-9DE70F949-001/production-dr-drill/dr-src-describe.json) 是 11/27 保存的設定，**不是今日 inventory**：PostgreSQL 16、Enterprise `db-custom-4-15360`（4 vCPU/15360 MiB = 15 GiB）、100 GiB PD_SSD、**REGIONAL HA**、deletion protection、autoresize=true/limit=0、PITR 7 日及 automated backups **30 個**（不是 30 日）。本估價只借 CPU/RAM/SSD 尺度，不繼承 HA、無限成長或備份政策；擬用兩台全新、隔離、synthetic-only 的 **ZONAL** A/B，無 HA/replica/跨區、無舊資料 restore、無常駐 baseline。若必須用原 regional/CMEK/VPC 等完整配置或另建底層網路，這份估價即不適用，先重估，不動原設定來湊價。

| 計費量（USD；各列未先四捨五入） | 兩台各 4h 預期 | 兩台各 24h 壓力情境 |
| --- | ---: | ---: |
| CPU：2 × 4 vCPU × 時數 × 0.0413 | 1.321600 | 7.929600 |
| RAM：2 × 15 GiB × 時數 × 0.007 | 0.840000 | 5.040000 |
| SSD：2 × 100 GiB **配置容量** × 時數 × 0.000232877 | 0.186302 | 1.117810 |
| instance/SSD 小計（每台 0.2934877/h；兩台 0.5869754/h） | **2.347902** | **14.087410** |
| 備份保留例：合計最多 200 GiB **已用總量** × **退役後 168h** × 0.000109589 | 3.682190 | 3.682190 |
| 保守加計退役前備份已用量：200 GiB × 4h／24h × 同單價 | 0.087671 | 0.526027 |
| bucket/Job/log/I/O/egress/secret/KMS 等附帶費 **暫列 reserve**（不是核實單價或免費保證） | 5.000000 | 5.000000 |
| 稅前規劃值 | **11.12** | **23.30** |

與 [留言初稿](https://github.com/alfloop-dev/odayplus/issues/1783#issuecomment-7282726334) 的 11.03/22.77 差額只在保留時計：初稿 200 GiB×168h 若當**總**時數，4h/24h 退役後只剩 164h/144h；本提案保守讓**退役後再留滿七天**，另加運行窗內費用。不把 100 GiB 配置容量當備份實際用量；200 GiB 是所有計費 backup copies 合計的情境上界，不是每個 backup 各得 200。超量、更多 copy/WAL/retained/final backup 或更長保留都須另外計入。小 fixture 不代表 SSD 免費／可無限縮小：本案按每台 100 GiB 算，執行前核對該 tier 最低配置及 restore 所需磁碟下限；若較大來源／restore floor 超過 100 GiB，不得沿用。單純 stop instance 也不會消掉配置儲存費；本表 24h 是完成**已另准的退役**情境，不是 TTL 到就停止計費的保證。

**建議保留單次 USD 30（未授權），但只是有條件的全生命週期支出限額。** 範圍為這一次 A/B 合成隔離 run 從建立到運算/磁碟退役、backup/bucket/log/soft-delete 等尾端保存及清理的新增費用，含稅／幣別與誤差；不含工程人力、舊 DB 保全/資料移轉、既有環境、正式 baseline 常駐、staging/production。壓力值 23.295627 尚餘 **6.70**；若僅作 **5% 稅假設**則約 24.46，剩 5.54，不表示稅率已核實或緩衝可任意消費。Billing owner 須確認實際稅／結算幣別與其他費率，不能把估算說成帳單上限。

**開跑前成本／停止控制（未建置、未授權）：**

1. Billing/Ops 先接受逐資源 allowlist（僅 A/B）、具名 operator/cleanup owner、quota／最大台數=2、4 vCPU/15 GiB/100 GiB、最長 billed 時數=24h（含 provision/restore/失敗等待），合成 fixture byte/row 上限與禁自動 retry/replica/HA/跨區。新資源需有限 storage growth 或明確固定容量；不能複製舊 `limit=0`。quota 是資源護欄，不是金額 cap；任何所需網路/Job/備份 SKU 未能核價入 reserve 就 no-start。
2. 事先取得**只針對此次隔離資源**的退役／尾端清理許可與精確 UTC 計畫，涵蓋 deletion protection、final backup、automated/on-demand/retained backups、PITR/WAL、bucket soft-delete/versioning/retention lock、logs/evidence 保留。參照官方 [instance settings](https://docs.cloud.google.com/sql/docs/postgres/instance-settings)、[backups](https://docs.cloud.google.com/sql/docs/postgres/backup-recovery/backups)、[delete instance](https://docs.cloud.google.com/sql/docs/postgres/delete-instance)：final backup 若啟用而未指定 retention，預設可留 **30 日**；on-demand 不隨 automated count 自動到期。200 GiB 若另留 720h，單備份就是 **15.78**，足以打破本 envelope。既有 org/retention policy 不准關閉就按強制保留重估，不為湊 USD 30 改 policy；刪 instance 不等於所有尾費已清零。
3. 計時從第一個計費資源建立開始；擬在 2h/4h、每次新增操作及退役前由 operator 記錄用量與「已耗 + 尚在執行操作 + 最壞清理延誤 + 全尾端保留 + 稅」。4h 未完成即停下一個付費步驟、回 Human/Ops；不得默許繼續到 24h。預估總額達 **USD 25** 就停新增動作並要求決策，預留至 30 的差額只供已准安全停止／保留；若創建前最壞曝險不能限制在 30，或 cleanup 不可及時執行／成本不可知，**不啟動**。停止 work 不會自動停止既有資源費用；失敗時保全證據，由已授權 owner 精確停 writers/退役，若安全保留義務會超額則回報並另批，不為守預算擅刪資料。
4. 24h TTL 與 GCP Budget notice 都只提供計畫／告警，**不是 enforced spending cap、kill switch 或刪除授權**，帳務亦可能延遲。尾端七日需具名 owner 追至允許清理與計費 readback 完成；新增備份不得無人持有。舊 DB、舊 staging、事故證據及其他 workloads 絕不因本 run 超額或到期而清理。

**工程人力另估，不塞進 USD 30。** 身分可信來源、跨 writer 可停止性與新 lineage 語意仍未被實作證明，不能負責任給 W0–3 總工時上限或承諾四小時完成 restore。建議若另准工程啟動，先限 **1 位整合工程師 × 8 人時**做 W0 契約／可行性 timebox；這是投入上限、不是完成保證。到點交可行接口、硬缺口與 W1–3 分件工時供重估，未鎖定即停，不自動續工；獨立架構/產品/Security/DBA review、等 owner/授權的日曆時間及實際操作另列，均不假設免費或已可排程。本次 12/02 期限只約束提案交審。

### 7.4 回 #1783 的單一步驟下一決策

> B 的提案／估價已交付待 Codex2 依正式 PR 的 **exact head** 獨立審查；不是工程或花費批准。審查通過後，請 Human/Ops **只裁決是否另准上述工程 scope 的分段啟動（先 W0、8 人時，指定 integration／release／DB 與受影響 workload owners；未完成即停下重估）**。這只允許受限的離線工程與另審的本機 mock 回歸，不准讀舊 DB、用正式 credentials、建資源／改 secret/IAM/lease、付費 rehearsal 或部署；W1–3 的後續派工仍待 W0 接口／工時及獨立工程審查。演練 USD 30、資料保全、staging、production 與 cleanup 各待 §6 的獨立授權，不自動 dispatch。未批准或任何信任邊界不明，繼續 HOLD；#1783 保持開啟。

交付方式：只以本索引 task branch commit → `task_finalize.sh` 遠端 PR／原子 review submission → Codex2 exact-head review → merge queue；本文不冒稱 reviewer 已核准。本次唯一宣告驗證為 `git diff --check origin/dev...HEAD`，實際 head/命令/exit/時長收據由既有 task verification 工具記錄；上表 runtime/DB 測試均未跑。

## 8. W0 離線交付：history refusal 可修；復原契約 NOT READY

`ODP-CORE-OPS-RECOVERY-W0-1783`；Pi，指定獨立 reviewer Codex2。依 [W0 工程授權（7283073186）](https://github.com/alfloop-dev/odayplus/issues/1783#issuecomment-7283073186)，限單一整合工程師、最多 8 人時、離線程式／合成 mock；本節不是 W1–3、付費演練或部署授權。核對來源快取及 fetch 後 `origin/dev=88b9374237c0dc299ab7900c922242158d8e71bb` 的實際 callers／實作／相關測試。**裁決：防禦修補可交獨立工程審查；未知 DDL 歷史的新基準復原 NOT READY，production HOLD。** 沒有新 admission mode、schema、validator、workflow activation、fallback 或 lock；不關閉 #1783，也不以本機通過宣稱 production GO。

### 8.1 本次真正改動及其保證上限

既有唯一鏈：`Runtime Release` admission 的 absence probe → `check_runtime_admission.py::main / admit_release / initial_release_admission_errors` → `LeaseStateStore.list_records` → `release_manifest.py::initial_release_lineage_errors`；任何 history `LeaseStateError` 都先進 `extra_errors`，由 `release_lease.py::admit_and_consume` 回拒絕 receipt，不進 consume。production 讀自己的 store；staging 透過 `--lineage-state-uri` 讀 production store，仍拒絕同 store／錯環境。新 baseline 不能繞過其他 manifest 已 consumed 的拒絕。

基準的 directory 與 GCS `list_records` 都會略過 `get()` 回傳的 `None`，把**已列舉、但內容不可取得**的 record 從歷史抹掉。directory 的 `is_file()` 還會把列舉後的消失當成 False。現在 eligible 名稱的 metadata 遺失／不可讀，或讀回 None，都回 `LeaseStateError`，不交 partial list；GCS listing/read 失敗只回不完整歷史的固定說明，不把 provider exception／payload 搬進公開 receipt。直接查真正不存在的 key 仍可回 None；空列舉、可讀完整 records、非 record 名稱／副檔名／子目錄及真正非一般檔案的 filter 保留；原損壞 JSON/UTF-8/object 拒絕不變。沒有 retry、資料遷移或第二 store。

**generation 的精確去向（不是 fencing）：**GCS `list_blobs` 的 blob metadata（包括 generation）未被 `list_records` 保留或綁定；它只取 name，再呼叫 `get`。`_read` 重新 `reload()` 取得 generation，並以 `download_as_text(if_generation_match=generation)` 綁這次讀取；回傳 `(record, generation)`，但 public `get` 只回 record，public `list_records` 也只有 records。`_transition` 則自己重讀 tuple，以同一 object 的 generation 做 CAS upload；directory transition 用該檔案 `flock`。**本次只堵住「觀察到卻讀不到仍當完整」；不證明 enumeration-time version 未被替換、跨物件一致 snapshot、列舉前已刪除的歷史、或讀完後沒有新 record。** per-object CAS 只防同一 lease 重複消耗，不排除不同 lease；workflow production concurrency 只序列化其 group，非跨環境／所有 workflow／手動 SQL／DBA fence。不得以這個修補宣稱已解決多 writer 排他性。

### 8.2 可接回既有 owners 的最小信任介面（待接受，非新增 manifest schema）

下表是 W0 可行性要求與缺口，不是已簽發證據。任何未發行的 reference／owner 均明列缺，不以自簽 JSON、credential 存在或 task 指派補權威。未來每份受審證據都需 issuer/核准 owner、不可變 reference + version/hash、UTC 起訖、有效期限／撤回規則，並綁事故、允許動作、exact **candidate SHA（非 event SHA）+ manifest digest + 每個 component/migration digest + environment**；不在本 PR 擴充正向 admission。

| 要證明的主張／既有驗證點 | 權威／發行 owner；durable reference/version 與必要綁定 | 到期、再讀及硬停止 |
| --- | --- | --- |
| 原事故 lineage 未改寫；sole admission reader + manifest validator | Supervisor/release owner：§2 的原 manifest/artifact/run-attempt 與 consumed lease `lease-547a2a9ef047662299e27dd32fb45c8d`，原 candidate `9de70f949915706d1bad1bc25c24b681eeb902e9`、manifest `sha256:964d00090d8516b30d6329dcc5e0550cbab0342f9d32567b651003aa12ef0ccd`、component digests、task/release/env 與原 project/region；store URI/object generation 及公開 artifacts 必須獨立對上。現有 public history API **不輸出 generation**，不能冒稱已有 version-bound whole-history receipt。 | 每次 admission 重讀，任何枚舉／內容不可讀或無法分類就拒絕；W0 測試只證此點。未來若需跨物件 read-set 證明，須由原 owner 另審介面，不加旁路；舊 consumed 永不回 issued。 |
| 新 baseline 有正向建立來源，不是舊空庫洗白；部署前 preflight 接點 | **缺 DBA/資料 owner 發行的來源證明**：管理面 project number/ID、region、完整 instance connection/resource identity、建立／重建不可混淆的版本或 operation reference、database、schema/revision/checksum、來源/建立 operation hash，以及 tenant/data-owner/consumer 核准範圍。擬新 target 尚未被可信綁定；不把舊 `odayplus-prod-20260826:asia-east1:oday-prod-foundation-sql / oday` 指派成已准新 baseline。 | DBA/Security 必須先接受具體可信來源及重建偵測方法、有效窗；沒有被接受的 issuer、immutable ref 或 target 任一項即 HOLD，不嘗試建庫求證。 |
| credential pin 對上**真正有效連線**；workflow backup 前 preflight → deploy-script preflight → migration/API/worker/scheduler | Secret/IAM owner 提供 secret project/resource + **numeric version**、runtime service account；DBA 與資料 owner 另證 provider instance identity ↔ 實際 session database/SQL principal/授權 role ↔ tenant/data-owner scope，連到同一 approved target、SHA/digests。**尚缺被架構/Security 接受的 management-to-session identity bridge 與發行 owner**；不能憑 `current_database()`、IP、Cloud SQL attachment 或 secret payload/DSN 字串自建真相。Web 的 reference 亦須一致；不得發布 secret/DSN 值。 | #1790 **已合併**：基準 `preflight_checks` 已強制 production database `<secret>:<canonical positive int64 version>`，workflow 也在 capture/backup 前跑 preflight；§7 的「只在 backup 後／仍允許 alias」不再適用這個 production config check。通用 `_usable_secret_version`/Job binding proof 仍接受可解析 alias，且只證 reference。pin 不證 secret 的 DB、權限或每個 runtime 的 effective connection；W1 必須在 backup **之前**拒絕不符，並在每個 writer 啟動前重讀／比對。 |
| 觀察後直到寫入／watch 排除其他 writers；原 Supervisor coordination/concurrency 接點 | **缺具名 DBA、release、所有受影響 workload/data owners 的可執行排他權威**：完整 consumers/writers/DBs/schema/tenant inventory、principal/角色與手動 SQL/排程路徑、既有協調的 durable window/版本/撤回證據及可停止操作者，綁同 target 與 release。release owner 不得代未識別 consumers 承諾。 | 沒有證據 issuer、跨 writer enforcement 與失效通知就 HOLD；不是加一個 boolean「no conflict」。新 DB/history TTL 和最長窗尚未獲審，不借用 absence 的 600 秒；查證後至 backup、migration/bootstrap、runtime 啟動、smoke/switch/watch 再核對；過期、writer 出現或失去排他權即停下一階段。 |
| 第一筆寫入前舊 DB 可保全且可安全停止；backup-before-migration + 既有 rehearsal owner | DBA/資料與 retention owners：舊 target/所有 consumers 的保存責任、核准 source/backup ID/operation/version、另一隔離 restore target 與其 schema/revision/非空 synthetic marker/checksum/SQL-output hash/exit receipts；新舊 target 分別綁 project/instance/database/principal/tenant/data-owner、SHA/digests。workflow 現有 backup receipt 綁 SHA/digest、configured instance、唯一 description、ON_DEMAND/SUCCESSFUL，**未證實它就是 effective DSN 的 source，也未證明還原內容**。 | 無資料範圍許可或舊狀態保全證明即 HOLD。`staging_lifecycle.py::backup_restore_drill` 現行同 release database clean export/import，不可當獨立 B restore 或搬到舊 production；W3 另審。寫入後故障由已授權 Ops 停候選 writers/排程並保全兩端，禁止 down migration／restore 覆寫舊庫。 |
| 同一 runnable artifact 與允許動作；probe → manifest validator → 唯一 admission → migration owner | build/staging/release/Supervisor 各既有 owner：sealed manifest digest、候選 SHA/每個 image/migration digest、environment-bound receipt、Ed25519 lease 的 task/release/action/expiry。probe 只查其五個 Cloud Run targets，**不發行 DB identity／DDL history／consumer 授權**。`run_migration` → `build_migration_run` → `env.py` 的 `sqlalchemy.url` 優先於 env；assisted-intake upgrade 與 `_verify_runtime_schema(bootstrap=True)` 另可能寫入，W2 要逐一綁定，不能只驗一個 env URL。 | 原 absence 600 秒、signature/expiry、stage/source/digest/lineage、CAS 都保留。同 manifest retry 仍需 fresh evidence/新 lease，不能注入新 source。新復原語意、DB evidence expiry 或授權未經架構/Security/產品獨立接受即停；沒有真 blue 不製造 rollback。 |

**結論不是「只差一個欄位」：**現有介面足以承接受限的拒絕，但沒有已受信的 DB identity issuer、target-to-session 綁定、完整 consumer/資料保全許可或 DBA 多 writer 排他性。W0 無權補這些事實，故不能安全支持新基準正向復原契約；缺任一項均維持 HOLD，不能用風險接受留言、successful preflight 或測試來取代。

### 8.3 W1–3 的可派前提與投入停止點

W0 在此停止；W1–3 本次投入 **0**，無後續自動 dispatch 或支出。單一整合 owner 持有共同介面與 routing，Supervisor 先核對檔案責任；不要再派平行 matcher/validator/store。以下只可作**另准離線工程的估工 timebox**，不是完成保證、日曆承諾或執行授權；獨立 reviewers/DBA/Ops/產品的時間另列，尚未排定。

| 後續包 | 先交什麼才可派；既有接回入口 | 可辯護的 bounded staffing／停工線 |
| --- | --- | --- |
| W1 | 架構/Security 接受上述 identity bridge，DBA/Secret/資料 owners 具名發行 target、principal/tenant、consumers 與排他窗證明；integration owner 沿 workflow **既有 backup 前 preflight** 及 `preflight_checks / job_secret_binding_checks` 整合負向拒絕。不得重做 #1790 pin。 | 目前 **不能負責任估完整實作工時**：來源／排他 authority 未定。可另准 1 位 deployment integration engineer × **4–8 人時**做已選介面的 offline spike + mock（錯 DB/同名重建/錯 principal/漂移/過期），到點回報；未有被接受的 issuer 不開工、不延長。 |
| W2 | 依 W1 介面固定與 DBA 資料／停止契約；同一 integration owner 序列接 `run_migration`、CLI `build_migration_run`、`env.py`，涵蓋 Alembic config override、assisted-intake、bootstrap 及 API/Jobs writer 前核對。 | 若前提齊備，可另估 **1 位 migration engineer × 8–16 人時**做離線實作/回歸；1 位 integration owner 兼任，不同時改 shared files。無法阻止第一筆錯誤連線寫入即停；不把跨步驟失敗說成整體 transaction rollback。 |
| W3 | W1/W2 工程獨立審查及 retention/data owners 接受 A/B source/target/SQL proof/清理界限；接現有 `make_live_rehearsal_executor / backup_restore_drill`，不是另建 restore 管線。 | 可另估 **1 位 rehearsal engineer × 8–16 人時**僅做 synthetic offline executor/receipt/拒絕案例，實際 restore 時間及雲端操作不在內；SQL 沒執行、counts 空、checksum/revision/target 不符不得報 pass。來源或 retention 未接受則不派；§7 的 USD 30 仍未授權。 |

### 8.4 回歸與交付證據邊界

本 PR 的測試走既有 `admission_main`，使用 tmp directory／內存 mocked GCS，無 live service／ADC／客戶資料。新案例涵蓋 directory 列舉後 metadata missing/permission、get missing、read denied；GCS reload/download NotFound、generation precondition conflict、read/list denied；production 同 store 與 staging→production 跨 store 均須回正常拒絕 receipt、candidate 仍 issued/consumed_at=None、原 synthetic consumed bytes/generation 不變，不能回 partial readable neighbours。亦保留 empty/complete/filter/direct missing-key、同 manifest retry、其他 manifest consumed 拒絕、freshness、stage/source/immutable binding 及 per-object CAS 回歸。原「get 回 null 後可略過」mutation expectation 改為正常拒絕：本次 list 防禦不再容許該舊漏洞假設，未新增攻擊演示。

驗證 selection 僅 task 宣告的兩條：`git diff --check origin/dev...HEAD`；`env UV_PYTHON=3.12 uv run --frozen pytest -q tests/release/test_first_release_staging_production.py tests/release/test_release_lease.py`。以既有 `task_verification.py` 產生 exact head、原命令、exit、duration、selection 收據，隨正式 PR 提交給 Codex2；本節不以預期 count、mock 或 dev CI 冒稱 live 證據。工程時數、實測結果、PR/merge 狀態回報 #1783；送審不等於已核准或已合併，#1783 保持開啟。舊 release/DB/staging、原 receipts 及 consumed lease 均不動。
