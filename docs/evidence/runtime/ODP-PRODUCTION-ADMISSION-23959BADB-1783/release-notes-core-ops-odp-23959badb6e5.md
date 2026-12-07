# ODay Plus `core-ops` 正式環境首發版本說明（`odp-23959badb6e5` / `#1783` B 路線）

- **Release ID**：`odp-23959badb6e5`
- **Candidate SHA**：`23959badb6e5d6b0d02c22cb2e61c63a6baeab6b`
- **Release Profile**：`core-ops`（`model_readiness=not_claimed`）
- **Manifest Digest**：`sha256:db712a6c87071b8983304ebc2872a33aa55e557e96cd9735ba931fd0c4fbe882`
- **Target Production Database**：`oday_r1783`（`oday-prod-database-url:3`，`database_target_digest=62431ef619cb6af9bc34a828659f8c77cf438d66dc4e3e058988934d530dbabb`；舊庫 `oday` 與舊帳號 `oday_app` 一律保留不動）
- **Staging Proof**：`Runtime Release staging deploy 47775487887`（11/11 階段與 `73/73` live E2E 全過；W3 隔離 A/B `oday-rst-feead05d-a` → `oday-rst-feead05d-b` backup `1796631149118`，64 列 SHA-256 `09501483637e061ab5263fb5b59d568e3ee067a6d1170b4436b6048debed2985` 完全一致並已退場歸零）。
