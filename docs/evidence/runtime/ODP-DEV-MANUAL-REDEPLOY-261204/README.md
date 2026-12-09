# ODP-DEV-MANUAL-REDEPLOY-261204：Dev 簽章手動重新部署結案與 Gate 檔還原

本目錄記錄 `ODP-DEV-MANUAL-REDEPLOY-261204` 的實際部署驗收、自動 Dev 部署解鎖實證，以及既有 canonical working tree（`c5ace8df081b`）與 `dev` 分支（`pre-dev-f3d96eb6c`）`docs/evidence/gates/RELEASE_GATE_REGISTRY.json`／`RELEASE_MANIFEST.json` 逐位元組還原證明。

## 2026-12-09 結案摘要

- **負責人核准與 Admission（`PR #1883`）**：負責人 `蔡尚志 (Human/Ops)` 於 `2026-12-09T00:13:29Z` 核准精確組合（`HUMANOPS-DEV-ADMISSION-20261209A` / `HUMANOPS-DEV-LEASE-20261209A`），`PR #1883`（`ODP-DEV-ADMISSION-F3D96EB6C-261209`）於 `2026-12-09T04:39:02Z` 合併至 `dev`（`44edc38bda0d9b499c29592a820082a15c17c661`），並保留還原備份 `docs/evidence/runtime/ODP-DEV-ADMISSION-F3D96EB6C-261209/pre-dev-f3d96eb6c-RELEASE_*.json`。
- **第一次嘗試（[Run 48231583506](https://github.com/alfloop-dev/odayplus/actions/runs/48231583506)，未重跑）**：簽發 `lease-1c36360a7798ce9279af94243c85f7fd`，Alembic `0031`–`0033` 遷移與 `cloud-run-smoke` 皆通過；`live-e2e-gate` 於 `session:html_form_logout` 遇暫態邊緣 `502`（容器日誌無錯誤），Workflow 自動回滾四個元件至 `c149044f866b` 並發布 `dev-failed-live-step-readback-1`。依規範未重跑該 run。
- **第二次簽章重新派發成功（[Run 48233977902](https://github.com/alfloop-dev/odayplus/actions/runs/48233977902)）**：以新 nonce 簽發 `lease-52440bed9142a5b367a9cef1e3c52573` 派發 `f3d96eb6c8e1c1b57d11a43510d23a0d00c74e17`（build `48090841765`、`sha256:90f5a377...2020`、`dev-admin`、rollback `odp-c149044f866b`），全數 job 與 `live-e2e-gate` 通過（`conclusion: success`）。
- **Live Dev 讀回（`post-48233977902`，`observed_at_utc: 2026-12-09T05:25:23Z`）**：
  - `oday-api` 100% 流量位於 `oday-api-f3d96eb6c8e1-r48233977902-a1`（`/platform/health` HTTP `200`，PostgreSQL `healthy`，`dev-admin`）
  - `oday-web` 100% 流量位於 `oday-web-f3d96eb6c8e1-r48233977902-a1`
  - `oday-worker-trigger` 與 `oday-scheduler-trigger` 皆為 `ENABLED`，指向 `oday-{worker,scheduler}-r-f3d96eb6c8e1:run`
- **自動 Dev 部署完全解鎖實證與最新 Live 讀回（`post-48236825720`，`observed_at_utc: 2026-12-09T08:12:19Z`）**：
  - `delivery_toolchain.release.automatic_dev.previous_deployment()` 回傳 `OK`（`best_run_id=48233977902`、`f3d96eb6c8e1c1b57d11a43510d23a0d00c74e17`）
  - 自動部署 [Run 48236825720](https://github.com/alfloop-dev/odayplus/actions/runs/48236825720)（`Runtime Release dev auto 44edc38bda0d9b499c29592a820082a15c17c661`）已實際完成全流程（`conclusion: success`）
  - 最新 live Dev 讀回（`dev-live-readback-post-auto-48236825720.json`，`2026-12-09T08:12:19Z`）：`oday-api` 與 `oday-web` 100% 流量位於 `*-44edc38bda0d-r48236825720-a1`（`/platform/health` HTTP `200`，PostgreSQL `healthy`，`dev-admin`），`oday-worker-trigger` 與 `oday-scheduler-trigger` 皆為 `ENABLED`，指向 `oday-{worker,scheduler}-r-44edc38bda0d:run`
- **Canonical `c5` 與 `dev` Gate 檔逐位元組還原證明（`dev-manual-redeploy-closeout-261209.json`）**：
  - **Canonical root `/home/lupin/odayplus`（`c5ace8df081b` 原檔保留與還原）**：本目錄已納入原封未動之 `c5-saved-RELEASE_GATE_REGISTRY.json`（SHA-256 `69c5b6c3cc8dc47180c0aa502306a94532c99c16821c7ee406aabf2e38c4bd89`）、`c5-saved-RELEASE_MANIFEST.json`（SHA-256 `88d6694704aa96e3707693946b61558cbad1704ed05611b108f99015f5e31ac7`）及 `c5-canonical-slot-restore-proof-20261209.json`，且與 canonical working tree `/home/lupin/odayplus/docs/evidence/gates/RELEASE_*.json` SHA-256 逐位元組一致（`byte_identical: true`）
  - **`dev` 分支門檻檔還原（`pre-dev-f3d96eb6c`）**：`docs/evidence/gates/RELEASE_GATE_REGISTRY.json` 還原為 `pre-dev-f3d96eb6c-RELEASE_GATE_REGISTRY.json`（SHA-256 `82846fbd9f81e1c085c2241e974cab51fd4d333cd5c0a17d32446841cfaea54d`），`docs/evidence/gates/RELEASE_MANIFEST.json` 還原為 `pre-dev-f3d96eb6c-RELEASE_MANIFEST.json`（SHA-256 `fdceacc14b9fc15a5e30ccb7f308beb1be2aa05991db8d3f2f813be53820a996`）
  - `odayplus-prod-20260826`（`oday-prod-api-23959badb6e5-r47809053296-a1` / `oday-prod-web-23959badb6e5-r47809053296-a1` 100%）全程未受影響。

## 歷史草稿保存參考

2026-12-04 至 2026-12-09 期間的前置換綁、審查與歷史草稿均完整保留於 [PR #1862](https://github.com/alfloop-dev/odayplus/pull/1862) 與遠端分支 `task/ODP-DEV-MANUAL-REDEPLOY-261204`。
