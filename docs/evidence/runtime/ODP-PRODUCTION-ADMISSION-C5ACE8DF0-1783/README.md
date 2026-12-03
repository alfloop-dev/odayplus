# ODP-PRODUCTION-ADMISSION-C5ACE8DF0-1783

本目錄保存 `#1783` B 完整路線候選提交 `c5ace8df081bad585bdd837aecd5b87a5a8dd274`（`odp-c5ace8df081b`，manifest `sha256:083bfa5c2c077f2ed29b62d1de080ed8434515e94073bc78f68fd88b947a0ba5`）完成 11 階段 ephemeral staging 演練、W3 隔離 ZONAL A/B 備份還原證明與自動退役、以及正式環境新基準資料庫 `oday_r1783` 讀回查核後，進入正式環境（`stage=staging-verified`、`admission_target=production`、`decision=go`）之完整證據與授權紀錄。

## 核心查核與實跑結果

- **Ephemeral Staging 11 階段演練與 W3 隔離 A/B 備份還原證明（`run 46824916667`）**：
  - `admission`（含 `#1783` `lineage_recovery` 原 consumed lease `lease-547a2a9ef047662299e27dd32fb45c8d` 鏈結查核）與 `deploy` 全數 `success`。
  - 11/11 階段演練（含 `live_e2e_gate`、`rollback_rehearsal`、remote staging authority proof）通過。
  - W3 隔離 A/B 備份還原證明：`oday-rst-221809f5-a` 建立 `odp_restore_ab`（Alembic `0030`、64 筆標記資料，checksum `1fcccfa841b9274ad2ef72dc5908a36d57a3e1874e4ff06e0e962eacb93189e4`）→ on-demand 備份 `1796194242155` → A 寫入分歧資料 → 備份還原至獨立實例 `oday-rst-221809f5-b` → B 讀回 64 筆與 checksum 完全一致。
  - 退役清理：`cleanup-restore-ab` 刪除備份 `1796194242155`、`oday-rst-221809f5-a` 與 `oday-rst-221809f5-b`；獨立讀回 `post-cleanup-sql-instances-readback.json` 確認零 `oday-rst-*` 殘留（總費用低於 USD 0.25，符合 USD 30 上限）。
- **正式環境新基準資料庫 `oday_r1783` 讀回（`prod-database-target-readback-20261202.json`）**：
  - `ok: true`、`database_target_digest: 62431ef619cb6af9bc34a828659f8c77cf438d66dc4e3e058988934d530dbabb`；舊資料庫 `oday`、舊使用者 `oday_app`、舊 staging `odp-9de70f949915` 與原 consumed lease 一律未動。

## 目錄檔案索引

- `hosted-artifacts/run-46824916667/`：GitHub Actions `Runtime Release` staging deploy `46824916667` 全部 10 份原始收據（含 `staging-rehearsal-receipt.json`、`staging-cleanup-restore-ab.json`、`staging-recovery-final.json` 與 `remote-staging-proof/staging-46824916667.json`）。
- `staging-verified-summary.json`：11 階段演練、W3 A/B 還原證明、退役讀回與 recovery bundle 摘要。
- `post-cleanup-sql-instances-readback.json`：退役後 `odayplus-runtime-20260825` Cloud SQL 實例清單讀回。
- `prod-database-target-readback-20261202.json`：正式環境 `odayplus-prod-20260826` 之 `database-target` 實跑讀回報告。
- `humanops-production-go-authorization-20261202-r1783.json`：負責人蔡尚志 `#1783` B 路線 Production GO 核准紀錄（`HUMANOPS-PRODUCTION-GO-20261202-R1783`）。
- `uat-signoff-core-ops-20261202-r1783.yaml`：`core-ops` UAT 簽核紀錄。
- `release-notes-core-ops-odp-c5ace8df081b.md`：`odp-c5ace8df081b` 發布說明。
- `evidence-manifest-rtm-c5ace8df081b.json`：可重現 SHA-256 RTM 與 Gate 0–6 證據清單。

## 尚未執行之切流後步驟（待本 PR 合併後依序執行）

- 簽發 `production` 單次 `lineage_recovery` 租約並執行 `oday_r1783` 首次正式切流。
- 正式環境切流成功後套用 Terraform `cloud_run_api_service_deployed = true` 與 `release_sha = "c5ace8df081bad585bdd837aecd5b87a5a8dd274"`。
- 執行 30 分鐘 post-deploy watch window（`ODP-POSTDEPLOY-WATCH-CLOSEOUT-001`）並完成 `#1783` 結案。
