# SIMULATED Assumptions & Boundaries (`ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001`)

This file enumerates every `SIMULATED` assumption, test-only deviation from full production acceptance, and real Dev runtime limitation observed during DEV execution.

## 1. Why This Packet Is Marked `SIMULATED`

1. **Non-`full` Release Profile**: Dev currently runs release `11e0c13acce2537810f673acd382f4ea431b039e` with sealed profile `dev-admin`, which `live_business_journeys.py` truthfully refuses as `NOT_ADMITTED`. Full acceptance admission requires a sealed `full`-profile Staging/Production release and signed scope authorization.
2. **Simulated Tenant & Business Actors**:
   - Target tenant `d4fe5181-da2c-5438-bd12-230036ea6f59` contains seeded synthetic stores (`15` in `core.stores`), synthetic transactions, and simulated forecast-alert issues.
   - Seven independent non-`platform_admin` accounts (`sim-ops-mgr`, `sim-pricing-mgr`, `sim-expansion-user`, `sim-site-reviewer`, `sim-exec-approver`, `sim-franchisee-s1`, `sim-viewer-denied`) were created cleanly in `identity.accounts` + `identity.account_scopes` for DEV testing only.
3. **Combined / Single-Actor Constraints**:
   - `sim-pricing-mgr` holds both `pricing_manager` and `marketing_manager` roles, so `PriceOps` plan approval separation (`PRICEOPS_APPROVAL_SEPARATION_REQUIRED`) correctly rejected self-approval (`403`) without a second distinct pricing approver.
   - `sim-ops-mgr` holds `operations_manager`, which lacks `audit:EXPORT`, so `POST /api/v1/operator/governance/evidence-package` returned `403` (requiring an `auditor` or `compliance_officer` actor).

## 2. Observed Dev Environment Findings & Blockers (Not Masked)

- **Dev `oday-api` `512Mi` Memory Limit & `oday-web` 10s BFF Timeout**:
  - `oday-api` in `odayplus-runtime-20260825` runs with Cloud Run `memory: 512Mi`. Under concurrent cold-start/retry load on `/api/v1/operator/governance/snapshot` and `/api/v1/operator/bootstrap`, Cloud Run logged `Memory limit of 512 MiB exceeded with 525 MiB used` (`503`), triggering `oday-web` `504 WEB_API_UPSTREAM_TIMEOUT`. Single sequential requests completed cleanly (`governance/snapshot` `200` in `3.351s`, `evidence-packages` `200` in `3.682s`).
- **`Intake` (`POST /api/v1/canonical-intakes`)**:
  - Returned `503 CANONICAL_AUDIT_UNAVAILABLE` for both manual submission and blocked-source URL policy probe because Dev `CanonicalAuditBacklog.require_available` rejected the tenant's WORM audit backlog state (`oldest_seconds > 300` or missing delivery intent).
- **`Growth` (`PriceOps` Optimization) & `Expansion` (`NetPlan` Solve)**:
  - `POST /api/v1/priceops/plans/{id}/optimize` returned `422` (`價格輸入來源尚未備妥，無法執行正式最佳化。`) because Dev external/live pricing data readiness prerequisites are disabled in `dev-admin`.
  - `POST /api/v1/netplan/scenarios/{id}/solve` returned `500` (`NetPlan execution failed; correlation_id=cb738a44-bc2a-41df-9fc3-34e8468416ee`), and `/api/v1/operator/network-rebalance` reported `store_count=0` in Dev due to missing AVM/rebalance canonical store readiness.

## 3. Remaining Prerequisites Before Full Production / Staging Acceptance

1. Deploy a sealed `full`-profile Staging/Production release manifest with real admitted external sources and active WORM audit worker draining (`CanonicalAuditBacklog` healthy).
2. Provision distinct maker and approver business accounts (`auditor`/`compliance_officer` for evidence exports, separate `pricing_manager` approver, two distinct `executive` accounts for NetPlan).
3. Supply real mature AVM/SiteScore/HeatZone model provenances and run `delivery_toolchain/e2e/live_business_journeys.py` unsimulated (`STATUS_PASSED` across all 6 journeys).
