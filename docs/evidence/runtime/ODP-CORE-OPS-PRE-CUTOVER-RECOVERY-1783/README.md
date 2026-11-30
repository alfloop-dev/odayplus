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
