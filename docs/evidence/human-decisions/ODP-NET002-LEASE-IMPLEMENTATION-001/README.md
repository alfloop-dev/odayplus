# ODP-NET002-LEASE-IMPLEMENTATION-001 — NetPlan Dual-Solver Lease Admissibility Implementation

- **Task ID**: `ODP-NET002-LEASE-IMPLEMENTATION-001`
- **Requirement**: `ODP-FR-NET-002` (Hard constraint class: `LEASE`)
- **Decision Basis**: Decision D18 (`ODP_HUMAN_DECISIONS_EXECUTION_PLAN_2026-09-08.md`), Stage 32A handoff (`ODP-NET002-LEASE-CONTRACT-PREP-001`), and 2026-12-01 owner 蔡尚志 decision (transcribed by interactive Claude session; not the owner's formal signature) to proceed with clearly labeled **SIMULATED** pilot lease inputs while real H05 data is unavailable.
- **Owner / Reviewer**: `Claude2` (reassigned from `Antigravity7` after two review rounds) / `Codex`
- **Base Branch / Base SHA**: `dev` (`da2b3d13207f`, merged from `origin/dev` after dependency #1803 landed; lease migration renumbered to `0032`/`000039`; earlier merges `206dca5b8`, `b132c19a6`, `e81d48a9f`)
- **Related Artifacts**:
  - [Simulated Assumptions Table](SIMULATED_ASSUMPTIONS.md)
  - [Simulated Pilot Lease Dataset (5 Pilot Stores + 3 Candidate Sites)](pilot_simulated_leases.json)
  - Stage 32A Handoff: [`../ODP-NET002-LEASE-CONTRACT-PREP-001/implementation-handoff.md`](../ODP-NET002-LEASE-CONTRACT-PREP-001/implementation-handoff.md)

> [!WARNING]
> **Validation Scope & Provenance Disclosure (SIMULATED DATA ONLY)**
> - End-to-end validation in this task was executed exclusively on **SIMULATED** pilot lease inputs ([`pilot_simulated_leases.json`](pilot_simulated_leases.json), documented in [`SIMULATED_ASSUMPTIONS.md`](SIMULATED_ASSUMPTIONS.md)).
> - **Real H05 lease data has NOT been provided**, and this task does **NOT** claim real-data validation, live database verification, or production deployment completion.
> - Named human sign-offs (Product Owner, ML Risk, Store Ops, Real Estate Finance, business acceptance) are **NOT** produced by agents and remain with owner 蔡尚志.
> - `set_valued_requirements.json` and governance registries remain untouched in this task (WP-90 owns governance closeout once real data and human acceptance are complete).

---

## 1. Delivered Engineering Changes

1. **Single-Source-of-Truth Lease Contract & Admissibility Core (`solver/netplan/lease.py`, `solver/netplan/model.py`, `solver/netplan/__init__.py`)**:
   - Defined `StoreLeaseContract`, `CandidateSiteLeaseTerms`, `LeaseAdmissibilityStatus`, `LandlordConsentStatus`, `LeaseAdmissibilityResult`, `LeaseDataset`, `parse_planning_horizon`, `parse_lease_dataset`, `load_lease_dataset`, and `LeaseAdmissibilityChecker`.
   - Enforced strict distinction between missing (`None` -> fail-closed `UNMEASURED`, `fail_closed_triggered=True`) and measured zero (`0.0` -> `FEASIBLE`).
   - Implemented deterministic rules for all 5 actions (`OPEN`, `KEEP`, `IMPROVE`, `MOVE`, `EXIT`), including dual-side `MOVE` validation (source exit feasibility + destination signing/availability/zoning + overlap cap + fitout grace rent offset).
   - Added `ActionOption.lease_admissibility: LeaseAdmissibilityResult | None` (without injecting decorative `lease_expiry_date`, `lease_penalty`, or `signing_deadline` fields) and `NetPlanConstraints.enforce_lease_admissibility` / `max_lease_overlap_days`.
   - Updated `NetPlanConstraints.modelled_classes()` so `ConstraintClass.LEASE` moves from `unmodelled_constraint_classes` to `modelled_constraint_classes` identically in both solvers whenever lease constraints are active, while preserving backward compatibility (`LEASE` remains unmodelled when enforcement is off).

2. **Dual-Solver Hard-Constraint Parity (`solver/netplan/optimizer.py`, `modules/netplan/application/production.py`)**:
   - Shared single-source-of-truth guards (`_require_lease_admissibility`, `_option_is_lease_admissible`, `_effective_budget_cost`) invoked by both Library MIP (`pywraplp`/SCIP + exhaustive candidate validation) and Production CP-SAT (`ortools.sat.python.cp_model` + CVXPY `ScenarioActionOption.admissible` + pymoo frontier filtering).
   - Both solvers fail closed when `enforce_lease_admissibility=True` and any option lacks `lease_admissibility` (`ValueError` in MIP including process isolation; `NetPlanProductionExecutionError` in Production CP-SAT).
   - Both solvers enforce `x == 0` for inadmissible options and scale 2-decimal rounded lease-adjusted budget costs identically (`money_scale = 100` in CP-SAT).
   - Shared `diagnose_infeasible` emits identical `DIAG_LEASE_INADMISSIBLE` and `DIAG_BUDGET_EXCEEDED_BY_LEASE_PENALTY` diagnostics in both solvers.
   - Solve `execution_metadata["lease_admissibility"]` explicitly reports `data_provenance` (`"SIMULATED_ONLY"` vs `"AUTHORITATIVE"`), `simulated_data_only`, `validation_notice`, and `evidence_snapshot_ids`.

3. **Schema Migrations & Durable SQL Persistence (`infra/db/migrations/`, `shared/infrastructure/persistence/`, `modules/netplan/infrastructure/`)**:
   - Added PostgreSQL DDL [`infra/db/migrations/000039_core_store_leases.sql`](../../../../infra/db/migrations/000039_core_store_leases.sql) and Alembic revision [`infra/db/migrations/versions/0032_core_store_leases.py`](../../../../infra/db/migrations/versions/0032_core_store_leases.py) (`down_revision = "0031"`, reversible `downgrade()`).
   - Added SQLite durable mirror [`infra/db/migrations/000039_core_store_leases_sqlite.sql`](../../../../infra/db/migrations/000039_core_store_leases_sqlite.sql) registered in [`shared/infrastructure/persistence/engine.py`](../../../../shared/infrastructure/persistence/engine.py).
   - `early_termination_penalty` and `restoration_cost_estimate` are explicitly `NULLABLE` with no `0.0` default.
   - Implemented SQL-backed `save_store_lease`, `get_store_lease`, `list_store_leases`, `save_candidate_lease_terms`, `get_candidate_lease_terms`, and `list_candidate_lease_terms` on `DurableNetPlanRepository` (and mirrored on `InMemoryNetPlanRepository`).

4. **Production Domain & Service Code Path (`modules/netplan/domain/planning.py`, `modules/netplan/application/planning.py`, `modules/netplan/__init__.py`)**:
   - Extended `ExistingStoreInput` with optional `move_destination_site_id`, preserved `ActionOption.destination_site_id`, and routed both `build_scenario_options(...)` and `NetPlanService.update_scenario(...)` through the single shared `apply_lease_admissibility_to_options(...)` / `strip_lease_admissibility_from_options(...)` path.
   - Added `NetPlanService.load_lease_dataset(tenant_id, dataset_or_path)` and wired `NetPlanService.create_scenario` / `update_scenario` to read tenant lease contracts directly from `self.repository` whenever lease constraints are active, re-evaluating all affected options on horizon-only updates, partial-entity updates, overlap-cap changes, and disabled-to-enabled transitions without double-counting surcharges.
   - Real H05 exports replace simulated rows in `store_leases` / `candidate_site_lease_terms` through the exact same repository and service path with **zero code changes**.

5. **Review Remediation (PR #1804 findings R1–R5)**:
   - **R1 (Stale evaluation on `update_scenario`)**: Shared `apply_lease_admissibility_to_options` / `strip_lease_admissibility_from_options` re-evaluates all retained and supplied options whenever `planning_horizon`, `evaluation_date`, lease constraints (`enforce_lease_admissibility`, `max_lease_overlap_days`), or entity inputs change — covered by both `NetPlanService` (MIP + CP-SAT) and HTTP `PUT /api/v1/netplan/scenarios/{id}` regressions.
   - **R2 (Same destination site double-occupancy)**: Added `ActionOption.destination_site_id` (and `ScenarioActionOption.destination_site_id`) plus shared `_occupied_destination_site_id` / `_destination_site_option_groups` / `_has_destination_site_conflict` guards enforcing `<= 1` occupant per physical destination site across MIP (SCIP + exhaustive ranking/validation), CP-SAT (primary + alternatives), CVXPY robust, and `diagnose_infeasible` (`destination_site_exclusivity`).
   - **R3 (Not-yet-effective `lease_start_date`)**: `LeaseAdmissibilityChecker.evaluate_existing_store` now rejects contracts with `lease_start_date > evaluation_date` fail-closed (`INFEASIBLE_WINDOW`) across `KEEP`, `IMPROVE`, `EXIT`, and dual-side `MOVE`.
   - **R4 (Fail-open string booleans)**: Shared `_require_bool` enforces strict boolean types across `StoreLeaseContract`, `CandidateSiteLeaseTerms`, `LeaseAdmissibilityResult`, `NetPlanConstraints`, `parse_lease_dataset`, and `_from_sql_bool` in `DurableNetPlanRepository`, rejecting strings such as `"false"` in both `from_mapping` and `load_lease_dataset` / HTTP API ingestion.
   - **R5 (Base CapEx misattributed as lease penalty)**: Recorded exact `LeaseAdmissibilityResult.lease_cost_delta` and updated `diagnose_infeasible` to compare base vs effective budget floors against `max_budget`, so `DIAG_BUDGET_EXCEEDED_BY_LEASE_PENALTY` is emitted only when actual lease surcharges push the portfolio over budget while ordinary CapEx overruns keep `max_budget`.

6. **Review Remediation (PR #1804 findings R6–R10)**:
   - **R6 (Lease toggle erased the original EXIT cost)**: `LeaseAdmissibilityResult.base_budget_cost` records the exact pre-lease option cost whenever `apply_lease_admissibility_to_options` attaches an evaluation (EXIT replaces `exit_cost` with the measured lease exit cost, so a delta cannot recover it). `_strip_lease_from_option` restores that recorded cost; an applied evaluation without it is refused instead of guessing `0.0`. Regressions toggle `enforce_lease_admissibility` off→on→off twice through `NetPlanService`, re-read the scenario from SQLite, and repeat the toggle over HTTP `PUT /api/v1/netplan/scenarios/{id}`; every option (KEEP/IMPROVE/MOVE/EXIT/OPEN/defer) returns to its exact original value and the reviewer's repro (exit_cost 5000, budget 100, min EXIT 1) stays infeasible.
   - **R7 (Dataset SIMULATED flag lost on persistence)**: `LeaseDataset` now carries a dataset-level `is_simulated=True` onto every row it holds, so `NetPlanService.load_lease_dataset` persists each row as simulated and SQL readback keeps it. `parse_lease_dataset` refuses a row that explicitly declares `is_simulated=false` inside a simulated dataset. Solve provenance also distinguishes `NO_LEASE_RECORDS` from `AUTHORITATIVE`, so the absence of lease rows is never reported as authoritative evidence.
   - **R8 (Lease SQL CRUD bypassed the bound tenant)**: The six lease methods on `DurableNetPlanRepository` resolve the tenant through `_lease_tenant`, which requires a non-blank tenant (`TenantScopeRequiredError`) and, for a repository built on `TenantScopedDocumentStore`, applies the existing `_assert_tenant_scope` rule (`PermissionError("TENANT_SCOPE_DENIED")`). Negative tests cover all six CRUD methods and `NetPlanService.load_lease_dataset` ingestion.
   - **R9 (MOVE compared source exit against the listing cut-off)**: `available_to` is the landlord's listing cut-off (field dictionary §3). `evaluate_move` now derives the destination handover date as `max(available_from, evaluation_date)`, requires it to fall inside `[available_from, available_to]`, and bounds the source exit only through the overlap cap (overlap = source exit − handover). The reviewer's repro (`available_to=2026-11-30`, handover 2026-11-15, exit 2026-12-30, 45-day overlap) is now optimal in both MIP and CP-SAT; a listing withdrawn before the evaluation date is still refused.
   - **R10 (SIMULATED disclosure not shown on the console)**: `NetworkRebalanceService.solve_netplan` projects `execution_metadata["lease_admissibility"]` onto every Operator plan row (system recommendation and alternatives) as `leaseDataProvenance`. `RebalancePanel` shows 「租約限制僅以模擬資料驗證（SIMULATED）；非真實資料或 live 驗證」 on each simulated plan card and on the selected plan, and the read-only builder option list marks each simulated lease evaluation. Covered by Python projection tests (MIP and CP-SAT) and a vitest consumer test. These files sit outside the task's original `owned_paths` (`modules/opsboard/application/network_rebalance.py`, `apps/web/features/operator/...`); the reviewer directed that the scope be extended for them rather than building a separate UI path.

7. **Review Remediation (PR #1804 finding R11)**:
   - **R11 (Disabling lease enforcement deleted original source lineage)**: `_strip_lease_from_option` used to remove every `source_snapshot_ids` entry whose id matched the lease `evidence_snapshot_id`. One export can legitimately supply both store and lease data under the same snapshot id, so the toggle deleted the option's original lineage and the production executor (correctly) refused the scenario for missing source snapshot lineage. `LeaseAdmissibilityResult.base_source_snapshot_ids` now records the exact pre-lease lineage alongside `base_budget_cost` whenever `apply_lease_admissibility_to_options` attaches an evaluation, survives `to_dict`/`from_mapping` (durable SQLite and HTTP payloads), and is what the strip restores. An evaluation without it keeps the recorded lineage instead of guessing which ids to delete. The production lineage guard is unchanged. Regressions (SIMULATED pilot data only): the reviewer's repro (STR-TPE-001 carrying `SNAP-SIM-LEASE-20261201-01`, budget 2,000,000, min KEEP 1) toggled off→on→off twice through the production `NetPlanService` with SQLite re-reads and stays optimal; the same toggle over HTTP `PUT /api/v1/netplan/scenarios/{id}`; a lease re-exported from snapshot A to B keeps original source A in lineage and drops B when disabled; and a legacy evaluation without the recorded lineage never drops snapshots. All four regressions fail on the previous strip and pass with the fix.

---

## 2. Verification Receipts

Executed on branch `task/ODP-NET002-LEASE-IMPLEMENTATION-001` (merged with `origin/dev` `da2b3d13207f`) using the repository Python 3.12 environment (`UV_PROJECT_ENVIRONMENT="$PANTHEON_STATUS_ROOT/.venv"`). Exact-head receipts for declared verification commands are also persisted via `delivery_toolchain/git/task_verification.py run` under `.orchestrator/evidence/`.

| # | Command | Scope | Exit Code | Notes |
|---|---|---|---|---|
| 1 | `git diff --check` | Working tree formatting/whitespace check | `0` | Clean |
| 2 | `uv run --no-sync pytest tests/solver/test_lease_admissibility.py -q` | Declared verification suite (29 tests: 5 actions, `TC-LEASE-01`..`TC-LEASE-04` dual-solver MIP/CP-SAT parity, fail-closed guards, SQLite durable persistence, 5-store simulated pilot E2E, zero-code real-data swap, Alembic 0032 discovery, and R1–R11 review regressions including HTTP `PUT /api/v1/netplan/scenarios/{id}`) | `0` | `29 tests`; exact-head receipt in `.orchestrator/evidence/` (SIMULATED pilot data only) |
| 3 | `uv run --no-sync pytest tests/integration/test_net002_lease_disposition.py tests/integration/test_netplan_hard_constraints.py tests/integration/test_netplan_production_constraints.py modules/netplan/tests/test_netplan_production_execution.py tests/integration/test_netplan_solver.py tests/contract/test_netplan_disclosure_transport.py tests/integration/test_netplan_constraint_disclosure_approval.py -q` | NetPlan disposition, hard constraints, production CP-SAT, solver lifecycle, and disclosure regression | `0` | `186 passed` before R11; re-run after the R11 fix exited `0` |
| 4 | `uv run --no-sync pytest tests/ops/test_migration_backfill.py -q` | Alembic `0032` manifest/head reachability & migration backfill regression | `0` | Verified after `origin/dev` `da2b3d13207f` merge; PostgreSQL upgrade to head `0032` additionally exercised by `tests/integration/test_format_conversion.py` + `tests/integration/test_official_real_estate_postgresql.py` against a local disposable PostGIS 16 container (`INTAKE_TEST_DATABASE_URL`, 46 passed, synthetic data only) |
| 5 | `python3 delivery_toolchain/governance/check_code_boundaries.py` | Code boundary inventory check | `0` | Passed for 1733 files |
| 6 | `uv run --no-sync ruff check ...` (all touched Python files) | Lint & import hygiene | `0` | `All checks passed!` |

---

## 3. Remaining Gaps & Handoff to Real Data / WP-90

- **Real H05 Lease Data**: Pending authorized, de-identified export from Store Operations Lead / Real Estate Finance Lead / Legal & Compliance (`is_simulated=false`).
- **Live PostgreSQL Verification**: Alembic revision `0032` has not been executed against a live PostgreSQL instance in this offline implementation task.
- **Human Sign-Offs & Governance Closeout**: Product Owner, ML Risk, and business acceptance sign-offs remain with owner 蔡尚志; `set_valued_requirements.json` (`ODP-FR-NET-002` member `LEASE`) remains `BLOCKED_BY_EVIDENCE` until WP-90 integrates real-data and human-acceptance evidence.
