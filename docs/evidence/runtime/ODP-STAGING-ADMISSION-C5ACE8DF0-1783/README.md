# ODP-STAGING-ADMISSION-C5ACE8DF0-1783

本目錄保存 `#1783` B 完整路線候選提交 `c5ace8df081bad585bdd837aecd5b87a5a8dd274`（`odp-c5ace8df081b`，PR `#1820` 合併至 `dev`）進入 ephemeral staging（`release_profile=core-ops`，含 W3 隔離 A/B 備份還原證明）之查核證據與授權紀錄。

## 候選版本範圍與前置查核

`c5ace8df081bad585bdd837aecd5b87a5a8dd274` 相較於前次因 `#1783` 停止切流之候選 `9de70f949915706d1bad1bc25c24b681eeb902e9` 納入全部已獨立審查合併之 `#1783` 與安全稽核修補：

- `#1784`：修正 `bluegreen_release.py` Python 3.14 `100%%` argparse help 字串。
- `#1790` / `#1798`（W0）：`LeaseStateStore` 讀回完整性與 `lineage_recovery` 單筆原 consumed lease（`lease-547a2a9ef047662299e27dd32fb45c8d`）綁定契約。
- `#1792` / `#1794`：新正式環境基準資料庫 `oday_r1783`、專用使用者 `oday_r1783` 與 `oday-prod-database-url:3` Terraform 定義與套用讀回。
- `#1795`（W3）：`staging_lifecycle.py` 隔離 ZONAL A/B（`oday-rst-221809f5-a` → `oday-rst-221809f5-b`）合成資料備份還原 SQL 比對與 `cleanup-restore-ab`。
- `#1797` / `#1818`（W1）：部署前管理面 `database_target` 讀回、DSN session bridge、DB users 與跨區域 Cloud Run writers 清點（含非目標主權夥伴區域結構化 `LOCATION_POLICY_VIOLATED` 嚴格解析）。
- `#1799`（W2）：migration 第一筆寫入前核對 `current_database()` / `current_user` 與預期目標一致。
- `#1800`（READBACK）：production Cloud SQL 備份讀回核對來源 instance / operation / `SUCCESSFUL`。
- `#1811`：production 與 staging Cloud SQL 最小自訂 IAM 角色擴充（已套用並讀回）。
- `#1816`：將 W0/W1/W3/READBACK 接回唯一 `Runtime Release` workflow 與 `ephemeral_staging` 模組。
- `#1810` / `#1817` / `#1820`：修復 `cross-spawn`、`mlflow 3.18.0`（`CVE-2026-53995`）與 `semver 3.2.0`（`CVE-2026-140095`）依賴稽核。

| 檢查項目 | 實跑結果 |
|---|---|
| `push` CI（`46756321205`）與 `merge_group` CI（`46746154078`）於 `c5ace8df081b` | 全部 job 直接在 `c5ace8df081bad585bdd837aecd5b87a5a8dd274` 完整實跑成功，包含全部 7 條產品線（`product-lint-unit`、`product-node`、`product-api-contract`、`product-db`、`product-e2e-gate`、`product-security`、`performance-gate`）及 `orchestrator`、`change-scope`、`freeze-policy`（無 scope 跳過） |
| 自動 `dev` 部署（`46763559920`，`phase=auto`）於 `c5ace8df081b` | 成功；live E2E `83/83` 通過、0 blocker；preflight、migration 相容、Cloud Run smoke、worker/migration/scheduler job 驗證與 public-egress probe 全部通過；`dev` 現服務 `odp-c5ace8df081b` |
| `staging` 建置（`46756644358`，`phase=build`）於 `c5ace8df081b` | 成功產出 canonical manifest `sha256:083bfa5c2c077f2ed29b62d1de080ed8434515e94073bc78f68fd88b947a0ba5`（`core-ops`、`initial_release_recovery=true`、16 個外部來源全關且無憑證）；production `npm audit` 0 個 finding；5 個 `stg-odp-c5ace8df081b-221809f5-*` 目標資源讀回均不存在 |
| 舊證據與舊資源保全 | 舊 production DB `oday`、舊 user `oday_app`、舊 staging `odp-9de70f949915`、原事故證據與 consumed lease `lease-547a2a9ef047662299e27dd32fb45c8d` 一律不動 |

逐 job 紀錄見 `candidate-ci-c5ace8df0.json`；四筆 GitHub Actions 實跑之全部 hosted artifacts 封存如下：

- `hosted-artifacts/run-46746154078/`：`merge_group` CI 全部 8 個原始 GitHub Actions `.zip` 封包（`required-native-sql`、`product-e2e-evidence`、`product-e2e-startup`、4 個 `product-e2e-supplemental-*`、`load-soak-performance-reports`）與逐檔 SHA-256 核對清單 `artifacts-manifest.json`（保留原封包以確保與 GitHub Actions API `digest` 位元級一致，且不遺失 `.odp_data/`、`test-results/` 或更動原始 log 空白）。
- `hosted-artifacts/run-46756321205/`：`push` CI 全部 8 個原始 GitHub Actions `.zip` 封包（同上 8 項）與逐檔 SHA-256 核對清單 `artifacts-manifest.json`。
- `hosted-artifacts/run-46756644358/`：`Runtime Release` `staging` `build` 全部 6 個 artifacts（manifest、images、absence readback、environment/phase/npm-audit receipts）。
- `hosted-artifacts/run-46763559920/`：`Runtime Release` `dev` `auto` 全部 9 個 artifacts（含 `live-e2e-gate.json` `83/83`、preflight、smoke、migration/worker/scheduler 驗證與 `public-egress-probe.json`）。

## 人工決定與授權依據

紀錄檔為 `humanops-staging-admission-authorization-20261201-r1783.json`（核准編號 `HUMANOPS-STAGING-ADMISSION-20261201-R1783`），依據負責人蔡尚志於 `#1783` 記錄之一次核准決策（[#1783#issuecomment-7296676564](https://github.com/alfloop-dev/odayplus/issues/1783#issuecomment-7296676564) 與 [#1783#issuecomment-7297226869](https://github.com/alfloop-dev/odayplus/issues/1783#issuecomment-7297226869)，及對話 `22399345-f387-4dca-9438-6dcf570c24ea` `2026-12-01T13:14:55Z` driver 交接確認）：

- `release.stage=dev-verified`、`admission_target=staging`、`decision=go`，僅授權 `c5ace8df081bad585bdd837aecd5b87a5a8dd274`（`sha256:083bfa5c2c077f2ed29b62d1de080ed8434515e94073bc78f68fd88b947a0ba5`）執行 ephemeral staging 11 階段演練與 W3 隔離 ZONAL A/B 備份還原證明（預算上限 USD 30、4h 窗、USD 25 停新動作，演練後以 `cleanup-restore-ab` 退役 `oday-rst-221809f5-a` / `oday-rst-221809f5-b`）。
- `gate-2`（Data Gate）沿用 `core-ops` 進 staging 之 `passed-with-deviation` 處置（`review_by: 2027-02-25`）。

## 尚未在 Live Staging / Production 驗證的項目

- 候選 `c5ace8df081b` 之 11 階段 ephemeral staging 演練與 W3 隔離 A/B 備份還原證明將於本 PR 合併後實跑驗證。
- Production gates（`gate-3`、`gate-5`、`gate-6`）於本階段維持 `blocked`，待 `c5ace8df081b` 完成 staging 演練與 A/B 還原證明後，再另送 production 准入證據 PR 解鎖。
