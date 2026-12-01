# ODP-BRAND-TRANSFER-IMPLEMENTATION-001 — Brand Transfer Observation, Freshness & SiteScore Consumption

- **Task ID**: `ODP-BRAND-TRANSFER-IMPLEMENTATION-001`
- **Owner**: `Claude2` (reassigned from `Antigravity` after review churn on 2026-12-01)
- **Reviewer**: `Codex`
- **Base Branch / Commit**: `dev` (`206dca5b8`)
- **Decision Basis**:
  - `D16` (`docs/plans/ODP_HUMAN_DECISIONS_EXECUTION_PLAN_2026-09-08.md` §2.3, §6 WP-30)
  - Phase A handoff (`docs/evidence/human-decisions/ODP-BRAND-TRANSFER-CONTRACT-PREP-001/implementation-handoff.md`)
  - Brand classification preservation dependency (`ODP-BRAND-CLASSIFICATION-SYNC-PRESERVATION-001`, merged PR #1344)
  - 2026-12-01 owner 蔡尚志 decision (transcribed by interactive Claude session; not the owner's signature) authorizing Phase B implementation and end-to-end validation on clearly labeled **SIMULATED** inputs while real H03 data is unavailable.

> [!WARNING]
> **VALIDATED ON SIMULATED DATA ONLY.**
> This engineering delivery validates the observation schema, ingestion, persistence, freshness/sample/classification gates, and SiteScore consumption **on deterministic simulated inputs only**.
> - Real H03 cross-brand transfer data has **NOT** been provided.
> - External sources have **NOT** been enabled; no secrets or production systems were accessed.
> - Live / production capability is **NOT** validated.
> - Named human sign-offs (**Product Owner**, **ML Risk**, **Data Platform / Commercial Strategy source owner**, and **business acceptance**) are **NOT** produced by agents and remain with the owner.
> - Governance manifest disposition for `ODP-FR-SITE-001 / BRAND_TRANSFER` intentionally remains `BLOCKED_BY_EVIDENCE` until real H03 data and named sign-offs arrive (centralized in WP-90).

---

## 1. Deliverables & Architecture

| Layer | File(s) | Responsibility |
|---|---|---|
| **PostgreSQL Migration (Alembic `0030`)** | [`infra/db/migrations/000037_brand_transfer_observations.sql`](../../../../infra/db/migrations/000037_brand_transfer_observations.sql), [`infra/db/migrations/versions/0030_brand_transfer_observations.py`](../../../../infra/db/migrations/versions/0030_brand_transfer_observations.py) | Reversible DDL for `core.brand_transfer_observations` with FK to `core.tenants` / `core.brands`, `source_brand_id <> target_brand_id`, nullable measurement columns (no hardcoded `0.15`/`1.0` defaults), `data_origin IN ('measured', 'simulated')`, and tenant-scoped indexes. |
| **SQLite Durable Mirror** | [`infra/db/migrations/000037_brand_transfer_observations_sqlite.sql`](../../../../infra/db/migrations/000037_brand_transfer_observations_sqlite.sql), [`shared/infrastructure/persistence/engine.py`](../../../../shared/infrastructure/persistence/engine.py) | Engine-neutral SQLite table bootstrap mirror for restart-durable local/CI verification. |
| **Domain Contract & Gates** | [`modules/sitescore/domain/brand_transfer.py`](../../../../modules/sitescore/domain/brand_transfer.py) | `BrandTransferObservation` (v1.0.0), `BrandTransferPolicy`, `BrandTransferState` (`valid`, `observed_zero`, `missing`, `stale`, `insufficient_sample`, `invalid_classification`, `invalid_denominator`), `BrandTransferEvaluation`, Wilson 95% CI `compute_transfer_confidence`, composite `compute_data_quality_score`, point-in-time & freshness & sample & denominator-policy & brand-classification gates, and unified JSON loader. |
| **Persistence Repositories** | [`shared/infrastructure/persistence/brand_transfer.py`](../../../../shared/infrastructure/persistence/brand_transfer.py), [`shared/infrastructure/persistence/factory.py`](../../../../shared/infrastructure/persistence/factory.py) | `InMemoryBrandTransferObservationRepository` and `DurableBrandTransferObservationRepository` (SQLite & PostgreSQL via `search_path`), tenant-isolated queries, atomic tenant-equality conditional upserts (`ON CONFLICT(observation_id) DO UPDATE ... WHERE tenant_id = excluded.tenant_id` with `rowcount == 1` check), wired into `PersistenceBundle.brand_transfer_repository`, `brand_transfer_ingestion_service()`, and `brand_transfer_resolver()`. |
| **Ingestion & Resolution** | [`modules/sitescore/application/brand_transfer.py`](../../../../modules/sitescore/application/brand_transfer.py) | `BrandTransferIngestionService` (validates contract, statistical denominator policy, tenant ownership, and live `core.brands.brand_type` binding; computes `source_sha`, statistical confidence, and quality; persists atomically; emits `BrandTransferIngestionReceipt`) and `BrandTransferFeatureResolver` (resolves tenant-scoped observations and enriches `SiteScoreFeatureInput`). |
| **SiteScore Consumer & Actual Entry Points** | [`modules/sitescore/domain/scoring.py`](../../../../modules/sitescore/domain/scoring.py), [`modules/sitescore/application/reporting.py`](../../../../modules/sitescore/application/reporting.py), [`modules/sitescore/workers/scoring_worker.py`](../../../../modules/sitescore/workers/scoring_worker.py), [`modules/sitescore/application/intake_score_worker.py`](../../../../modules/sitescore/application/intake_score_worker.py) | Automatically wires durable `BrandTransferFeatureResolver` across `SiteScoreReportService`, `run_sitescore_reports`, `SiteScoreScoringWorker`, `run_sitescore_batch_score`, `handle_intake_score`, and `create_sitescore_router`; always revalidates against requested `as_of`, tenant/target, freshness/sample bounds, and live classifications (no pre-filled caller state bypass); passes validated `brand_transfer_*` fields in `to_sitescore_model_row` and applies the agreed monotonic uplift in both POC and production model paths (guarding against double-counting when model metadata declares native `brand_transfer_ratio` consumption); fails closed without synthetic `0.15`/`1.0` defaults and propagates `brand_transfer_simulated_input` + `SIMULATED_VALIDATION_NOTICE`. |
| **Target Brand Binding** | [`modules/sitescore/application/brand_transfer.py`](../../../../modules/sitescore/application/brand_transfer.py) (`BrandTransferFeatureResolver.bind_target_brand`) | Canonical candidates (`CandidateSite`, `feature_from_candidate`, `ScoreAttempt.features`) record only `target_format_code`. The resolver binds the target brand from the tenant's current store master (`stores.brand_id` + `stores.store_format_code`, `is_current`), restricted to live same-tenant `owned`/`franchise` brands, and uses it only when unique. Absent, ambiguous, out-of-scope, or conflicting bindings fail closed: every caller-supplied brand-transfer field is dropped and the report records `unmodelled_brand_transfer` with no uplift. |
| **Simulated Assumptions & Dataset** | [`SIMULATED_ASSUMPTIONS.md`](SIMULATED_ASSUMPTIONS.md), [`simulated_brand_transfer_observations.json`](simulated_brand_transfer_observations.json) | Explicit `SIMULATED`-flagged assumption table (parameter, assumed value, rationale, flag) and deterministic JSON dataset loaded through the exact same production `BrandTransferIngestionService.ingest_file(...)` code path that real `data_origin="measured"` feeds will later use without code changes. |
| **Integration & Regression Tests** | [`tests/integration/test_brand_transfer_observations.py`](../../../../tests/integration/test_brand_transfer_observations.py), [`tests/ops/test_migration_backfill.py`](../../../../tests/ops/test_migration_backfill.py), [`tests/governance/test_site001_disposition.py`](../../../../tests/governance/test_site001_disposition.py) | End-to-end persistence/restart, counterfactual SiteScore sensitivity, 4-state absence disambiguation, tenant isolation, brand classification binding, real-data swap parity, and Alembic `0030` manifest verification. |

---

## 2. Handoff Compliance & Prohibition Checklist

Per [`ODP-BRAND-TRANSFER-CONTRACT-PREP-001/implementation-handoff.md`](../ODP-BRAND-TRANSFER-CONTRACT-PREP-001/implementation-handoff.md) §3.1, §4 and [`human-input-request-H03.md`](../ODP-BRAND-TRANSFER-CONTRACT-PREP-001/human-input-request-H03.md) §3:

- **Synthetic `brand_transfer_view.sql` NOT wired**: `modules/sitescore/domain/scoring.py` does not reference `brand_transfer_view` and never falls back to `0.15` or `1.0`. Enforced by `tests/governance/test_site001_disposition.py`.
- **Four data-absence states disambiguated**:
  - `observed_zero` (`transfer_ratio = 0.0`, `sample_size >= 30`, fresh) → eligible valid zero, positive sample-derived confidence, zero revenue uplift, no missing-data warning.
  - `missing` (absent cell or `transfer_ratio = null`) → fail-closed (`unmodelled_brand_transfer`), `transfer_ratio = None`, degraded confidence.
  - `stale` (`freshness_days > staleness_threshold_days`) → excluded by freshness gate (`stale_brand_transfer_observation`), `transfer_ratio = None`, degraded confidence.
  - `insufficient_sample` (`sample_size < min_sample_size` or `null`) → excluded (`insufficient_brand_transfer_sample`), `confidence = None`, degraded site confidence.
  - Plus `invalid_classification` when live `core.brands.brand_type` drifts or violates cross-brand scope, and `invalid_denominator` when `denominator_definition` does not match the active `BrandTransferPolicy`.
- **Anti-default guarantees**: `confidence` is computed via 95% Wilson binomial precision (capped `< 1.0`, `None` below `min_sample_size`); `data_quality_score` is computed from sample coverage, recency, and method reliability (capped `< 1.0`).
- **Multi-tenant & point-in-time boundaries**: Observations are strictly scoped by `tenant_id`; cross-tenant brand references fail closed at ingestion; atomic conditional upserts prevent simultaneous same-ID cross-tenant overwrites; future-dated windows/ingests cannot leak into earlier `as_of` evaluations; pre-filled or forged caller states are revalidated against live classifications, freshness, and sample bounds.
- **Shared contract boundary** (`BrandTransferObservation`): `contract_version` is required and must be in `SUPPORTED_BRAND_TRANSFER_CONTRACT_VERSIONS` (`{"1.0.0"}`); an unknown sample size stays `NULL` (never replaced by `denominator_count`) and resolves `insufficient_sample`; `denominator_count = 0` cannot carry `transfer_ratio`/`transfer_volume`, and `transfer_volume <= denominator_count`. The two denominator rules are also storage `CHECK` constraints in both migrations.
- **One effective prediction origin**: `SiteScoreReportService.infer_candidates` resolves `prediction_origin_time or now` once and uses it for brand-transfer enrichment, model rows, report scoring and (via `SiteScoreExecution.prediction_origin_time`) persistence; `to_sitescore_model_row` defaults to inference time, never the older snapshot time.
- **Schema gate**: the resolver is composed (by `PersistenceBundle.brand_transfer_resolver()` and by `SiteScoreReportService`'s default wiring) only when the `brand_transfer_observations` relation exists (`brand_transfer_schema_available`). Before Alembic `0030` is applied, SiteScore records `unmodelled_brand_transfer` (no uplift) instead of failing every scoring job on a missing table. This was found by the native-SQL intake delivery suite, whose fixture applies only the intake migrations.
- **No shortcuts or forged authority**: No waivers, no external source activation, no secrets read, no production connections, no forged human/ops signatures.

---

## 3. Verification Scope & Remaining Gaps

### Declared Verification Commands
- `git diff --check`
- `uv run pytest tests/integration/test_brand_transfer_observations.py -q`

Exact-head verification receipts are generated and bound to the final PR commit SHA via `delivery_toolchain/git/task_verification.py run --task-id ODP-BRAND-TRANSFER-IMPLEMENTATION-001` before review submission.

### Review Round 2 Repairs (Claude2, 2026-12-01)
| Codex finding (PR #1802 @ `3b43c8b6b`) | Repair | Regression |
|---|---|---|
| P1 canonical candidate scoring never supplies the target brand | Store-master format binding in `BrandTransferFeatureResolver.bind_target_brand`, applied to every feature by `SiteScoreReportService`; default and bundle resolvers carry `DurableStoreRepository` | `test_actual_sitescore_entrypoints_resolve_brand_transfer_without_manual_injection` (real `ScoreAttempt` hydrated from the stored candidate, no hand-filled brand), `test_candidate_target_brand_binds_from_store_format_master_and_fails_closed` |
| P1 omitted origin leaks stale observation into native model | One effective origin per execution (see above) | `test_omitted_prediction_origin_uses_one_effective_origin_for_model_and_report` |
| P2 `sample_size = null` fabricated from denominator | Fallback removed from the shared parser | `test_observation_contract_boundary_rejects_fabricated_sample_zero_denominator_and_unknown_version` (nested and flat input) |
| P2 zero denominator bypasses consistency check | Contract rejection + storage `CHECK` | same test (parser, ingestion and raw repository write) |
| P2 contract version unenforced | Explicit supported-version set; version required | same test |

Each regression was confirmed to fail against `3b43c8b6b` and pass on the repaired head (offline A/B, simulated data only).

### Review Round 3 Repairs (Claude2, 2026-12-01)
| Codex finding (PR #1802 @ `7ac3caaf4`) | Repair | Regression |
|---|---|---|
| P1 SIMULATED provenance stops at `report.warnings`; the UI scorecard shows the positive signal with no notice | `_factors` appends `SIMULATED_VALIDATION_NOTICE` to `key_negative_factors` whenever the resolved transfer is simulated. The existing `NetworkScoringService._scorecard_from_report` already copies those factors into the visible `risks` / `conditions`, so no second projection path is added | `test_simulated_provenance_reaches_the_visible_scorecard_projection` (actual ingestion → report → existing scorecard projection); measured parity test asserts the notice is absent |
| P2 no-resolver path (observation schema absent) keeps caller-filled transfer fields | `SiteScoreReportService._enrich_brand_transfer` now drops every transfer field via `SiteScoreFeatureInput.without_brand_transfer()` when no resolver exists | `test_schema_absent_service_boundary_drops_prefilled_caller_transfer_fields` (dataclass and mapping input; forged M12 equals baseline) |
| P2 `store_context.store_id` not bound to tenant/brand/format; store-scoped data widened to area scope | Ingestion verifies the store through the existing store repository (current, same tenant, operated by the target brand, consistent format; format filled from store master). Resolution consumes store-scoped observations only for the candidate's `target_format_code` and re-checks the store is still current/same-tenant/target-brand; unknown format never widens | `test_store_scoped_observation_is_bound_to_tenant_brand_and_format`; `test_candidate_target_brand_binds_from_store_format_master_and_fails_closed` now expects an ODAY_G2-scoped observation to be MISSING for an unoperated format |

The UI-projection and schema-absent regressions were confirmed to fail with the two pre-repair source files restored (offline A/B); the store-scope regression cannot run against the pre-repair signature. All of this is SIMULATED/OFFLINE evidence only.

### Related Regressions Run Locally (Simulated/Offline Scope)
- `tests/integration/test_brand_transfer_observations.py`
- PostgreSQL (local `postgis/postgis:16-3.5` container via `INTAKE_TEST_DATABASE_URL`): `tests/integration/test_operator_canonical_wiring.py`, `tests/integration/test_sitescore_execution_api_composition.py`, `tests/integration/test_sitescore_execution_postgresql.py`, `tests/integration/test_intake_score_delivery_postgresql.py`, `tests/integration/test_intake_score_lifecycle_postgresql.py`
- `tests/integration/test_sitescore_decision.py`
- `modules/sitescore/tests/`
- `tests/governance/test_site001_disposition.py`
- `tests/ops/test_migration_backfill.py`
- `tests/domain/test_canonical_measurement_nullable.py`
- `tests/unit/test_network_sitescore_scalar_semantics.py`
- `ruff check` on all modified/new Python files
- `delivery_toolchain/governance/check_code_boundaries.py`

### Explicitly Unfinished / Remaining Real-Data & Governance Items
1. **Real H03 data source & custody**: Awaiting real external/internal cross-brand transfer source identification, contract, and legal/privacy authorization.
2. **dbt `brand_transfer_view.sql` cutover**: `pipelines/dbt/` is outside this task's `owned_paths`; rewriting `brand_transfer_view.sql` to query `core.brand_transfer_observations` belongs to the dbt/data-platform follow-up once real data lands.
3. **Live PostgreSQL & production validation**: Not executed in this offline simulated-input delivery.
4. **Named human sign-offs & WP-90 manifest update**: Product Owner, ML Risk, Source Owner, and business acceptance remain with the human owner; `ODP-FR-SITE-001 / BRAND_TRANSFER` stays `BLOCKED_BY_EVIDENCE` until real data and sign-offs are recorded.
