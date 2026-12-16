# 本批廢碼清理的獨立本地靜態審閱

審閱日期：2026-12-15（Asia/Taipei）。審閱者：`/root/data_tasks`，未撰寫或修改本次被審查的前後端程式。此文件是本地程式審閱結果，**不是 GitHub 指定 reviewer 的批准，也不是 canonical task-review-gate**；未向 GitHub 提交 review 或 status。

## 結論

**未發現本批刪除造成的具體回歸、現行權限邊界移除或仍有 production consumer 卻遭刪除的情況。** 在本次讀取的完整 repo 與下列驗證範圍內，10 個前端實作檔及 3 個後端私有 helper 可列為已確認沒有現行執行入口的清理。

刪除 `FeatureFlagGuard`、`DataSourceBadge`、`intakeFreshness` 只移除從未接到產品的實作，**不能將對應的 feature-flag UI 投影、資料來源顯示或 freshness 業務需求宣稱已完成**。特別是固定 24 小時 freshness helper 並沒有已證明等價的新實作；未完成的產品需求需保留在工作卡。

本批的必要回歸與型別檢查已有交付；無需為這批確定未被載入的程式另造鏡像測試。正式 CI 與 GitHub 審查仍由原流程處理。

## 1. 審閱版本與精確範圍

- Repo：`/workspace/scratch/f8a25c82770d/odayplus`。
- Base：`33a04ad810d378e46829439f298e2305e70a0de0`。
- 審閱範圍：`apps/web/` 的本次 diff，以及 `modules/heatzone/application/absorption_inputs.py`、`modules/opsboard/application/network_scoring.py`、`modules/site_economics/domain/format_conversion.py`、`tests/domain/test_canonical_measurement_nullable.py`。
- 該範圍共 18 個改動檔案，7 行新增、1,781 行刪除；11 個實體檔刪除，其中 10 個是前端實作、1 個是只測已刪元件的自測檔。另清掉 3 個後端 helper、失效 re-export 與未使用 helper 的自測片段。
- 本輪最後讀回之 binary diff 為 68,872 bytes，SHA-256：`d1ad2208bc596932040be5ed6c0739a83bbf6a3858a86373e7cc63c54f3abf90`。
- 產生指令等價於：`git diff --binary 33a04ad810d378e46829439f298e2305e70a0de0 -- apps/web modules/heatzone/application/absorption_inputs.py modules/opsboard/application/network_scoring.py modules/site_economics/domain/format_conversion.py tests/domain/test_canonical_measurement_nullable.py`。後續若此範圍內容改變，本審閱不自動適用於新 diff。

## 2. 獨立查證方法

1. 讀取每項刪除 diff、基準檔案的 imports/exports、現行替代 owner、相關測試與 package/build/deploy 宣告；沒有僅靠檔名判斷 dead code。
2. 用 TypeScript AST 獨立解析 518 個剩餘 tracked JS/TS 檔（不含 third-party public worker bundle），檢查 import、export、literal `import()`、`require()`，並解析相對路徑。對全部被刪除檔與兩個受影響 barrel **沒有 inbound module reference**；沒有 nonliteral import/require。
3. 另以全 repo tracked code/config 的 symbol/path 搜尋交叉檢查。`getOperatorRole` 同名符號仍存在，但其 consumers 明確 import `navigation.tsx`，不是被刪的 `policy.ts`；不能把「舊 module 無 consumer」寫成「同名符號在全庫不存在」。
4. 查過 `apps/web/package.json`、root `package.json`、`apps/web/tsconfig.json`、`apps/web/next.config.mjs`、`infra/docker/web.Dockerfile`。Web 為 private workspace，沒有把這些檔案宣告為外部 package export；普通 components/features 檔名不是 Next 自動路由。沒有發現 glob/require-context 掃描將這些檔案註冊為 runtime 入口。
5. 查過 Python `__all__`、`pyproject.toml` 與基準版本全 repo symbol references。三個被刪 helper 都是非公開私有函式，沒有 CLI／plugin／動態 registry 宣告。Repo 明確以 scripts/services 執行、未設定 distributable wheel build；本次未更動公開 API 或 entry point。
6. 最後執行 `git diff --check`，exit 0；再讀回同一 diff SHA，確定審閱時前端擴充刪除已包含在範圍。

## 3. 各項審閱結果

| 刪除／改動 | 審閱結果與證據 | 現用邊界是否保留 |
| --- | --- | --- |
| `apps/web/features/operator/adapters.ts` | `createInMemoryOperatorAdapter`、`createSessionOperatorAdapter`、`fixtureOperatorAdapter` 沒有現行 consumer；原先僅舊 barrel re-export | OperatorConsole 的正常 session/bootstrap/API 狀態未改；營業資料先模擬的正式 DB/API 流程未被移除 |
| `apps/web/features/operator/state.ts` | 原 reducer、transition map、state clone 只由同批已刪 adapter/barrel 引用；沒有 current runtime/test importer | 原 workspace command、後端狀態機與持久化 owner 保留，沒有刪除任何現行 transition guard |
| `apps/web/features/operator/policy.ts` | fixture 角色政策與 action/workspace helpers 無現行 module consumer；同名 `getOperatorRole` 的有效 consumers 來自 `navigation.tsx` | 現行 navigation 與後端 role/action/resource permission 檢查未變 |
| `ClientApprovalForm.tsx`、`ClientCreateCaseButton.tsx` | 無 production/test importer、route 或註冊；只有歷史證據 Markdown 提到檔名 | 現用 `/w/dealroom/cases` 與 detail page 仍接 `AVMDealRoomWorkspace`／`avmDealRoomClient`；現用批准／建立 API 未刪 |
| `ClientRetryButton.tsx`、`OfflineIndicator.tsx` | 無 inbound reference、非路由／build entry point | 現用 error reset、各工作區 refresh 與資料不可用狀態未改；沒有刪掉實際掛載的離線或重試功能 |
| `src/lib/feature-flags/FeatureFlagGuard.tsx` | 元件未掛到任何頁面，也沒有自動註冊；它只是呼叫原 `featureFlagsAdapter` 的孤立 consumer | 原 adapter、治理 UI、API/worker feature-flag checks 未改；移除它不會把原先被保護的頁面放行。未完成的 UI 政策投影仍須工作卡驗收 |
| `src/components/DataSourceBadge.tsx` 與自測 | 唯一 importer 是自己的 26 行元件測試；沒有產品頁面／layout使用它 | 沒有刪除現用 shell/operator 來源或 unavailable 判定。刪掉自測並未放寬現有 API 資料 gate 的 assertions |
| `network/intake/intakeFreshness.ts`、intake barrel export、自測片段 | 唯一引用是孤立 barrel 和 `IntakeProcessingDetail.test.tsx` 內一個直接呼叫 helper 的 test（兩個 assertions）；真正 UI 沒有呼叫 | 未刪任何服務端 source/version/time 驗證。固定24h的未接線規則不再保留；真 freshness 指標/提示尚未完成，必須另列缺口 |
| `features/operator/index.ts` 與 intake `index.ts` | 只刪指向退役實作的 exports，其他 exports 未變；兩個 barrel 本身也無現行 inbound module reference | 不改 Next route、package exports 或 current import 指向 |
| `absorption_inputs.py:_retain_complete_store_windows` | 基準 tree 只有函式定義，沒有 caller；目前正式 `assemble_zone_absorption` 自己逐店逐日核對必需觀測 | 缺日／重複／coverage不完整／缺開店來源時整區拒絕的現行邏輯完整保留，沒有刪掉 live guard |
| `network_scoring.py:_none_safe_min` | 基準只有 wrapper 定義與一個直接測試。現行 feature builder 已呼叫 `candidate_features.none_safe_min` | 測試轉向原 canonical helper，四個 None/最小值 assertions 保留；沒有修改 helper 或數據品質拒絕規則 |
| `format_conversion.py:_optional_nonnegative_number` | 基準只有定義，沒有任何使用或 export；optional money 已走 `_optional_money` | `_optional_money → _require_money → _require_nonnegative_number` 保留，NUMERIC(14,2)、finite/非負、None、精度與重放一致性檢查未變 |

## 4. 測試與證據讀回

本審閱者沒有為湊數重跑實作者已完成的套件；直接讀取原始 logs/JUnit，並獨立重新執行 AST／引用／diff 檢查。

### 前端

- `npm run typecheck --workspace=@oday-plus/web`：原始 receipt 與 log 記 exit 0。
- `npm run test --workspace=@oday-plus/web -- src/app/__tests__/productionRoutes.test.ts features/operator/__tests__/AVMDealRoomWorkspace.test.tsx features/operator/__tests__/OperatorConsole.test.tsx features/shell/__tests__/resource.test.ts features/operator/network/intake/__tests__/IntakeProcessingDetail.test.tsx`：5 test files、184 tests passed、exit 0。
- `git diff --check -- apps/web`：exit 0。
- 讀回 `/workspace/scratch/f8a25c82770d/frontend-validation/receipt.json`、`typecheck.log`、`targeted-ui.log`、`diff-check.log`、`after-references.json`。
- `receipt.json` SHA-256：`196fe30f31df77c49ec658670ff45c2e24d974587e8f4740e7af41c6bbf76229`。
- `targeted-ui.log` SHA-256：`c091acd430e4aa062da51a8d0bdb93d8761383f68a495f2081200dee5a0b1a22`。
- 測試包含現用 routes、AVM正確case／idempotency／未取得資料拒絕、Operator production data gate、現用 Intake resource-version/receipt paths；不是只為刪掉的實作另造測試。
- 原 log 有 `localhost:3000` / `::1:3000` 的 `ECONNREFUSED` stderr，但 runner 結果為 184 passed、exit 0。它不是外部 API／已部署產品已驗收的證據；不能將該結果描述成 live browser E2E。此次沒有聲稱該連線錯誤已修正。

### 後端

- 實作者的選定命令覆蓋 `modules/heatzone/tests/test_absorption_inputs.py`、`modules/sitescore/tests/test_candidate_features.py`、`tests/domain/test_canonical_measurement_nullable.py`、`tests/unit/test_network_scoring_gate_measurement_contract.py`、`tests/unit/test_network_scoring_read_observation_scope.py`、`tests/contract/test_operator_network_scoring_api.py`、`tests/integration/test_format_conversion.py`，使用 `-m 'not requires_live_env'`。
- 獨立解析 `/workspace/scratch/f8a25c82770d/backend-cleanup-tests.xml`：181 tests、0 failures、0 errors、0 skipped、27.336秒。此數字只代表已選定案例；PostgreSQL `requires_live_env` 案例是明確排除，不可用 skipped=0 說它們已執行。
- JUnit SHA-256：`e4eb4630c78feb2f82a2ea86f85d6b6b9e4cca7d17b61599e887063a9e601ce7`。
- 該環境是隔離 venv，主要套件依 lock 對齊但不是完整 `uv sync --frozen`；沒有將此輪測試視為全部 CI 通過。
- 現行 completeness、scope、nullable與格式轉換 API／domain 回歸有覆蓋；本批只刪無 caller 的三函式，不牽涉新 SQL/schema/transaction，沒有因刪除而產生需另做完整資料庫驗收的改動。

## 5. 審閱限制與交付表述

- 範圍是本批 18 檔程式／測試 diff，不是對整個專案所有未使用程式的窮盡保證，也不代表任何未接線業務模組都該刪除。
- 沒有執行完整 production build、全量測試、Cloud Run／GCP部署、真實來源擷取、瀏覽器業務旅程、現用服務或資料庫操作。
- 靜態圖涵蓋 repo 內可觀測 module imports/exports、動態載入形狀與配置；不宣稱看過不存在於 repo 的第三方私有部署／外部consumer。但這些刪除目標未列為發佈package介面、CLI或部署entrypoint，未找到需保留的外部契約。
- 本輪沒有改 authorisation、source policy、tenant scope、版本／receipt identity、既有 API／worker registry，也沒有刪現用 legacy Intake／external-fetch rollback路徑。
- 對使用者的準確表述應為「本批確認未使用的13項實作已清理，必要回歸通過；其他未完成業務與尚須遷移的入口已列具體工作卡」。不要寫成「整個 repo 已無廢碼／所有多入口已消失／完整系統已驗收」。


## 複查補充 — full-index diff 雜湊（2026-12-15）

命令：`git diff --binary --full-index 33a04ad810 67694885da755795916a0c4408356b97f628f7b9 -- apps/web modules/heatzone/application/absorption_inputs.py modules/opsboard/application/network_scoring.py modules/site_economics/domain/format_conversion.py tests/domain/test_canonical_measurement_nullable.py`。複查提供 SHA-256 `4a39bbd53f52c655abfa5472639ddca12402191fc1fe30b55cb662336569af73`、70,060 bytes。此次同步更新兩份 JSON；執行環境無法 clone GitHub，沒有宣稱本機重算。合併前 reviewer 必須在完整 clone 重跑並核對 SHA/byte size。複查方已於 2026-12-15 在完整 clone 重算，SHA-256 與 70,060 bytes 均一致。
