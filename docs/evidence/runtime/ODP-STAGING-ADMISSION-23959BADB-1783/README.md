# ODP-STAGING-ADMISSION-23959BADB-1783

本目錄保存 `#1783` B 完整路線新候選提交 `23959badb6e5d6b0d02c22cb2e61c63a6baeab6b`（`odp-23959badb6e5`）進入 ephemeral staging（`release_profile=core-ops`，含 W3 隔離 A/B 備份還原證明）之查核證據與授權紀錄。

## 候選版本範圍與前置查核

`23959badb6e5d6b0d02c22cb2e61c63a6baeab6b` 相較於前次候選 `c5ace8df081bad585bdd837aecd5b87a5a8dd274` 新增納入：
- `#1865`（`8943bf817`）：修正 Cloud Run / Cloud Scheduler `User-Agent: Google-Cloud-Scheduler` readback drift。
- `#1866`（`33d277457`）：升級 `filelock==4.3.0` 並重產 `NOTICE-THIRD-PARTY.md` 與 `docs/evidence/sbom.json`，解除 `product-security` 29-CVE 阻斷。
- `#1867`（`23959badb`）：實作 `lineage_recovery.superseded_leases`，讓本次 staging 與 production 單次使用租約可明確豁免全部 4 筆已消耗 pre-cutover production 租約並保留既有 GCS 紀錄不動。

| 檢查項目 | 實跑結果 |
|---|---|
| `push` CI（`47731336081`）與 `merge_group` CI（`47725503527`） | 全部 job 直接在 `23959badb6e5d6b0d02c22cb2e61c63a6baeab6b` 實跑成功（7 條產品線與 `orchestrator`、`change-scope`、`freeze-policy` 全過）。 |
| `staging` 建置（`47731508110`，`phase=build`） | 成功產出 canonical `core-ops` manifest `sha256:db712a6c87071b8983304ebc2872a33aa55e557e96cd9735ba931fd0c4fbe882`（`initial_release_recovery=true`、`npm audit` 0 findings、5 個 `stg-odp-23959badb6e5-*` 目標均不存在）。 |
| 舊證據與舊資源保全 | 舊 production DB `oday`、舊 user `oday_app`、舊 staging `odp-9de70f949915` 與既有 6 筆 GCS production 租約記錄一律不動。 |
