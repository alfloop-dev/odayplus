# ODP-STAGING-ADMISSION-CAC8EC6A3-1783

本目錄保存 `#1783` B 完整路線核心營運補丁候選提交 `cac8ec6a3ba8e225c375e9f58e6c3b350e07ba61`（`odp-cac8ec6a3ba8`）進入 ephemeral staging（`release_profile=core-ops`）之查核證據與授權紀錄。

## 候選版本範圍與前置查核

`cac8ec6a3ba8e225c375e9f58e6c3b350e07ba61` 相較於前次已上線核心營運候選 `23959badb6e5d6b0d02c22cb2e61c63a6baeab6b`（`odp-23959badb6e5`）新增納入：
- `#1868`（`9bb55d7bc`）：`23959badb6e5` staging admission 證據綁定。
- `#1869`（`853408398`）：`23959badb6e5` production admission 證據綁定。
- `#1870`（`cac8ec6a3`）：修復 `shared/observability/watch_window.py` protobuf3 零計數 `Distribution` p95 解析（`count=0`／省略 `bucketCounts` 視為 0 觀測而非誤拒，非零仍維持 fail-closed），並以經公開 HTTPS Load Balancer 的 Cloud Scheduler OIDC 排程探針（`google_cloud_scheduler_job.api_health_probe` + `google_logging_metric` + 失敗告警）取代原先被 `ingress=internal-and-cloud-load-balancing` 擋 404 的外部 `.run.app` API Uptime Check。

| 檢查項目 | 實跑結果 |
|---|---|
| `merge_group` CI（`47945947493`） | 直接在精確提交 `cac8ec6a3ba8e225c375e9f58e6c3b350e07ba61` 實跑成功：全部 7 條產品線（`product-lint-unit`、`product-node`、`product-api-contract`、`product-db`、`product-e2e-gate`、`product-security`、`performance-gate`）與 `orchestrator`、`change-scope`、`freeze-policy / select`、`product` 全部通過（零 scope skip），8 份 hosted artifacts 已原樣封存並完成 GitHub SHA-256 核對。 |
| `push` CI（`47953574810`） | 封存當下仍在執行（8/10 job 已成功，含 `product-e2e-gate`、`product-security`、`product-api-contract`、`product-node`、`performance-gate`、`orchestrator`、`change-scope`、`freeze-policy / select`；`product-lint-unit` 與 `product-db` 執行中），本紀錄不宣稱其已完成。 |
| `staging` 建置（`47954084663`，`phase=build`） | 成功產出 canonical `core-ops` manifest `sha256:447a387f4b4682740768c9602ce705daf6914a0b5f27757e26076b77e0b922d1`（`release_id=odp-cac8ec6a3ba8`、4 顆不可變 `@sha256` 映像與 SBOM／Cosign 簽章、`npm audit` 0 findings、`sources_off_attestation` 16/16 來源停用且 0 credentials、`rollback_release` 明確綁定前版 `odp-23959badb6e5` `sha256:db712a6c87071b8983304ebc2872a33aa55e557e96cd9735ba931fd0c4fbe882`）；所有 deploy／lease／watch／destroy job 均為 `skipped`。 |
| 舊證據與舊資源保全 | 舊 production DB `oday`、舊 user `oday_app`、舊 secret versions `1`/`2`、舊 staging `odp-9de70f949915` 與既有 production GCS 租約記錄一律不動。 |
