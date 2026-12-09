# ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001: SIMULATED Forecast history readback

**Everything here was validated on SIMULATED data only.** None of it is
real-data, live, cloud, staging or production validation. No cloud read or
write, training, promotion or activation happened. Real-data backfill stays
deferred until a real source and operation admission exist. The task's
`input_admission.real_data_requirement` still applies unchanged.

The basis is the owner decision of 2026-12-01, the last acceptance item on the
task record: for dev, the authoritative Forecast history is the seed-dev-data
synthetic line. Named human sign-offs (Product Owner, ML Risk, business
acceptance) are not produced here. They stay with the owner.

## 1. Retarget plan (original branch kept)

The original branch `task/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001` at
`c1af59a9a6e35ba983a3fcf5f42ff273c7ceba7b` is **left untouched**: it was not
reset, rebased or force-pushed. It is 5 947 commits behind `dev`, and 12 of its
pushed commits carry no `LLM-Agent`/`Task-ID` trailers, so the delivery
identity gate in `task_finalize.sh` can never accept that range. Its
real-source runbooks (`scripts/data_plane/*`, the old README and its probes)
stay readable at that SHA for later real-data work. Nothing from that branch
is reused as authority for a new project, Cloud SQL instance or secret.

This delivery is `task/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001-R2`,
opened from `origin/dev` 853408398. The task's `branch` field is moved to it
with `ai-status.sh retarget_branch`, which keeps an audit trail.

## 2. What changed

1. **Codex's two locally reviewed candidates**, applied in order with
   `git apply --3way`, as the 2026-12-05 Root handoff specified:
   `original-taipei-feed-reconciled.patch`, then
   `original-reference-writer-and-view.patch`. Both applied cleanly. They cover
   the ORDERS Asia/Taipei business-day windows and checkpoints, the reference
   writer, and the Forecast store-day and reference views. They fix the Taipei
   business-day defect from the 2026-12-01 decision (UTC day bounds in
   `definitions.py`): ORDERS now reads `[D-1 16:00Z, D 16:00Z)` and its
   schedules run in Asia/Taipei. This task adds
   `test_taipei_business_day_cuts_0100_orders_and_the_0759_0800_cutover` in
   `apps/data_platform/tests/test_definitions_and_backfill.py`, which checks
   three cases:
   * 01:00 Taipei on D belongs to D, and 01:00 on D+1 belongs to D+1. The UTC
     bounds got both wrong.
   * MongoSource's emitted `createdAt` predicate agrees with those bounds.
   * At 07:59 Taipei the latest complete logical day is D-2, and at 08:00 it
     is D-1. The Taipei orders window of that key has already closed at each
     instant.
2. **The reconciliation defect is fixed** in `PsycopgCanonicalStore`:
   * Snapshots are content-addressed (kind, source id, content hash). An order
     created at 23:59 Taipei and updated at 00:01 is selected by both adjacent
     windows. The second run projects the same snapshot, but its lineage row
     already belongs to the first run (`ON CONFLICT DO NOTHING`). Before this
     fix, `reconcile` counted lineage only by `run_id`, so the second run saw
     raw=1 canonical=0 and failed with `RECONCILIATION_FAILED`.
   * Now `reconcile` matches a raw row of the run to an existing lineage row
     for the **same snapshot id and content hash** from a `fongniao_prod` run.
     This applies to every source kind. Before, only merchant, place and device
     were matched this way. An unresolved quarantine of the snapshot in this
     run still excludes the match.
   * `_lineage` no longer ignores the conflict silently. If the existing row is
     not the identical source kind, source id, content hash **and tenant**, the
     projection raises and the run fails closed. The first run's lineage row is
     never updated, so its run id and `projected_at` stay as they were.
   * The other reconciliation rules still apply: `valid_checksum` must equal
     `canonical_checksum` (exact set equality with what this run projected),
     raw-checksum equality, and EOF/`partition_complete`. Tenant scope and
     quarantine counting also work as before.
3. **Regression tests** (live PostgreSQL, `requires_live_env`), in
   `apps/data_platform/tests/test_pipeline.py`:
   * `test_postgresql_order_selected_by_adjacent_windows_reconciles_on_first_lineage`
     replays receipt `d4031ec-original-orders-cross-day-reconciliation-readback.json`.
     It uses one SIMULATED order through `MongoSource`'s real window query,
     and also checks the lineage owner and `projected_at`. Its fail-closed
     cases are tampered raw content (unreconciled) and a lineage row recorded
     for another tenant (the run raises).
   * `test_postgresql_multi_day_taipei_backfill_passes_day_five` replays
     receipt `forecast-798f30bf-native-196-day-reconciliation-readback.json`.
     It covers six Taipei days and two stores, with a boundary order every
     night. Every day must succeed, every order lands once, and each boundary
     order keeps its earlier day's run as lineage owner.
   * Both tests fail on the pre-fix `store.py`: raw=1/canonical=0, and
     raw=10/canonical=8 on day two. Both pass with the fix.
   * **Where these tests run.** They need the canonical baseline, which needs
     `uuid-ossp`. The bundled `pgserver` fallback lacks that extension, so
     without `INTAKE_TEST_DATABASE_URL` the `live_store["canonical"]` fixture
     now skips with that reason. Before, it errored at setup, and that also
     hit the reference test from Codex's patch. With a configured server it
     never skips. The task's second declared verification command sets no DB
     URL, so it reports these three as skipped. CI's `test_pipeline.py` never
     runs `requires_live_env` cases. They were run here against the loopback
     PostGIS server: see the commit `Verified:` trailer.

## 3. SIMULATED assumption table

The decision asks for this table at
`docs/evidence/human-decisions/<task-id>/SIMULATED_ASSUMPTIONS.md`. That path
is outside this task's `owned_paths`, and the owned-scope admission gate would
refuse it, so the table is kept here instead. Every input is generated
deterministically from these values. Nothing is hand-entered.

| Parameter | Assumed value | Rationale | Flag |
|---|---|---|---|
| Generator | seed commit `181f614275c2` `synthetic_source.py` (sha256 `86560e94…`) + `seed_sample_mongo.coerce_dates` (sha256 `3c374ffe…`) | The existing dev seed line named in the 2026-12-01 decision. It is loaded from git into scratch and never added to the product tree. | SIMULATED |
| `merchant_source_id` | `ODP-DEMO-FONGNIAO-001` | Generator default; one demo tenant. | SIMULATED |
| `store_count` | 10 | Matches the ten-store c6 readback of 2026-12-03. | SIMULATED |
| `devices_per_store` | 2 | Generator default. | SIMULATED |
| `as_of` | 2026-12-02T00:00Z | A fixed date makes reruns byte-identical (the generator's default is "now"). | SIMULATED |
| `order_history_days` | 180 | Generator default. | SIMULATED |
| `orders_per_store_per_day` | 2 (scaled by the generator's store level and seasonality) | Generator default. | SIMULATED |
| `seed` | 20261111 | Generator default. | SIMULATED |
| Order hours | 07:00–22:59 UTC, `updatedAt = createdAt + 2 min`, 5 % `TRADE_FAIL` | Generator behaviour. It yields real cross-Taipei-midnight orders: 10 in this set. | SIMULATED |

When real data arrives, `ODP_DATA_MONGO_URI` points at the approved source
and the same `backfill.main` → `DataPlaneRunner` path reads it. No code
changes are needed.

## 4. Readback receipt

`simulated_history_readback.json` is produced by
`simulated_history_readback.py`, run at the commit recorded in its `head_sha`.

* Path: `backfill.main` (the real CLI loop with Taipei order windows) →
  `DataPlaneRunner` → `MongoSource` (its own emitted query) →
  `PsycopgCanonicalStore` (production constructor, injected connection) →
  `ModelReadyViewInstaller` → `PostgresModelReadySource.load(forecastops)` →
  `expand_forecast_horizon_rows`.
* Doubles, the same as the 2026-12-04 receipts: an in-process Mongo
  collection that evaluates the emitted query, and raw landing in the
  original `raw_<kind>` shape. The database is disposable on the loopback
  PostGIS container and is dropped afterwards.
* Results (SIMULATED), read from the receipt:
  * 183 Taipei-day ORDERS runs, all `SUCCEEDED`, `partition_complete` and
    `reconciled`. 4 789 source orders give 4 789 canonical transactions and
    4 789 lineage rows, so every order landed once. One tenant, ten stores.
    No UTC store-day belongs to a wrong tenant.
  * `forecast_training_view` has 1 792 UTC store-day rows. 1 244 of them are
    eligible, over 10 stores, 2026-07-02 → 2026-12-01. Six stores have 153
    consecutive eligible days. The only exclusion reason is
    `INSUFFICIENT_28_DAY_HISTORY`, on 548 rows: 280 are each store's first 28
    days, and the other 268 follow the failed-only gap days described below.
  * The forecastops training contract loads, and horizon expansion gives
    2 062 rows: 4 w 934, 8 w 681, 12 w 447. That meets `minimum_rows = 90`.
    The 24 w horizon has no rows, because 180 order days leave at most 153
    eligible consecutive days, fewer than 168. One store, with 39 gapped
    eligible days, has fewer horizon rows than `minimum_segment_rows = 7`.
  * The receipt does not prove training, model quality or promotion
    (`proves_training_or_model_quality: false`).

### Observations (not changed in this task)

* **Days with only failed orders drop out of the Forecast view.** Some stores
  have gaps in UTC store-days. Those gaps match, one for one, the store-days
  whose only source orders were `TRADE_FAIL`: 10, 4, 3 and 1 gaps on four
  stores, none on the other six. Ingestion is complete: every order landed. A
  day with only failed orders yields no revenue row, where a 0-revenue row
  would also be possible, and the gap also suppresses the next 28 days' lag
  and rolling features. Whether a zero-revenue day should be an explicit 0 is
  a Forecast contract decision. It is left to the view or contract owner, and
  this task does not change the contract (acceptance item 4).
* Reaching the 24-week horizon in SIMULATED dev data needs
  `order_history_days` ≥ about 200. That is a generator setting, not a code
  change.
