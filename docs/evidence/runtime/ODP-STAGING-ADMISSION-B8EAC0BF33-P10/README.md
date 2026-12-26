# ODP-STAGING-ADMISSION-B8EAC0BF33-P10

本目錄保存 `ODP-P10-REMOTE-VISUAL-APPROVAL-001` 候選提交 `b8eac0bf333f00b11abf455da650d0730013d0b3`（`odp-b8eac0bf333f`）進入 ephemeral staging（`release_profile=core-ops`，`rollback_release` 綁定 `odp-23959badb6e5`）之查核證據與授權紀錄。

## 候選版本與查核結果

| 項目 | 實跑結果 |
|---|---|
| `push` CI（`51919941789`） | 30 jobs 全部直接在 `b8eac0bf333f00b11abf455da650d0730013d0b3` 通過。 |
| `merge_group` CI（`51916401801`）與 review gate（`51916401783`） | 全部通過。 |
| Dev 自動部署（`51923428723`） | 成功部署至 Dev `oday-api` / `oday-web`（`1Gi` 記憶體）。 |
| Staging 建置（`51924313272`，`phase=build`） | 成功封裝 canonical `core-ops` manifest `sha256:e4df8890ed810bfbd0dfd1406fdb584925e26891b49e684b101463825d53a80b`（`npm audit` high/critical 0 findings，1 moderate 低於門檻）。 |
| 信任邊界保全 | 舊 production DB/leases、舊 staging `odp-9de70f949915` 不動；GitHub `staging` environment `required_reviewers` 人工審核維持不繞過。 |
