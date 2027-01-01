# ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001 — DEV `SIMULATED` Runtime Verification

> **Status: `SIMULATED` (DEV-only, Non-Production)**
> This evidence packet records **DEV `SIMULATED`** validation on `https://oday-web-767864276141.asia-east1.run.app` (deployed `dev-admin` release `11e0c13acce2537810f673acd382f4ea431b039e`, manifest `sha256:9cc5d8e142a7f3fb09ee7cc41f66f038f9ab6fe09b6bf382d3b91f4073361651`). It **does not** waive or replace the `full`-profile Staging/Production acceptance gates, real external-source feeds, or Production (`odayplus-prod-20260826`) release admission.

## 1. Fail-Closed `NOT_ADMITTED` Gate Receipt (Zero Gate Weakening)

Executing the canonical runner (`delivery_toolchain/e2e/live_business_journeys.py`) against the deployed Dev `dev-admin` release manifest exited cleanly with code `1` and sealed `NOT_ADMITTED` across all six journeys without weakening release-profile admission (`not-admitted-dev-admin-receipt.json`):

- `summary.status`: `NOT_ADMITTED`
- `summary.full_acceptance_eligible`: `false`
- `release.sealed_release_profile`: `"dev-admin"`
- All 6 journeys (`operations`, `growth`, `expansion`, `governance`, `franchise`, `intake`): `NOT_ADMITTED`

## 2. Simulated Non-`platform_admin` Multi-Role Execution (`d4fe5181-da2c-5438-bd12-230036ea6f59`)

Run tag `sim3-20261209T130446Z-612919` (`2026-12-09T13:07:42.829222+00:00`, recorded in `sim-six-journeys-receipt.json`) authenticated all seven `sim-*` non-admin actors via `POST /login`:

- `all_actors_non_admin`: `true`
- `all_actors_operator_users_403`: `true` (every actor verified `403` on `/api/v1/operator/users`)

| Journey | Primary Actor | Key Real Dev BFF -> API -> PG Observations | Cross-Tenant / Scope / Denied RBAC |
| --- | --- | --- | --- |
| `operations` | `sim-ops-mgr` (`operations_manager`) | **PASSED**: read `200` (15 stores, 27 issues), `POST .../triage` `200`, durable readback `issue_status="triaged"` (`ISS-FC-forecast-alert-7137050a-4667-5a7b-9f3c-a1a5d8a4867e`) | `sim-pricing-mgr` denied `403`; foreign issue probe `404` |
| `growth` | `sim-pricing-mgr` (`pricing_manager`, `marketing_manager`) | `create_plan` `201`, `simulate_plan` `200` (`plan_status="simulated"`), `create_campaign` `201`, `adlift_job` `202` -> `succeeded` (`reports_count=1`). Real Dev gate findings: `optimize` `422` (live pricing input unready), `approve` `403 PRICEOPS_APPROVAL_SEPARATION_REQUIRED` (maker-checker) | `sim-ops-mgr` `submit` denied `403`; foreign plan probe `404` |
| `expansion` | `sim-exec-approver` (`executive`) | `create_scenario` `201`, durable readback `200`, `network_rebalance` `200` (`store_count=0`). Real Dev dependency finding: `solve_scenario` `500` (`cb738a44-bc2a-41df-9fc3-34e8468416ee`, missing Dev AVM/rebalance stores) | `sim-expansion-user` `403` view, `sim-pricing-mgr` `403` create, foreign scenario `404` |
| `governance` | `sim-ops-mgr` (`operations_manager`) | `snapshot` `200` (`3.351s`), `evidence-packages` `200` (`3.682s`). RBAC boundary: `evidence-package` export `403` (`operations_manager` lacks `audit:EXPORT`) | `sim-expansion-user` decision `403`, `sim-viewer-denied` export `403`, foreign approval `404` |
| `franchise` | `sim-franchisee-s1` (`franchisee`, scoped to `43c5bb03-30ac-5d75-8e5d-25144f1c06e8`) | **PASSED**: read own store `200`, report `FR-C3A0888D` write `200`, durable readback `readback_found_report=true` | Foreign store `dd3f0382-bb6c-595d-991c-7472ee5290a6` `403 store outside principal scope`; `sim-ops-mgr` write `403` |
| `intake` | `sim-site-reviewer` (`site_reviewer`) | `operator_intake_list` `200`. Real Dev runtime finding: `POST /api/v1/canonical-intakes` (both manual submit and blocked-source probe) returned `503 CANONICAL_AUDIT_UNAVAILABLE` (WORM backlog health gate) | `sim-pricing-mgr` `POST /canonical-intakes` `403 ROLE_DENIED`; foreign intake `404` |

## 3. Live Browser UI Verification (`7 / 7` Headless Chromium)

All 7 Playwright Chromium (`chromium_headless_shell-1228`) UI route checks passed with `page_errors = []`:

- `/operator?ws=store` (`sim-ops-mgr`): `200`
- `/operator?ws=growth&gtab=priceops` (`sim-pricing-mgr`): `200`
- `/operator?ws=network` (`sim-exec-approver`): `200`
- `/operator?ws=govern` (`sim-ops-mgr`): `200`
- `/franchisee` (`sim-franchisee-s1`): `200`
- `/operator?ws=network&tab=intake` (`sim-site-reviewer`): `200`
- `/operator/users` (`sim-ops-mgr`): `404` (admin boundary enforced; zero errors)

## 4. Production Isolation & Artifacts

- Production (`odayplus-prod-20260826`) and `main` were never modified or targeted.
- Files in this packet:
  - `README.md` (this summary)
  - `SIMULATED_ASSUMPTIONS.md` (explicit simulation boundaries, Dev `512Mi`/10s BFF findings, and remaining real-data blockers)
  - `not-admitted-dev-admin-receipt.json` (fail-closed `dev-admin` refusal receipt)
  - `sim-six-journeys-receipt.json` (full `SIMULATED` 7-actor API + Playwright UI receipt)
