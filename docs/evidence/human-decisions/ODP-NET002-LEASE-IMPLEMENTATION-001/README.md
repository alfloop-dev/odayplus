# ODP-NET002-LEASE-IMPLEMENTATION-001 — NetPlan Dual-Solver Lease Admissibility Implementation

- **Task ID**: `ODP-NET002-LEASE-IMPLEMENTATION-001`
- **Requirement**: `ODP-FR-NET-002` (Hard constraint class: `LEASE`)
- **Decision Basis**: Decision D18 (`ODP_HUMAN_DECISIONS_EXECUTION_PLAN_2026-09-08.md`), Stage 32A handoff (`ODP-NET002-LEASE-CONTRACT-PREP-001`), and 2026-12-01 owner 蔡尚志 decision (transcribed by interactive Claude session; not the owner's formal signature) to proceed with clearly labeled **SIMULATED** pilot lease inputs while real H05 data is unavailable.
- **Owner / Reviewer**: `Antigravity7` / `Codex`
- **Base Branch / Base SHA**: `dev` (`b132c19a6`, merged from `origin/dev` over prior branch base `e81d48a9f`)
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
   - Added PostgreSQL DDL [`infra/db/migrations/000037_core_store_leases.sql`](../../../../infra/db/migrations/000037_core_store_leases.sql) and Alembic revision [`infra/db/migrations/versions/0030_core_store_leases.py`](../../../../infra/db/migrations/versions/0030_core_store_leases.py) (`down_revision = "0029"`, reversible `downgrade()`).
   - Added SQLite durable mirror [`infra/db/migrations/000037_core_store_leases_sqlite.sql`](../../../../infra/db/migrations/000037_core_store_leases_sqlite.sql) registered in [`shared/infrastructure/persistence/engine.py`](../../../../shared/infrastructure/persistence/engine.py).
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

---

## 2. Verification Receipts

Executed on branch `task/ODP-NET002-LEASE-IMPLEMENTATION-001` (merged with `origin/dev` `b132c19a6`) using the repository Python 3.12 environment (`UV_PROJECT_ENVIRONMENT="$PANTHEON_STATUS_ROOT/.venv"`). Exact-head receipts for declared verification commands are also persisted via `delivery_toolchain/git/task_verification.py run` under `.orchestrator/evidence/`.

| # | Command | Scope | Exit Code | Notes |
|---|---|---|---|---|
| 1 | `git diff --check` | Working tree formatting/whitespace check | `0` | Clean |
| 2 | `uv run --no-sync pytest tests/solver/test_lease_admissibility.py -q` | Declared verification suite (17 tests: 5 actions, `TC-LEASE-01`..`TC-LEASE-04` dual-solver MIP/CP-SAT parity, fail-closed guards, SQLite durable persistence, 5-store simulated pilot E2E, zero-code real-data swap, Alembic 0030 discovery, and R1–R5 review regressions including HTTP `PUT /api/v1/netplan/scenarios/{id}`) | `0` | `17 passed` (SIMULATED pilot data only) |
| 3 | `uv run --no-sync pytest tests/integration/test_net002_lease_disposition.py tests/integration/test_netplan_hard_constraints.py tests/integration/test_netplan_production_constraints.py modules/netplan/tests/test_netplan_production_execution.py tests/integration/test_netplan_solver.py tests/contract/test_netplan_disclosure_transport.py tests/integration/test_netplan_constraint_disclosure_approval.py -q` | NetPlan disposition, hard constraints, production CP-SAT, solver lifecycle, and disclosure regression | `0` | `186 passed` |
| 4 | `uv run --no-sync pytest tests/ops/test_migration_backfill.py -q` | Alembic `0030` manifest/head reachability & migration backfill regression | `0` | Verified after `origin/dev` merge |
| 5 | `python3 delivery_toolchain/governance/check_code_boundaries.py` | Code boundary inventory check | `0` | Passed for 1733 files |
| 6 | `uv run --no-sync ruff check ...` (all touched Python files) | Lint & import hygiene | `0` | `All checks passed!` |

---

## 3. Remaining Gaps & Handoff to Real Data / WP-90

- **Real H05 Lease Data**: Pending authorized, de-identified export from Store Operations Lead / Real Estate Finance Lead / Legal & Compliance (`is_simulated=false`).
- **Live PostgreSQL Verification**: Alembic revision `0030` has not been executed against a live PostgreSQL instance in this offline implementation task.
- **Human Sign-Offs & Governance Closeout**: Product Owner, ML Risk, and business acceptance sign-offs remain with owner 蔡尚志; `set_valued_requirements.json` (`ODP-FR-NET-002` member `LEASE`) remains `BLOCKED_BY_EVIDENCE` until WP-90 integrates real-data and human-acceptance evidence.
