# Simulated Assumptions — FORMAT_CONVERSION (H04 Entry Basis)

- **Task**: `ODP-FORMAT-CONVERSION-IMPLEMENTATION-001`
- **Requirement**: `ODP-FR-SITE-001 / FORMAT_CONVERSION` (WP-31 Stage B)
- **Date**: 2026-12-01
- **Flag**: `SIMULATED` — **validated on simulated data only**
- **Entry Basis**: 2026-12-01 owner 蔡尚志 decision (transcribed by interactive Claude session; **not** the owner's formal signature) to proceed with clearly labeled `SIMULATED` inputs instead of waiting for real H04 operational/financial records.
- **Machine-Readable Bundle**: [simulated-conversion-events.json](simulated-conversion-events.json) (loaded through the exact same production `load_conversion_bundle` / `FormatConversionService` / `SqlFormatConversionRepository` / `SiteEconomicsSimulator.simulate_conversion` code path that real H04 data will use).

> [!WARNING]
> **SIMULATED INPUTS ONLY — NOT REAL DATA OR LIVE VALIDATION.**
> Every numeric parameter, transition event, and ramp curve below is an explicit engineering assumption flagged `SIMULATED`. No real store remodeling records, Finance asset depreciation schedules, or live ERP feeds were provided. Named human sign-offs (Product Owner, ML Risk, Store Operations Lead, Finance / Real Estate Lead, business acceptance) are **NOT** produced by agents and remain with the human owner.

---

## 1. Conversion Event Scope & Custodian Assumptions

| Parameter | Assumed Value | Rationale | Flag | Real-Data Replacement Path |
|---|---|---|---|---|
| `event_source` | `"simulated_store_ops_erp"` | Marks simulated origin explicitly in every persisted event row and triggers `SIMULATED_INPUTS_ONLY` risk flag in simulation output. | `SIMULATED` | Replace with authoritative H04 ERP/project system identifier (e.g., `"store_ops_erp"`) in ingested event payloads; zero code changes. |
| `event_source_version` | `"1.0.0-simulated"` | Versioned lineage marker matching contract schema v1.0.0. | `SIMULATED` | Replace with real producer schema version in event payload. |
| `custodian_role` (Scope & Playbook) | Store Operations Lead (events/downtime) & Finance / Real Estate Lead (Capex/residual/disposal) | Mirrors H04 §2.4 responsibility split documented in Stage A handoff. | `SIMULATED` | Confirm actual named custodian role in H04 response; no code change required. |
| `approved_by` | `null` | Agents MUST NOT forge human approval signatures. Remains `null` until real human approver is recorded on real events. | `SIMULATED` | Populate with verified human approver ID on real production events. |
| `allowed_format_transitions` | Any ordered pair `(from_format_code, to_format_code)` of distinct codes registered in `TargetFormatRegistry` (`ODAY_G3_COMPACT`, `ODAY_G2`, `ODAY_FLAGSHIP`) | Uses existing registered formats without inventing unregistered format codes; enforces `from_format_code != to_format_code`. | `SIMULATED` | Register additional legacy codes (e.g., `ODAY_G1`) in `TargetFormatRegistry` when H04 supplies them. |
| `simulated_tenant_id` | `11111111-1111-4111-8111-111111111111` | Deterministic UUID for reproducible offline integration tests. | `SIMULATED` | Real `core.tenants(tenant_id)` UUID in production database. |

---

## 2. Financial, Downtime & Ramp Parameter Table

| Case / Scope | Parameter | Assumed Value | Unit | Rationale | Flag | Real-Data Replacement Path |
|---|---|---|---|---|---|---|
| Case 1: `ODAY_G3_COMPACT` → `ODAY_FLAGSHIP` (`#case-1`) | `remodeling_capex` | `2,400,000` | TWD | Simulated full upgrade remodeling budget (demolition, utilities expansion, flagship fitout & equipment delta) for an existing store. | `SIMULATED` | Supply real Finance remodeling Capex in `FORMAT_CONVERSION` event payload. |
| Case 1 (`#case-1`) | `downtime_days` | `30` | calendar days | Mid-range of H04 §2.3.1 example (30–45 days) for major format expansion closure. | `SIMULATED` | Supply real Store Operations closure duration in event payload. |
| Case 1 (`#case-1`) | `residual_value` | `360,000` | TWD | Simulated salvage/reuse credit (~15% of remodeling scale) for recovered compact-format machines & fixtures. | `SIMULATED` | Supply real Asset Management salvage valuation (`0` if confirmed zero; `null` if unknown). |
| Case 1 (`#case-1`) | `disposal_cost` | `95,000` | TWD | Simulated demolition haul-away and non-salvageable fixture disposal cost. | `SIMULATED` | Supply real disposal contractor quote/actuals (`0` if confirmed zero; `null` if unknown). |
| Case 1 (`#case-1`) | `daily_baseline_revenue` | `14,500` | TWD/day | Simulated pre-conversion average daily revenue (~435,000 TWD/month) for an active compact urban store. | `SIMULATED` | Supply trailing N-month historical daily revenue from POS/ERP (`null` if unavailable). |
| Case 1 (`#case-1`) | `ramp_months` | `4` | months | Existing neighborhood customer base shortens post-conversion recovery compared to greenfield 7-month ramp. | `SIMULATED` | Supply Finance/Site Economics observed post-remodel ramp horizon. |
| Case 1 (`#case-1`) | `ramp_curve_id` | `"CONV-RAMP-UPGRADE-SIM-V1"` (`[0.65, 0.80, 0.92, 1.00]`) | monthly multipliers | Distinct from greenfield `RAMP-V1` (`[0.40, 0.55, 0.70, 0.82, 0.90, 0.96, 1.00]`) so brownfield ramp effect is independently verified. | `SIMULATED` | Register approved conversion `RampCurveSpec` in `ConversionRampCurveRegistry` via JSON config; zero code changes. |
| Case 2: `ODAY_FLAGSHIP` → `ODAY_G3_COMPACT` (`#case-2`) | `remodeling_capex` | `950,000` | TWD | Simulated downsize/reconfiguration budget (partitioning, compact layout fitout). | `SIMULATED` | Supply real Finance remodeling Capex in event payload. |
| Case 2 (`#case-2`) | `downtime_days` | `14` | calendar days | Shorter simulated closure for equipment removal and compact reconfiguration. | `SIMULATED` | Supply real closure duration in event payload. |
| Case 2 (`#case-2`) | `residual_value` | `480,000` | TWD | Higher simulated salvage/redeployment value from excess flagship machines transferred to other stores. | `SIMULATED` | Supply real Asset Management transfer/salvage credit. |
| Case 2 (`#case-2`) | `disposal_cost` | `65,000` | TWD | Simulated removal and minor reinstatement disposal cost. | `SIMULATED` | Supply real disposal cost. |
| Case 2 (`#case-2`) | `daily_baseline_revenue` | `24,000` | TWD/day | Simulated pre-conversion daily revenue for an existing flagship store. | `SIMULATED` | Supply trailing historical daily revenue. |
| Case 2 (`#case-2`) | `ramp_months` | `3` | months | Simulated faster stabilization after downsize reconfiguration. | `SIMULATED` | Supply observed downsize ramp duration. |
| Case 2 (`#case-2`) | `ramp_curve_id` | `"CONV-RAMP-DOWNSIZE-SIM-V1"` (`[0.75, 0.90, 1.00]`) | monthly multipliers | Distinct brownfield downsize curve loaded via `ConversionRampCurveRegistry`. | `SIMULATED` | Register approved conversion `RampCurveSpec` via JSON config. |
| Case 3: `ODAY_G3_COMPACT` → `ODAY_G2` (`#case-3`) | `remodeling_capex` | `1,650,000` | TWD | Simulated mid-tier upgrade remodeling budget for G3 Compact → G2 conversion. | `SIMULATED` | Supply real Finance remodeling Capex in event payload. |
| Case 3 (`#case-3`) | `downtime_days` | `21` | calendar days | Simulated 3-week closure for G2 conversion. | `SIMULATED` | Supply real closure duration. |
| Case 3 (`#case-3`) | `residual_value` | `320,000` | TWD | Simulated old-asset salvage/trade-in value. | `SIMULATED` | Supply real salvage value. |
| Case 3 (`#case-3`) | `disposal_cost` | `85,000` | TWD | Simulated disposal/demolition cost. | `SIMULATED` | Supply real disposal cost. |
| Case 3 (`#case-3`) | `daily_baseline_revenue` | `14,500` | TWD/day | Simulated pre-conversion daily revenue for compact store. | `SIMULATED` | Supply historical daily revenue. |
| Case 3 (`#case-3`) | `ramp_months` / `ramp_curve_id` | `4` / `"CONV-RAMP-UPGRADE-SIM-V1"` | months / multipliers | Same simulated upgrade ramp curve loaded via production registry. | `SIMULATED` | Supply approved conversion ramp curve. |
| Case 4: Planned / Incomplete (`#case-4`) | `residual_value`, `disposal_cost`, `daily_baseline_revenue`, `ramp_months`, `ramp_curve_id` | `null` | — | Explicitly exercises null != zero unquantified handling (no zero substitution, no greenfield ramp fallback). | `SIMULATED` | Real planned events with missing fields follow identical unquantified flagging until H04/ERP fills them. |
| Controlled Operating Baseline (Tests) | `monthly_base_rent`, `area_ping`, `rent_free_months` | `95,000` TWD/mo (`FLAGSHIP` 45 ping) / `45,000` TWD/mo (`G3_COMPACT` 18 ping) / `65,000` TWD/mo (`G2` 25 ping), `rent_free_months = 0` | TWD/mo, ping, months | Existing brownfield lease parameters used to run end-to-end deterministic simulations. | `SIMULATED` | Supplied from store's actual lease / `SiteOperatingParameters` in production. |

---

## 3. Production Code Path Equivalence

No simulated values above are hardcoded in `modules/site_economics/` or `shared/infrastructure/persistence/`.
Every value in [simulated-conversion-events.json](simulated-conversion-events.json) enters the system through:

1. `load_conversion_bundle(path)` → parses `RampCurveSpec` (via `parse_conversion_ramp_curve`; `monthly_multipliers` must be explicit, never defaulted to greenfield) and `FormatConversionEvent` records.
2. `FormatConversionService.register_ramp_curve(curve)` → registers curves into `ConversionRampCurveRegistry` (starts empty; never defaults to greenfield `RAMP-V1`).
3. `FormatConversionService.ingest_event(event)` → validates contract + `TargetFormatRegistry` membership and writes idempotently via `SqlFormatConversionRepository` (`store_format_conversions` / `core.store_format_conversions`).
4. `FormatConversionService.simulate_event(event, operating_params)` → delegates to `SiteEconomicsSimulator.simulate_conversion(ConversionSimulationInput)`.

Replacing [simulated-conversion-events.json](simulated-conversion-events.json) with a real H04 JSON export or ERP producer requires **zero code changes**.
