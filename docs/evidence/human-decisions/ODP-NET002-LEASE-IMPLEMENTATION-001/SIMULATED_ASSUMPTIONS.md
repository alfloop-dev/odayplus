# SIMULATED_ASSUMPTIONS — ODP-NET002-LEASE-IMPLEMENTATION-001

> [!WARNING]
> **SIMULATED DATA ONLY — NOT REAL-DATA OR LIVE VALIDATION.**
> All lease windows, termination penalties, restoration estimates, deposits, and candidate site opening windows in this table and in [`pilot_simulated_leases.json`](pilot_simulated_leases.json) are deterministic **SIMULATED** pilot inputs authorized under the 2026-12-01 owner 蔡尚志 decision (transcribed by the interactive Claude session; not the owner's formal signature).
> Real H05 lease data has **NOT** been provided. Named human sign-offs (Product Owner, ML Risk, business acceptance, Real Estate Finance / Store Ops) are **NOT** produced by agents and remain with owner 蔡尚志.

## Production Code Path Parity

The simulated dataset [`pilot_simulated_leases.json`](pilot_simulated_leases.json) is loaded into the canonical `store_leases` / `candidate_site_lease_terms` SQL tables (PostgreSQL `core.store_leases` / `expansion.candidate_site_lease_terms` via migration `000037_core_store_leases.sql`, SQLite mirror `000037_core_store_leases_sqlite.sql`) through `NetPlanService.load_lease_dataset(...)` and `DurableNetPlanRepository`. When real H05 exports arrive, replacing the simulated rows with authoritative records (`is_simulated=false`, `source_system="ERP_SAP"` / `"CLM_DOCTRACK"`, `source_feed_id="PARTNER_FEED_EXPANSION"` / `"ASSISTED_INTAKE_VERIFIED"`) requires **zero code changes**.

## Planning Window Assumptions

| Parameter | Assumed Value | Rationale | Flag |
|---|---|---|---|
| `planning_horizon` | `2026Q4` (`2026-10-01` .. `2026-12-31`) | Matches Stage 32A (`ODP-NET002-LEASE-CONTRACT-PREP-001`) acceptance horizon | `SIMULATED` |
| `evaluation_date` | `2026-10-01` | Start of Q4 planning horizon; allows deterministic window evaluation | `SIMULATED` |
| `max_overlap_days` | `60` days | Standard dual-side MOVE overlap ceiling from `solver-acceptance-matrix.md` §2 | `SIMULATED` |
| `money_scale` (CP-SAT) | `100` (TWD cents) | Aligns integer CP-SAT scaling with 2-decimal rounded MIP lease costs | `SIMULATED` |

## Pilot Store Lease Assumptions (5 Pilot Stores)

| Store ID | Parameter | Assumed Value | Rationale | Flag |
|---|---|---|---|---|
| `STR-TPE-001` | `lease_start_date` / `lease_expiry_date` | `2022-01-01` / `2027-12-31` | Active urban flagship lease mid-term; exercises early break & MOVE overlap | `SIMULATED` |
| `STR-TPE-001` | `monthly_rent` / `deposit_amount` | `120,000` / `360,000` TWD | Typical 3-month deposit urban laundromat storefront | `SIMULATED` |
| `STR-TPE-001` | `break_clause_allowed` / `break_notice_months` | `true` / `3` months | Allows early termination inside 92-day Q4 horizon (`2026-12-30 <= 2026-12-31`) | `SIMULATED` |
| `STR-TPE-001` | `early_termination_penalty` / `restoration_cost_estimate` | `240,000` / `150,000` TWD | Measured 2-month penalty + reinstatement cost (`PENALTY_REQUIRED`, total `390,000`) | `SIMULATED` |
| `STR-TPE-001` | `renewal_option_flag` / `landlord_consent_status` / `alteration_permitted` | `true` / `APPROVED` / `true` | Permits KEEP, IMPROVE, MOVE, and penalized EXIT | `SIMULATED` |
| `STR-KHH-002` | `lease_start_date` / `lease_expiry_date` | `2021-06-01` / `2026-10-15` | Naturally expires inside `2026Q4`; exercises `TC-LEASE-01` measured-zero EXIT | `SIMULATED` |
| `STR-KHH-002` | `monthly_rent` / `deposit_amount` | `85,000` / `255,000` TWD | Typical regional store rent with 3-month deposit | `SIMULATED` |
| `STR-KHH-002` | `early_termination_penalty` / `restoration_cost_estimate` | `0.0` / `0.0` TWD | Measured zero penalty and zero restoration (`FEASIBLE`, distinct from `null`) | `SIMULATED` |
| `STR-KHH-002` | `renewal_option_flag` / `landlord_consent_status` / `alteration_permitted` | `true` / `APPROVED` / `false` | Allows renewal KEEP and zero-cost EXIT; forbids IMPROVE (`INFEASIBLE_LANDLORD`) | `SIMULATED` |
| `STR-TXG-003` | `lease_start_date` / `lease_expiry_date` | `2024-03-01` / `2029-02-28` | Active mid-term lease with missing financial exit terms | `SIMULATED` |
| `STR-TXG-003` | `monthly_rent` / `deposit_amount` | `95,000` / `285,000` TWD | Mid-market rent baseline | `SIMULATED` |
| `STR-TXG-003` | `break_clause_allowed` / `break_notice_months` | `true` / `2` months | Break clause exists, isolating missing-penalty fail-closed behavior | `SIMULATED` |
| `STR-TXG-003` | `early_termination_penalty` / `restoration_cost_estimate` | `null` / `null` | Exercises `TC-LEASE-02`: unmeasured exit terms trigger `UNMEASURED` fail-closed (never `0.0`) | `SIMULATED` |
| `STR-TXG-003` | `renewal_option_flag` / `landlord_consent_status` / `alteration_permitted` | `true` / `APPROVED` / `true` | Permits KEEP and IMPROVE while blocking EXIT and MOVE | `SIMULATED` |
| `STR-NTPC-004` | `lease_start_date` / `lease_expiry_date` | `2023-07-01` / `2029-06-30` | Multi-year lease remaining (~3 years left) | `SIMULATED` |
| `STR-NTPC-004` | `monthly_rent` / `deposit_amount` | `140,000` / `420,000` TWD | High-traffic suburban flagship rent | `SIMULATED` |
| `STR-NTPC-004` | `break_clause_allowed` / `break_notice_months` | `true` / `2` months | Allows early break inside Q4 horizon | `SIMULATED` |
| `STR-NTPC-004` | `early_termination_penalty` / `restoration_cost_estimate` | `500,000` / `100,000` TWD | Exercises `TC-LEASE-03`: high exit cost (`600,000`) crowds out constrained capital budget | `SIMULATED` |
| `STR-NTPC-004` | `renewal_option_flag` / `landlord_consent_status` / `alteration_permitted` | `true` / `APPROVED` / `true` | Allows KEEP fallback when budget cannot cover EXIT penalty | `SIMULATED` |
| `STR-TNN-005` | `lease_start_date` / `lease_expiry_date` | `2025-01-01` / `2028-12-31` | Locked multi-year lease with landlord refusal | `SIMULATED` |
| `STR-TNN-005` | `monthly_rent` / `deposit_amount` | `75,000` / `225,000` TWD | Smaller secondary-city store rent | `SIMULATED` |
| `STR-TNN-005` | `break_clause_allowed` / `break_notice_months` | `false` / `6` months | Prohibits early termination (`INFEASIBLE_LANDLORD` for EXIT and MOVE) | `SIMULATED` |
| `STR-TNN-005` | `early_termination_penalty` / `restoration_cost_estimate` | `300,000` / `80,000` TWD | Even with measured numbers, `break_clause_allowed=false` blocks early EXIT | `SIMULATED` |
| `STR-TNN-005` | `renewal_option_flag` / `landlord_consent_status` / `alteration_permitted` | `false` / `REJECTED` / `false` | Permits KEEP within term while blocking IMPROVE, MOVE, and EXIT | `SIMULATED` |

## Candidate Site Lease Assumptions (3 Pilot Candidates)

| Candidate Site ID | Parameter | Assumed Value | Rationale | Flag |
|---|---|---|---|---|
| `CND-TPE-NORTH-01` | `available_from` / `available_to` / `signing_deadline` | `2026-11-15` / `2027-04-30` / `2026-10-31` | Open and signable inside `2026Q4`; creates a 45-day overlap with `STR-TPE-001` (`2026-12-30` exit) | `SIMULATED` |
| `CND-TPE-NORTH-01` | `expected_monthly_rent` / `security_deposit` / `fitout_grace_days` | `135,000` / `405,000` TWD / `45` days | Standard 3-month deposit + 45-day fitout grace period offsetting 45-day MOVE overlap | `SIMULATED` |
| `CND-TPE-NORTH-01` | `zoning_commercial_permitted` / `target_lease_term_years` | `true` / `5` years | Admissible for OPEN and dual-side MOVE | `SIMULATED` |
| `CND-TXG-CENTRAL-02` | `available_from` / `available_to` / `signing_deadline` | `2026-11-01` / `2027-06-30` / `2026-10-20` | Open and signable inside `2026Q4` | `SIMULATED` |
| `CND-TXG-CENTRAL-02` | `expected_monthly_rent` / `security_deposit` / `fitout_grace_days` | `90,000` / `0.0` TWD / `30` days | Exercises measured-zero `security_deposit=0.0` (deposit-free landlord incentive) | `SIMULATED` |
| `CND-TXG-CENTRAL-02` | `zoning_commercial_permitted` / `target_lease_term_years` | `true` / `3` years | Admissible for OPEN with budget equal to `open_cost` alone | `SIMULATED` |
| `CND-KHH-EXPIRED-03` | `available_from` / `available_to` / `signing_deadline` | `2026-11-01` / `2027-03-31` / `2026-08-15` | Exercises `TC-LEASE-04`: `signing_deadline` expired prior to `2026-10-01` -> `INFEASIBLE_WINDOW` for OPEN and MOVE | `SIMULATED` |
| `CND-KHH-EXPIRED-03` | `expected_monthly_rent` / `security_deposit` / `fitout_grace_days` | `88,000` / `264,000` TWD / `30` days | Otherwise valid terms, isolating expired signing-deadline rejection | `SIMULATED` |
| `CND-KHH-EXPIRED-03` | `zoning_commercial_permitted` / `target_lease_term_years` | `true` / `3` years | Rejected solely by signing window expiration | `SIMULATED` |
