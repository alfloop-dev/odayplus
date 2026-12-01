# Brand Transfer — Simulated Assumptions Table (H03 Entry Basis)

- **Task ID**: `ODP-BRAND-TRANSFER-IMPLEMENTATION-001`
- **Validation Scope**: **SIMULATED DATA ONLY — NOT REAL-DATA OR LIVE VALIDATION**
- **Decision Basis**: 2026-12-01 owner 蔡尚志 decision (transcribed by interactive Claude session; not the owner's signature) authorizing implementation and end-to-end validation on clearly labeled simulated inputs because real H03 cross-brand transfer data is not yet available.
- **Production-Path Parity**: Every simulated observation in [`simulated_brand_transfer_observations.json`](simulated_brand_transfer_observations.json) is loaded through the exact same production code path (`BrandTransferIngestionService.ingest_file` → `DurableBrandTransferObservationRepository` → `BrandTransferFeatureResolver` → `SiteScoreReportService` / `score_sites`) that real `data_origin="measured"` feeds will later use. Replacing simulated data with real H03 feeds requires **zero code changes**.
- **Named Human Sign-Offs**: Product Owner, ML Risk, Data Platform / Commercial Strategy source-custody sign-off, and business acceptance are **NOT produced by agents** and remain with the owner.

> [!WARNING]
> **VALIDATED ON SIMULATED DATA ONLY.** Real cross-brand transfer data (H03) has **NOT** been provided, external sources have **NOT** been enabled, and live/production capability has **NOT** been validated. Do not present these simulated assumptions or test results as real-data confirmation or human approval.

---

## Explicit Simulated Assumptions Table

| Parameter | Assumed Value | Rationale | Flag |
|---|---|---|---|
| `source_reference` | `simulated://odp/h03-brand-transfer-panel/v1` | Deterministic placeholder reference matching the canonical `lineage.source_reference` contract until a real H03 provider contract / dataset version is supplied. | `SIMULATED` |
| `source_custodian` | `Market Intelligence Lead (SIMULATED_CUSTODY_PLACEHOLDER)` | Records custody attribution per H03-Q2 without forging a named human sign-off or real source owner approval. | `SIMULATED` |
| `data_origin` | `"simulated"` | Explicit provenance discriminator persisted in `core.brand_transfer_observations.data_origin`, surfaced on ingestion receipts, `BrandTransferEvaluation`, and `SiteScoreReport` (`brand_transfer_simulated_input` warning + `SIMULATED_VALIDATION_NOTICE`). Real feeds pass `"measured"`. | `SIMULATED` |
| `cross_brand_usable_scope` | `source_brand_type ∈ {competitor, external, franchise, owned}`, `target_brand_type ∈ {owned, franchise}`, `source_brand_id ≠ target_brand_id` | Allows cross-brand customer capture into ODay owned/franchise formats while enforcing `source_brand_id ≠ target_brand_id` and rejecting competitor-as-target scoring. | `SIMULATED` |
| `target_brand_binding` | Unique current store in the tenant's store master (`stores.store_format_code = candidate target_format_code`) whose brand is a live `owned`/`franchise` brand of the same tenant | Candidate records carry only a target format. Absent, ambiguous, out-of-scope, or conflicting bindings fail closed (unmodelled, no uplift). The rule needs owner confirmation together with H03; the store master itself is existing canonical data, not a simulated table. | `SIMULATED` |
| `contract_version` | Required; only `1.0.0` accepted | Phase A contract lists `contract_version` as required; unknown versions are rejected instead of being read with v1 semantics. | `SIMULATED` |
| `zero_denominator` | `denominator_count = 0` may not carry `transfer_ratio` / `transfer_volume`; `transfer_volume <= denominator_count` | A fraction over an empty population is undefined; enforced in the shared contract and as storage `CHECK` constraints. | `SIMULATED` |
| `brand_classification_binding` | Strict match against `core.brands.brand_type` (preserved by `ODP-BRAND-CLASSIFICATION-SYNC-PRESERVATION-001`) | Both ingestion and SiteScore evaluation bind `source_brand_type` / `target_brand_type` to live `core.brands.brand_type` under the same `tenant_id`; drift or cross-tenant references fail closed. | `SIMULATED` |
| `denominator_definition` | `"active_source_brand_customers"` | Defines `transfer_ratio = transfer_volume / denominator_count` as the fraction of active source-brand customers in the cell/window observed transferring to the target brand (H03-Q5); enforced at ingestion (`BRAND_TRANSFER_INCOMPATIBLE_DENOMINATOR`) and evaluation (`invalid_denominator`). | `SIMULATED` |
| `observation_window` | Monthly (`granularity = "monthly"`, 30-day window; policy bounds `7..365` days) | Mirrors Phase A `contract-draft.json` default monthly aggregation while enforcing `observation_window_end >= observation_window_start` and point-in-time non-future checks. | `SIMULATED` |
| `minimum_sample_size` | `30` observations (`min_sample_size = 30`) | Prevents low-count noise from producing usable ratios or high confidence. Observations with `sample_size < 30` (or `null`; an unknown sample is never replaced by `denominator_count`) evaluate as `insufficient_sample`, invalidate `confidence = null`, and are excluded from scoring. | `SIMULATED` |
| `staleness_threshold_days` | `90` days (`staleness_threshold_days = 90`) | Aligns with Phase A `contract-draft.json` default and `SITESCORE_FEATURE_MAX_AGE = 90 days`. Observations with `freshness_days > 90` evaluate as `stale` and are excluded from scoring. | `SIMULATED` |
| `measurement_method` | `"receipt_panel"` / `"loyalty_crossover"` / `"pos_transaction_matching"` | Exercises real-contract method vocabulary and reliability weights (`0.85` / `0.90` / `0.88`) in `compute_data_quality_score` without ever defaulting quality to `1.0`. | `SIMULATED` |
| `confidence_computation` | 95% Wilson binomial interval precision (`compute_transfer_confidence`, bounded `[0.05, 0.98]`, `None` below `min_sample_size`) | Ensures confidence is strictly sample-derived, increases with sample size, and is never hardcoded to `1.0`. | `SIMULATED` |
| `data_quality_score_computation` | Weighted composite: `0.40 * sample_coverage + 0.35 * recency + 0.25 * method_reliability` (capped at `0.95`) | Reflects sample coverage, freshness recency, and method reliability; never hardcoded to `1.0`. | `SIMULATED` |
| `sitescore_revenue_weight` | `BRAND_TRANSFER_REVENUE_WEIGHT = 0.25` (`mature_revenue * (1 + 0.25 * transfer_ratio)`) | Bounded deterministic sensitivity for counterfactual testing: `observed_zero` (`0.0`) adds `0%`, positive eligible transfer scales mature revenue monotonically, and missing/stale/insufficient adds `0%` (never `0.15`). | `SIMULATED` |
| `sitescore_absence_confidence_factors` | `missing: 0.85`, `insufficient_sample: 0.80`, `stale: 0.78`, `invalid_classification: 0.75`, `invalid_denominator: 0.75`; eligible `valid`/`observed_zero`: `0.85 + 0.15 * bt_confidence` | Fail-closed degradation: absent, stale, insufficient, invalid-classification, or incompatible-denominator observations strictly reduce confidence below measured fresh observations and never yield `1.0` certainty. | `SIMULATED` |
| `training_eligibility_for_simulated` | `is_training_eligible = False` when `data_origin == "simulated"` | Simulated records may exercise end-to-end scoring validation per the 2026-12-01 decision, but are never marked eligible for production ML model training. | `SIMULATED` |

---

## Deterministic Simulated Dataset Scenarios

Loaded from [`simulated_brand_transfer_observations.json`](simulated_brand_transfer_observations.json) (reference evaluation date: `2026-11-30T12:00:00Z`):

| Scenario | Cell (`geo_cell_id`) | Ratio | Sample | Window End | Expected State | Flag |
|---|---|---|---|---|---|---|
| High transfer | `8926308280fffff` | `0.32` (`80 / 250`) | `250` | `2026-11-15` (15d) | `valid` | `SIMULATED` |
| Moderate transfer | `8926308281fffff` | `0.12` (`24 / 200`) | `200` | `2026-11-15` (15d) | `valid` | `SIMULATED` |
| Multi-source aggregation | `8926308282fffff` | `0.25` (n=200) + `0.05` (n=100) → weighted `0.183333` | `300` | `2026-11-15` (15d) | `valid` | `SIMULATED` |
| Observed zero | `8926308283fffff` | `0.0` (`0 / 160`) | `160` | `2026-11-15` (15d) | `observed_zero` | `SIMULATED` |
| Stale observation | `8926308284fffff` | `0.40` (`80 / 200`, excluded) | `200` | `2026-07-01` (152d > 90d) | `stale` | `SIMULATED` |
| Insufficient sample | `8926308285fffff` | `0.45` (`5 / 11`, excluded) | `11` (< 30) | `2026-11-15` (15d) | `insufficient_sample` | `SIMULATED` |
| Missing ratio | `8926308286fffff` | `null` | `100` | `2026-11-15` (15d) | `missing` | `SIMULATED` |
| Tenant B isolation | `8926308280fffff` (Tenant B) | `0.85` (`170 / 200`) | `200` | `2026-11-15` (15d) | `valid` (Tenant B only; never visible to Tenant A) | `SIMULATED` |

---

## Replacement Path When Real H03 Data Arrives

1. Obtain real H03 source contract, custody approval, statistical definitions, and legal/privacy clearance from the named human owners.
2. Export real observations conforming to `BRAND_TRANSFER_CONTRACT_VERSION = "1.0.0"` with `lineage.data_origin = "measured"` and real `source_reference` / `source_custodian`.
3. Ingest via the exact same `BrandTransferIngestionService.ingest_file(...)` or `ingest_records(...)` path into `core.brand_transfer_observations`.
4. Confirm `SiteScoreReport.brand_transfer_data_origin == "measured"` and `brand_transfer_simulated_notice is None`.
5. Only after real-data verification and named human sign-offs should WP-90 update `ODP-FR-SITE-001` governance disposition.
