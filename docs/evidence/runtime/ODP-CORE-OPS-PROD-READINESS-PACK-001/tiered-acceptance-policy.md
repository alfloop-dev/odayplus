---
doc_id: ODP-POLICY-TIERED-ACCEPTANCE-001
title: ODay Plus Tiered Acceptance & Gate Policy
status: active
date: 2026-12-20
language: zh-TW
owner: "Platform/Ops"
---

# ODay Plus 分級驗收政策（Tier 0 / Tier 1 / Tier 2）

本政策依環境風險與不可逆性分級，避免把 Dev / Staging 階段可由 CI、Headless Browser、API 與自動化驗證腳本完成的工作誤設為人工簽核卡點，同時保留正式環境（Production）的安全、授權、租戶隔離、資料完整與不可逆變更邊界。

## 1. 三級驗收定義

| 層級 | 適用範圍 | 驗收方式 | 是否需人工 `Human/Ops` 簽核 | 保留的底線檢查（不可豁免） |
|---|---|---|---|---|
| **Tier 0**（Dev / PR） | 一般功能開發、UI / API 修 bug、tooling 與測試 PR | 全自動 CI（`orchestrator`、`product`、`product-e2e-gate`）+ 單元 / 整合 / Playwright 驗證。非高風險路徑的 `dev` PR 由 `tooling-scope-review-gate.yml` 自動核發 `task-review-gate=success`（`ci_verified_dev`）。 | **否**（僅 `high_risk_product_review` 信任邊界路徑保留獨立審查者） | Auth / Security / Branch Protection / Migration / Billing / `promote-dev-to-main.yml` 仍需獨立審查；所有 CI 檢查必須全綠；禁止 `--admin` 繞過分支保護。 |
| **Tier 1**（Staging 預發環境） | 遠端視覺檢查、多角色 E2E 流程、Feature Flag 功能驗證、模型回測與 `shadow` 驗證 | AI 自主執行自動化驗證並產出機器可驗證收據（JSON + 截圖 + API/DB 讀回）。視覺 gate 以 `--tier tier1` 接受 `status="automated_approved"`（須附 `automated_checks` 結果）；資料相依明細路由（如 `/intake/:intakeId`）於無資料環境得以 `na_routes` 明確標註原因而不卡死核心 18 槽位。 | **否**（由 `verify_automated <task-id> tier1 ...` 紀錄自動驗證證據） | 必須登入真實非 `platform_admin` 業務帳號；`web_release_sha == api_release_sha == expected_release_sha`（40 碼 SHA）；`production_fixture_count == 0`；`console_errors == 0`；`horizontal_overflow_count == 0`；截圖 SHA-256、解碼寬度與像素完整性驗證；核心路由不得列入 `na_routes`。 |
| **Tier 2**（Production 正式環境） | 正式環境 cutover、GO/NO-GO 決策、正式 `CANARY`/`FULL` 模型切換、正式環境 `assisted_intake_v1_read` 啟用、憑證與 IAM 異動、高風險資料遷移/刪除 | 須具備完整正式環境證據與具名人工批准（單一負責人或指定權責單位）。 | **是**（預設 fail-closed；無明確標記 Tier 0/1 的舊任務一律視為 Tier 2） | `PRODUCT_RELEASE_GO_NO_GO.md` 無條件 GO + `Final decision recorded`、`production_gate`、`credentials_gate` / `credential_gate`、全 21 張視覺截圖（無 `na_routes`）、模型 `CANARY`/`FULL` 獨立批准與 `rollback_target`、正式環境 `require_intake_flag_activation()`。 |

## 2. 既有 7 層規則對應表

| # | 規則層 | 檔案 | 新行為 |
|---|---|---|---|
| 1 | Supervisor 任務板 gate | `scripts/ai_status.py` | 新增 `acceptance_tier`（預設 `tier2`）、`automated_verification` 與 `verify_automated` 指令。僅 `tier0`/`tier1` 且具完整 `automated_verification` 紀錄時可解除一般 `pending_human*` / `human_gate` / `deployment_gate` / `external_data_gate`；`production_gate`、`credentials_gate`、`credential_gate` 一律硬擋不豁免。 |
| 2 | Package 10 遠端視覺驗收 | `delivery_toolchain/e2e/check_product_grade_ci_gates.py` | 新增 `--tier`（預設 `tier2`）。`tier0`/`tier1` 接受 `status="automated_approved"`（須附 `automated_checks`）與僅限資料相依路由（`/intake/:intakeId`）的 `na_routes`；`tier2` 維持 21/21 截圖與 `status="approved"` 嚴格驗證，且收據本身不得自行降級呼叫端指定的 `tier`。 |
| 3 | Release GO/NO-GO 決策書 | `delivery_toolchain/e2e/check_product_grade_ci_gates.py`（`--require-go`） | 僅在 `--tier tier2` 時強制檢查 `PRODUCT_RELEASE_GO_NO_GO.md` 的無條件 GO 與人工決策欄；`tier0`/`tier1` 跳過並於報告中明確標記 `[SKIP]`。 |
| 4 | Live E2E 與 UAT 簽核 | `docs/evidence/runtime/ODP-CORE-OPS-PROD-READINESS-PACK-001/uat-plan.md` | Staging（Tier 1）由 AI 自動化多角色 E2E 與機器可讀收據滿足；人工簽核表 `UAT_SIGNOFF_TEMPLATE.yaml` 僅適用於 Tier 2 Production cutover，由單一負責人確認。 |
| 5 | 模型訓練與升級 | `models/model_ready/contracts.py` | `release_type == "shadow"`（Tier 1）允許 `role="automated-validation-gate"`；`canary` / `full`（Tier 2）維持 `model-review-board` / `model-risk-owner` 且禁止自我審查。 |
| 6 | GitHub `dev` 分支保護 | `config/change-review-scopes.json`、`delivery_toolchain/governance/classify_change_review_scope.py`、`.github/workflows/tooling-scope-review-gate.yml` | 保留 `development_tooling` 原本分類不影響 `ci.yml` 排程；新增 `high_risk_product_review` 區塊與 `classify_review_gate`（`--mode review-gate`）。非高風險產品 PR 輸出 `ci_verified_dev` 並自動蓋 `task-review-gate=success`；觸及 auth/security/branch-protection/migrations/billing/promote workflow 仍須獨立審查者。 |
| 7 | Feature Flag 啟用門檻 | `shared/infrastructure/persistence/feature_flags.py` | `DurableFeatureFlagRegistry` 依 `runtime_env`（預設 fail-closed `"production"`）區分：`dev`/`development`/`staging` 在通過雙管理員核准、租戶範圍綁定與 `configuration_version` 檢查後，允許啟用 `assisted_intake_v1_read` 並記錄 `tier1_non_production` 稽核證據；Production 仍強制呼叫 `require_intake_flag_activation()`。未接線的 intake flag 仍全環境拒絕。 |

## 3. 目前 3 張卡住任務的新版結案標準

1. **`ODP-P10-REMOTE-VISUAL-APPROVAL-001`**
   - **Tier 1（AI 可結案）**：非 `platform_admin` 業務帳號登入 Staging，通過 `check_product_grade_ci_gates.py --require-go --tier tier1 --report`（`automated_approved`、SHA 一致、`production_fixture_count == 0`、`console_errors == 0`、`horizontal_overflow_count == 0`，`/intake/:intakeId` 若無資料可列於 `na_routes` 並附原因）。
   - **Tier 2（Production cutover）**：若需升級正式環境發布，另於 Production 候選版補齊 21/21 截圖與 `status="approved"`。

2. **`ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001`**
   - **Tier 1（Dev/Staging 自動化驗收）**：修完 Dev 前端/BFF 阻塞缺陷（如 PR #1998）並於部署後完成多角色登入、權限邊界、業務讀回與截圖驗證，透過 `verify_automated` 紀錄收據。
   - **Tier 2（Production 正式驗收）**：保留 `live_business_journeys.py` 針對正式租戶、非 fixture 資料與具名授權範圍的既有 fail-closed 驗證。

3. **`ODP-PRODUCTION-MODEL-REGISTRY-001`**
   - **Tier 1（DEV/Staging 回測與 `shadow`）**：待資料契約與樣本滿足後，允許 AI 以 `role="automated-validation-gate"` 執行 `shadow` 驗證與登錄。
   - **Tier 2（Production `CANARY`/`FULL`）**：保留人工核准（`model-review-board` / `model-risk-owner`、非自我審查）與 `rollback_target`。
