# ODP-STAGING-ADMISSION-F2A97F430-1783

本目錄保存 `#1783` B 完整路線滾動更新候選提交 `f2a97f4308908d14b8d3217841381b8abeb0e7b0`（`odp-f2a97f430890`）進入 ephemeral staging（`release_profile=core-ops`，`rollback_release` 綁定線上現行版本 `odp-23959badb6e5`）之查核證據與授權紀錄。

## 候選版本範圍與前置查核

`f2a97f4308908d14b8d3217841381b8abeb0e7b0` 相較於目前 production 線上運行版 `23959badb6e5d6b0d02c22cb2e61c63a6baeab6b`（`odp-23959badb6e5`）新增納入：
- `#1870`（`cac8ec6a3`）：修復 `shared/observability/watch_window.py` Cloud Monitoring protobuf3 零計數 `Distribution` 解析，並將 `infra/terraform/monitoring.tf` 被 `ingress=internal-and-cloud-load-balancing` 擋成 404 的外部 `api_health` uptime check 改為攜帶 OIDC Token 經 HTTPS Load Balancer 探測 `https://<monitoring_api_uptime_host>/platform/health` 的 `google_cloud_scheduler_job.api_health_probe` 與 log-based 告警（已於 production 套用並實測連續回傳 HTTP 200）。
- `#1873`（`f2a97f430`）：`ODP-STORE-OPENING-LINEAGE-MIGRATION-261208` 新增 Alembic migration revision `0033_store_opening_authority_lineage.py`（於 `#1874` 合併佇列期間先合併至 `dev`，故依 `check_dispatch_ref_errors` 改以 `f2a97f4308` 作為最新有效 dev 候選重新封裝）。

| 檢查項目 | 實跑結果 |
|---|---|
| `push` CI（`47979225161`）與 `merge_group` CI（`47973305656`） | 全部 job 直接在 `f2a97f4308908d14b8d3217841381b8abeb0e7b0` 實跑成功（7 條產品線與 `orchestrator`、`change-scope`、`freeze-policy` 全過）。 |
| `staging` 建置（`47982790380`，`phase=build`） | 成功產出 canonical `core-ops` manifest `sha256:8f6e042f04c02de4aada8bf2ec09ea61bd34cb3678296bad1878af5d2f7d9063`（`initial_release_recovery=false`、`npm audit` 0 findings、`rollback_release` 綁定 `odp-23959badb6e5`）。 |
| 舊證據與舊資源保全 | 舊 production DB `oday`、舊 user `oday_app`、舊 staging `odp-9de70f949915` 與既有 GCS production 租約記錄一律不動。 |
