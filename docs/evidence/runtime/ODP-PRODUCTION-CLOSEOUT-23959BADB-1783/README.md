# ODP-PRODUCTION-CLOSEOUT-23959BADB-1783 — Production Cutover, Watch Closeout & Staging Cleanup Evidence

Durable closeout receipt bundle for **Issue #1783** (`alfloop-dev/odayplus#1783`) under Owner-approved Option 1 direct closeout on live production release `odp-23959badb6e5`.

## Verified Production Cutover (`run 47809053296`)
- **Release ID / Candidate SHA**: `odp-23959badb6e5` / `23959badb6e5d6b0d02c22cb2e61c63a6baeab6b`
- **Manifest Digest**: `sha256:db712a6c87071b8983304ebc2872a33aa55e557e96cd9735ba931fd0c4fbe882`
- **Production Lease / Approval**: `lease-9f5fe763837cafd2a5503dc76c257207` / `HUMANOPS-PRODUCTION-GO-20261207-R1783`
- **Cloud SQL Baseline DB**: `oday_r1783` on `odayplus-prod-20260826:asia-east1:oday-prod-foundation-sql` (`oday-prod-database-url:3`, `oday-prod-auth-principal-map:2`)
- **Pre-deploy On-Demand Backup**: `1796642859399` (`SUCCESSFUL`)
- **Public Console Login**: `https://console.oday-plus.com.tw/login` HTTP `200`

## Observability & API Health Probe Fix (`PR #1870`)
- Merged `PR #1870` (`cac8ec6a3ba8e225c375e9f58e6c3b350e07ba61`) fixing `shared/observability/watch_window.py` protobuf3 zero-count `Distribution` handling and replacing broken 404 external uptime checks with OIDC Cloud Scheduler probe `oday-prod-api-health-probe` -> `https://api.oday-plus.com.tw/platform/health`.
- Applied to `odayplus-prod-20260826` with zero unintended destroys (`No changes.` on subsequent plan), verified HTTP `200` every minute against `oday-prod-api-23959badb6e5-r47809053296-a1`.

## Official 40-Minute Production Watch Closeout (`WATCH_PASSED`)
- **Window**: `2026-12-08T03:20:00Z` .. `2026-12-08T04:00:00Z`
- **Status / Canonical Hash**: `WATCH_PASSED` / `bbbf4b40ce9e5eec87c77e298783bb44de9a78a5ccc7364100e6c010616e034b`
- **oday-prod-api**: `42` requests, `0` 5xx (`0.0%`), `p95 = 17.1251 ms`
- **oday-prod-web**: `245` requests, `0` 5xx (`0.0%`), `p95 = 9.5 ms`
- **GCS Closeout URI**: `gs://odayplus-prod-20260826-recovery/watch-closeout/production-watch-window-receipt.json`

## Sanctioned Ephemeral Staging Cleanup (`run 48015386038`)
- Executed `deploy-dev.yml` `phase=cleanup` (`environment=staging`, `release_sha=23959badb6e5d6b0d02c22cb2e61c63a6baeab6b`, `task_id=ODP-CORE-OPS-PRE-CUTOVER-RECOVERY-1783`) after the 24h TTL (`2026-12-08T07:58:03Z`).
- All `stg-odp-23959badb6e5-feead05d-*` resources destroyed (`0` remaining on `odayplus-runtime-20260825`).
- Preserved untouched: legacy prod `oday` DB, `oday_app` user, secret versions `:1/:2`, staging `odp-9de70f949915` (`stg_odp_9de70f949915_5c64b623`, Cloud Run services), and all 7 GCS lease objects under `gs://odayplus-prod-20260826-release-leases/leases/`.

## Post-Cutover / Out-of-Scope Tracked Separately
- `ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001` (6 business scenarios live E2E acceptance)
- `ODP-PRODUCTION-MODEL-REGISTRY-001` (`HD-07` / full model training & governance registration)
- Future `dev` rolling release train (`PR #1875` `f2a97f430890` merged on `dev`)
