# ODP-FORMAT-CONVERSION-IMPLEMENTATION-001 — Store Format Conversion Implementation Evidence

- **Task**: `ODP-FORMAT-CONVERSION-IMPLEMENTATION-001`
- **Requirement**: `ODP-FR-SITE-001 / FORMAT_CONVERSION` (WP-31 Stage B)
- **Owner**: Claude (reassigned from Antigravity6 on 2026-12-01 after two review reopens)
- **Reviewer**: Codex
- **Base Commit (`origin/dev`)**: `d1bdf78c67163f6e8df6e8670b2cfc8188c90c99`
- **Date**: 2026-12-01
- **Validation Scope**: **SIMULATED DATA ONLY** (offline unit/integration & SQLite/DDL contract tests; NOT real H04 data and NOT live/production validation)

> [!CAUTION]
> **Validated on SIMULATED inputs only — NOT real data or live validation.**
> Per the 2026-12-01 owner 蔡尚志 decision (transcribed by the interactive Claude session; **not** the owner's formal signature), real H04 conversion events and financial parameters are not available, so this Stage B implementation proceeds end-to-end on explicitly labeled `SIMULATED` inputs documented in [SIMULATED_ASSUMPTIONS.md](SIMULATED_ASSUMPTIONS.md) and [simulated-conversion-events.json](simulated-conversion-events.json).
>
> - Real operational conversion data was **NOT** provided.
> - Live PostgreSQL / production runtime validation was **NOT** performed.
> - Named human sign-offs (Product Owner, ML Risk, Store Operations Lead, Finance / Real Estate Lead, business acceptance) are **NOT** produced by agents and remain with the human owner.
> - Centralized governance manifests (`delivery_toolchain/governance/set_valued_requirements.json`, `docs/governance/ODP_REQUIREMENT_DISPOSITIONS.md`) were **NOT** mutated here and remain scoped for **WP-90** centralized integration (per Stage A handoff §4.4).

---

## 1. Delivered Implementation

| Layer | Path | Responsibility |
|---|---|---|
| Domain Event & Ramp Registry | `modules/site_economics/domain/format_conversion.py` | `FormatConversionEvent` (12 required + 13 optional fields, `additionalProperties: false`, metadata key collision guard), `validate_format_conversion_event` (`from != to`, `TargetFormatRegistry` check), `ConversionRampCurveRegistry` (starts empty; never defaults to greenfield ramp), R7 `idempotency_key` validation (rejects empty/whitespace strings; never normalizes `""` to `None`). |
| Brownfield Financial Simulator | `modules/site_economics/domain/simulator.py` | `ConversionSimulationInput`, `ConversionSimulationResult`, and `SiteEconomicsSimulator.simulate_conversion()`: `downtime_loss = daily_baseline_revenue * downtime_days`, `net_capex = remodeling_capex - residual_value + disposal_cost`, conversion-only ramp curve, null != zero unquantified flagging (`is_fully_quantified=False`, `metrics=None`, `UNQUANTIFIED_CONVERSION_INPUTS`), and `SIMULATED_INPUTS_ONLY` risk flag when `data_provenance == "SIMULATED"`. Greenfield `SimulationInput` remains separate and unchanged. |
| Application Service & Loader | `modules/site_economics/application/format_conversion.py` | `load_conversion_bundle()`, `FormatConversionService` (`ingest_event`, `ingest_events`, `load_and_ingest_bundle`, `simulate_event`, `summarize_store_conversions`). Simulated JSON bundles and future real H04 exports share the exact same production code path with zero hardcoded simulated defaults in code. |
| Repository Interface | `modules/site_economics/infrastructure/repositories.py` | `FormatConversionRepository` and `InMemoryFormatConversionRepository` implementing primary (`event_id`) and conditional secondary (`(tenant_id, idempotency_key)` when non-null) deduplication. |
| Durable SQL Repository | `shared/infrastructure/persistence/format_conversions.py` | `SqlFormatConversionRepository` supporting both PostgreSQL (`core.store_format_conversions`) and SQLite (`store_format_conversions`), enforcing store FK + tenant ownership, primary `event_id` replay deduplication, conditional secondary `idempotency_key` deduplication, and multi-tenant read isolation. |
| PostgreSQL Migration | `infra/db/migrations/000038_store_format_conversions.sql` | Creates `core.store_format_conversions` with FK to `core.stores(store_id)` and `core.tenants(tenant_id)`, `UNIQUE (event_id)`, partial unique index `WHERE idempotency_key IS NOT NULL`, `CHECK` constraints (`from <> to`, non-empty `idempotency_key`, non-negative amounts), and nullable financial/ramp columns with no zero defaults. |
| SQLite Migration | `infra/db/migrations/000038_store_format_conversions_sqlite.sql` | SQLite companion aligned with `000004_durable_product_domain.sql` and registered in `shared/infrastructure/persistence/engine.py` (`_SCHEMA_FILES`). |
| Alembic Revision | `infra/db/migrations/versions/0031_store_format_conversions.py` | Alembic revision `0031` (`down_revision = "0030"`, after `0030_brand_transfer_observations`) with reversible `downgrade()` (`DROP TABLE IF EXISTS core.store_format_conversions`). |
| Simulated Assumptions & Dataset | `docs/evidence/human-decisions/ODP-FORMAT-CONVERSION-IMPLEMENTATION-001/SIMULATED_ASSUMPTIONS.md`, `simulated-conversion-events.json` | Explicit parameter table (parameter, assumed value, rationale, flag `SIMULATED`, real-data replacement path) and deterministic JSON bundle loaded through the production code path. |
| Integration & Regression Tests | `tests/integration/test_format_conversion.py`, `tests/ops/test_migration_backfill.py` | End-to-end durable SQLite persistence + restart durability, controlled downtime sensitivity (Test 1), residual/disposal net-capex linearity (Test 2), replay idempotency (Test 3), R7 null/omitted secondary key preservation and empty-string rejection (Test 3b), missing-data unquantified checks (Test 4), format/FK/tenant boundaries, and Alembic revision `0031` reachability. |

---

## 2. Stage A Handoff Checklist Alignment

Reference: `docs/evidence/human-decisions/ODP-FORMAT-CONVERSION-CONTRACT-PREP-001/implementation-handoff.md` §4.1–§4.5 and `docs/evidence/ODP_SITE001_COMPONENT_DISPOSITIONS_2026-09-03.md` §4.2.

- **§4.1 Persistence Layer**:
  - [x] PostgreSQL migration `000038_store_format_conversions.sql` + Alembic `0031_store_format_conversions.py`
  - [x] SQLite companion migration `000038_store_format_conversions_sqlite.sql` registered in `SqliteEngine._SCHEMA_FILES`
  - [x] FK constraint to `core.stores(store_id)` / `stores(store_id)` and `tenants(tenant_id)`
  - [x] Unique constraint on `event_id` + conditional partial unique index on `(tenant_id, idempotency_key) WHERE idempotency_key IS NOT NULL`
- **§4.2 Domain Model**:
  - [x] `ConversionSimulationInput` defined in `modules/site_economics/domain/simulator.py`
  - [x] Downtime loss calculation: `downtime_loss = daily_baseline_revenue * downtime_days`
  - [x] Net capex: `net_capex = remodeling_capex - residual_value + disposal_cost`
  - [x] Null != zero handling: missing financial/ramp fields remain unquantified without zero or greenfield fallback
  - [x] Conversion-specific ramp curve applied via `ConversionRampCurveRegistry`
- **§4.3 Event Processing**:
  - [x] Idempotent write keyed on `event_id` (primary identity)
  - [x] Secondary dedup on `(tenant_id, idempotency_key)` ONLY when non-null, non-empty string; empty strings rejected at both domain validation and DB `CHECK`
  - [x] Events with `null` or omitted `idempotency_key` never collapse with each other
  - [x] Replay produces zero duplicate cost entries
  - [x] `from_format_code != to_format_code` and both codes validated against `TargetFormatRegistry`
- **§4.4 Governance Handoff (Scoped for WP-90)**:
  - [x] Centralized governance manifests untouched (`set_valued_requirements.json` stays `absent` / `BLOCKED_BY_EVIDENCE` until WP-90 reviews real-data/human acceptance status)
  - [x] `check_requirement_members.py` verified passing with exit code 0
- **§4.5 Acceptance Tests (Validated on SIMULATED inputs only)**:
  - [x] Test 1 (Controlled single-variable downtime comparison, R6-compliant)
  - [x] Test 2 (Residual value proportional net capex reduction + disposal cost)
  - [x] Test 3 (Primary `event_id` replay idempotency, zero duplicate cost entries)
  - [x] Test 3b (R7: distinct events with `null` / omitted `idempotency_key` preserved; shared non-null collapses within tenant; empty string rejected)
  - [x] Test 4 (Null financial/ramp fields flagged unquantified, no zero substitution or greenfield ramp fallback)


### 2.1 Review round 2026-12-01 (Codex reopen of `dd91dad2180b`) — SIMULATED engineering test

The reviewer reproduced two defects on isolated PostgreSQL 16. Both are fixed in the original storage entry, with no second write path:

- **Concurrent replay**: two independent connections that both saw "event not found" ended as `['UniqueViolation', 'created']`. `SqlFormatConversionRepository.record_event` now inserts with `ON CONFLICT DO NOTHING` (the existing `job_queue` pattern). When the insert is a no-op, it resolves against the committed row through the same `event_id` / `(tenant_id, idempotency_key)` lookups and the canonical payload comparison used for sequential replays. Identical replays return the idempotent receipt. Real payload conflicts and cross-tenant `event_id` reuse still raise `FormatConversionConflictError`. Null or omitted keys still never collapse.
- **Money precision**: `remodeling_capex=1.005` was accepted, PG `NUMERIC(14,2)` stored `1.01`, and replaying the original payload conflicted. The contract now rejects `remodeling_capex`, `residual_value`, `disposal_cost` and `daily_baseline_revenue` values with more than 2 decimal places or `>= 10^12`, so the stored amount always equals the submitted amount. Replay comparison also treats `recorded_at` as a UTC instant, because PG returns `timestamptz` in the session time zone (`+08:00` input reads back as `+00:00`).


### 2.2 Review round 2026-12-01 (Codex reopen of `caf7389cea9f`) — SIMULATED engineering test

Both P1 defects are fixed in the original conversion entry points; no second loader, registry or simulator path was added.

- **Missing conversion curve fell back to greenfield**: `load_conversion_bundle` and `ConversionRampCurveRegistry.load_from_dicts` used `RampCurveSpec.from_dict`, which fills an omitted `monthly_multipliers` with the greenfield `[0.40, 0.55, 0.70, 0.82, 0.90, 0.96, 1.00]`. Both now use `parse_conversion_ramp_curve` (`modules/site_economics/domain/format_conversion.py`). It rejects a curve record without explicit `monthly_multipliers` with `CONVERSION_RAMP_MULTIPLIERS_REQUIRED`. It also applies the same multiplier checks that `ConversionRampCurveRegistry.register` uses (shared `validate_conversion_ramp_curve`, private before round 2.3). A bundle with such a curve is rejected before any event is persisted. Greenfield `RampCurveSpec.from_dict` behaviour is unchanged.
- **Closure months still traded and consumed the ramp**: `simulate_conversion` now uses one closure/reopening timeline. The store is closed for business for `downtime_days` from month 1 (Stage A `event-contract-draft.json`, `conversion_start_date` / `closure_start_date`). Each month trades only on its open days, so fully closed months have zero cycles, revenue and variable cost, and `ramp_multiplier=0`. A partially closed month is pro-rated by its open days. The conversion ramp starts at the reopening month (`ramp_curve_id`, post-conversion ramp). The foregone baseline trading is still charged once per closure month through the unchanged `downtime_loss = daily_baseline_revenue * downtime_days` allocation. Fixed costs (rent, fixed utilities, maintenance contract, insurance) keep running while the store is closed.
- **Regressions** (`tests/integration/test_format_conversion.py`): official SIMULATED bundle case 1 run through `FormatConversionService` with only `downtime_days=61` (two full closed months, ramp starting at month 3) and `downtime_days=15` (pro-rated partial month). The tests also check missing-multiplier rejection through `load_conversion_bundle`, `load_and_ingest_bundle` and `load_from_dicts`, and that the greenfield default is preserved. Acceptance Test 1 now checks that a 30-day closure costs `downtime_loss` plus the forgone new-format trading, not just the deduction.

### 2.3 Review round 2026-12-01 (Codex reopen of `187b01edf1a0`) — SIMULATED engineering test

- **Ramp override bypassed the shared curve rule**: `FormatConversionService.simulate_event(..., conversion_ramp_spec=...)` and a direct `ConversionSimulationInput` reached `simulate_conversion` with only the presence / ID checks. An empty `monthly_multipliers` curve was then padded to `1.0` by `RampCurveSpec.get_ramp_for_month` and still reported `is_fully_quantified=True`. The registry curve validator is now the public `validate_conversion_ramp_curve` (`modules/site_economics/domain/format_conversion.py`), and `SiteEconomicsSimulator.simulate_conversion` applies it to every supplied `conversion_ramp_spec` before the existing `CONVERSION_RAMP_SPEC_REQUIRED` / `CONVERSION_RAMP_ID_MISMATCH` checks. Registry, service override and direct input share one rule; no second validator was added. Greenfield `simulate()` is unchanged.
- **Regression** (`test_conversion_ramp_override_uses_shared_curve_rule_not_padding`): official SIMULATED bundle case 1 with empty, NaN, inf, negative, bool and string multipliers under the event's `ramp_curve_id` is rejected with `CONVERSION_RAMP_INVALID` by `register_ramp_curve`, the service override and the direct simulator input (also when `ramp_curve_id` is `None`). A valid override keeps `[0.65, 0.80, 0.92, 1.00]` and the baseline year-1 cash flow, and the ID-mismatch rejection is unchanged. Without the simulator change the new test fails (local A/B, exit 1).

### 2.4 Review round 2026-12-02 (Codex reopen of `e401e19f190b`) — SIMULATED engineering test

- **Signed zero (`-0.0`) broke SQL replay idempotency**: `_require_nonnegative_number` / `_require_money` (`modules/site_economics/domain/format_conversion.py`) accepted and preserved `-0.0` on `remodeling_capex`, `residual_value`, `disposal_cost`, and `daily_baseline_revenue`. Because SQLite and PostgreSQL `NUMERIC(14, 2)` read zero back as `+0.0`, `canonical_payload_json()` serialized `"-0.0"` on replay against `"0.0"` from storage and raised `FormatConversionConflictError` for an identical payload. `_require_nonnegative_number` now canonicalizes zero (`amount == 0.0`) to `+0.0` in the shared monetary validator so all four monetary fields hold canonical `0.0` before persistence and canonical comparison, with no second storage path and no relaxation of payload equality.
- **Regressions** (`test_monetary_signed_zero_replay_roundtrip_and_invariants`, plus PostgreSQL `NUMERIC(14, 2)` checks in `test_pg_money_precision_and_replay_comparison_survive_numeric_roundtrip`): official SIMULATED bundle case 1 across all four monetary fields (`+0.0` and `-0.0`, SQLite + InMemory + isolated PostgreSQL 16) verifying canonical `+0.0` storage, `event_id` same-sign and cross-sign replay deduplication, secondary `idempotency_key` deduplication, `None != 0` conflict preservation, real numeric conflict (`0.01`) preservation, cross-tenant `event_id` conflict preservation, null `idempotency_key` non-collapse, and monetary precision/range validation (`-0.01`, `0.001`, `1.005`, `10^12`, `NaN`, `inf`). SIMULATED engineering test only; not real data, live validation, or WP-90 completion.

### 2.5 Review round 2026-12-03 (Codex reopen of `77c0eeb7e34e`) — SIMULATED engineering test

- **Nested metadata JSONB numeric replay equality**: `FormatConversionEvent.canonical_payload_json()` (`modules/site_economics/domain/format_conversion.py`) now canonicalizes integer-valued floats in `metadata` recursively via `_canonical_metadata_numbers()` using `int(Decimal(str(value)))` (matching the submitted JSON decimal that PostgreSQL JSONB persists as an exact integer, e.g., `-0.0`, `1e20`, `1.234567890123456e20`). Actual numeric differences (`+1`), type differences (`bool` vs `int`, `str` vs `int`), `None != 0`, tenant boundaries, and secondary `idempotency_key` rules remain strictly enforced without ignoring metadata or adding a second storage path.
- **Conversion ramp coverage for declared `ramp_months`**: `validate_conversion_ramp_curve(curve, *, ramp_months=None)` (`modules/site_economics/domain/format_conversion.py`) now enforces `len(curve.monthly_multipliers) >= ramp_months` when `ramp_months` is known, and `SiteEconomicsSimulator.simulate_conversion()` (`modules/site_economics/domain/simulator.py`) passes `conv_input.ramp_months` into this single shared validator covering registry lookups, service overrides, and direct `ConversionSimulationInput` calls. Curves covering the declared `ramp_months` (including `ramp_months=0`) keep post-ramp steady state `1.0`, `ramp_months=None` stays `is_fully_quantified=False`, and greenfield `simulate()` is unchanged.
- **Regressions** (`test_conversion_ramp_curve_must_cover_declared_months`, `test_pg_event_replay_respects_nested_jsonb_numeric_equality`): official SIMULATED case 1 truncated ramp rejection across registry, service override, and direct simulator input, plus isolated PostgreSQL 16 JSONB nested metadata round-trip and conflict checks. Base branch composed with current `origin/dev` (`3f7831038152`) without migration renumbering. SIMULATED engineering test only; not real data, live validation, named human sign-off, or WP-90 completion.

---

## 3. Explicit Boundaries & Remaining Gaps (Unverified / Pending Human Ownership)

1. **`modules/sitescore/` intentionally untouched**: Per `source-consumer-map.json`, SiteScore greenfield site selection does not consume brownfield conversion events pending a separate product decision; leaving `modules/sitescore/` untouched avoids conflating greenfield scoring with brownfield conversion and avoids contention with WP-30 (`BRAND_TRANSFER`).
2. **Real H04 data not provided**: All end-to-end validation uses `SIMULATED` inputs from [SIMULATED_ASSUMPTIONS.md](SIMULATED_ASSUMPTIONS.md). Real ERP/Finance data replaces the JSON bundle through the exact same `load_conversion_bundle` / `FormatConversionService` path without code changes.
3. **Production acceptance not run**: besides the static DDL and Alembic `ScriptDirectory` checks, the `test_pg_*` regressions in `tests/integration/test_format_conversion.py` run the original `PostgresEngine`, `SqlFormatConversionRepository` and `FormatConversionService` against an isolated, disposable PostgreSQL 16 database upgraded through Alembic (`0031` -> `000038`). That is an offline engineering test on SIMULATED inputs; no shared, staging or production database was used, and production rollout remains a separate operational gate.
4. **Named Human Sign-offs pending**: Product Owner, ML Risk, Store Operations Lead, Finance / Real Estate Lead, and formal business acceptance remain open with the human owner.

---

## 4. Verification Commands & Receipts

Declared task verification commands (exact-head receipts recorded by `delivery_toolchain/git/task_verification.py` at the finalized PR head SHA):

- `git diff --check`
- `uv run pytest tests/integration/test_format_conversion.py -q`

Additional local regression checks verified prior to final commit:

- `uv run pytest tests/integration/test_format_conversion.py tests/ops/test_migration_backfill.py tests/domain/test_site_economics.py -q`
- `python -m ruff check <changed python files>`
- `python delivery_toolchain/governance/check_code_boundaries.py`
- `python delivery_toolchain/governance/check_requirement_members.py --show-dispositions`
