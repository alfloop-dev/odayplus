# Production Model Training and Release

`product_ops.modeling.release` turns canonical PostgreSQL model-ready views into
bounded, immutable GCS dataset snapshots and governed MLflow model versions.
It never creates training rows. Missing views, realized labels, eligible rows,
temporal/segment validation, GCS, MLflow, exact commit lineage, or independent
approval stop the command with exit code `2`.

## Install the model-ready contract

`sql/model_ready_views.sql` is the versioned PostgreSQL artifact that closes
the data-plane-to-training boundary. Run it only after canonical migrations and
the data-plane backfill:

```bash
export ODAY_DATABASE_URL='postgresql://...remote production database...'
python -m product_ops.modeling.install_views inventory
python -m product_ops.modeling.install_views install
```

`inventory` is read-only. `install` validates all required `core.transactions`,
`core.stores`, `data_plane.canonical_lineage`, and `data_plane.ingestion_runs`
columns, takes a transaction-scoped advisory lock, applies the SQL, records its
SHA-256, and verifies the registered Forecast view/version. The database URL is
read from the environment and local, SQLite, file, and placeholder resources
are rejected.

Inventory reports redacted provenance only: distinct tenant and source-snapshot
counts, the temporal cutoff range, and deterministic chronological
train/validation/test fifths (60/20/20). It never emits tenant identifiers,
source row payloads, credentials, or labels. Re-running inventory is read-only;
re-running the installer replaces the same versioned views and upserts the same
contract keys.

The Forecast view uses only persisted successful TWD transactions. Its daily
label is the actual sum of `net_amount`; lag and rolling features use prior
calendar dates only. Rows require complete source-snapshot lineage, completed
ingestion runs, 28 daily history rows, a mature label, tenant/store scope, and
`feature_snapshot_time < prediction_origin_time`.

## Model bindings

| Key | View | Required realized label | Engine |
|---|---|---|---|
| `forecastops` | `model_ready.forecast_training_view` | `daily_net_revenue` | LightGBM quantile |
| `avm` | `model_ready.valuation_view` | DealRoom realized transaction outcome | LightGBM quantile |
| `listing_property_avm` | `model_ready.listing_property_valuation_view` | official sale `realized_transaction_price` | LightGBM quantile |
| `sitescore` | `model_ready.candidate_site_view` | `realized_site_success` | CatBoost |
| `heatzone` | `model_ready.heatzone_training_view` | `realized_demand_score` | CatBoost |
| `avm-liquidity` | `model_ready.avm_liquidity_training_view` | `duration_days` + `sold` | lifelines CoxPH |

DealRoom AVM, SiteScore, HeatZone, and AVM liquidity are intentionally
non-trainable until their canonical outcome relations exist and can expose
mature realized outcomes. `listing_property_avm` is a separate research
training contract over official MOI/NTPC property-sale outcomes. Its
municipality/area/building features are not compatible with the DealRoom
`dealroom_avm` runtime contract and do not satisfy platform model readiness.
It may produce bounded training and backtest artifacts, but production
promotion is explicitly blocked with
`NO_PRODUCTION_RUNTIME_CONSUMER_OR_LIVE_INFERENCE_SMOKE` until a compatible
runtime consumer and live inference smoke contract are committed.
HeatZone additionally requires point-in-time geo feature history so later POI,
competitor, listing, or store updates cannot leak into older training rows.
The installer registers each missing contract as `BLOCKED` and does not create
an empty or inferred outcome view. `asset.valuation_runs`, SiteScore
recommendations, fixture constants, and current predictions are not accepted
as labels.

## Official NTPC identity and replay

The 2026-07-26 NTPC authority snapshot contains 50,665 rows. Of those, 36,502
omit `rps32` (transfer number). The stable fallback identity is:

```text
(source_id, authority_partition, rps27, authority-natural:v1)
```

The 36,502 affected rows contain 36,500 distinct `rps27` values. The two
repeated IDs account for four source rows; each pair has the same normalized
transaction date, address, and transaction target while price, area, parking
count, or remarks differ. They are treated as authority corrections to one
transaction, not four sales. Every source row remains an immutable observation;
the last authority row in the snapshot is the current projection.

A SHA-256 fingerprint of NFKC-normalized transaction date, address, and target
detects true natural-key collisions without putting mutable price, area,
parking, room, or remarks fields into identity. A fingerprint conflict fails
closed. Newer source snapshots update the projection; older or equal-order
snapshots retain observation evidence but cannot replace values or
`last_seen_run_id`. Source and snapshot advisory locks plus the deterministic
run ID make concurrent replay return one stable receipt and one set of counters.

The outcome schema is revision `0003` in the Alembic chain. Backfill does not
install DDL; run `alembic -c infra/db/migrations/alembic.ini upgrade head`
first. Forecast view installation remains independent: missing official
outcome tables leave only `listing_property_avm` blocked.

## Runtime inputs

```text
ODAY_DATABASE_URL          remote PostgreSQL canonical + LearningHub state
MLFLOW_TRACKING_URI        HTTPS remote MLflow registry
ODP_MODEL_ARTIFACT_ROOT    dedicated gs:// bucket/prefix
ODP_RELEASE_COMMIT_SHA     exact training source commit
ODP_MODEL_TRAINING_ACTOR   attributable requester identity
```

Credentials are supplied through workload identity and Secret Manager. They
must not be passed as CLI flags or stored in approval JSON.

## Dry-run inventory

This verifies the installed view registry/version, relation metadata, realized
label contract, and aggregate row counts only; it does not create snapshots,
runs, artifacts, or aliases.

```bash
python -m product_ops.modeling.release inventory --model all
python -m product_ops.modeling.release inventory --model forecastops
```

The `all` command remains non-zero while any binding lacks its realized label.

`exclusion_reason_counts` says why rows of the expected view version are not
training eligible. It is read in the same statement as the other counts:

- an object maps each code that occurred to its number of rows. The numbers add
  up to `ineligible_row_count` + `unknown_eligibility_row_count`; a code that is
  not listed had no rows, and `{}` means that no row was excluded;
- `null` means unknown, never zero: the view has no `exclusion_reason` column, or
  the statistics were not read;
- the names are the fixed codes of `model_ready_views.sql`, plus
  `REASON_NOT_STATED` (the view gave no reason) and `OTHER_REASON` (any other
  text, which is counted but never printed).

Each view decides the reason with one `CASE`, so a row reports only the first
condition it meets. Fixing that condition can reveal another one behind it. Do
not read a code as the only thing its rows are missing, or its count as the
number of rows that would become eligible. The counts do not affect
`measurement_status`, `ready`, `trainable`, or the inventory receipt.

## Bounded training

`--data-origin` is required (`real` or `simulated`), has no default, and is
never inferred from input data or environment variables. Omitting it or passing
any other value exits with code `2` before opening database, GCS, or MLflow
resources.

```bash
python -m product_ops.modeling.release train \
  --model forecastops \
  --version 2026.07.24.1 \
  --start 2025-07-01T00:00:00Z \
  --end 2026-07-01T00:00:00Z \
  --max-rows 100000 \
  --data-origin real
```

For DEV simulated history runs only (registers a `SIMULATED` `DEV` candidate;
never real-data or production evidence):

```bash
python -m product_ops.modeling.release train \
  --model forecastops \
  --version sim-2026.07.24.1 \
  --start 2025-10-13T00:00:00Z \
  --end 2026-01-14T00:00:00Z \
  --max-rows 100000 \
  --data-origin simulated
```

`real` vs `simulated`:

- `real` is strictly for runs over approved real canonical model-ready data.
  `data_origin=REAL` is recorded in `ModelVersion.monitoring_config` (and
  mirrored in MLflow tags), dataset snapshot metadata, CLI JSON output, and
  validation receipts.
- `simulated` is strictly for DEV simulated history runs.
  `data_origin=SIMULATED` is recorded in the same metadata, tags, output, and
  receipts, and the model card adds an explicit `SIMULATED` limitation stating
  the candidate was trained and validated only on simulated data and is not
  evidence of performance on real data.

`DEV` registration vs formal model admission / promotion:

- Regardless of `--data-origin`, `train` only registers a `DEV` candidate
  without assigning any production alias (`SHADOW`, `CANARY`, or `FULL`).
- Neither `--data-origin simulated` nor a `DEV` registration grants formal
  model admission, relaxes row admission, quality, temporal, or source-marker
  gates, or authorizes promotion. Promotion beyond `DEV` always requires the
  separate `promote` command with attributable independent human approval
  (`approver != actor`), plus `--rollback-target` for `CANARY` and `FULL`.

The command:

1. verifies the allowlisted view and required columns;
2. reads only eligible, labeled rows inside the supplied half-open time range;
3. drops incomplete feature rows and enforces a hard row cap;
4. creates a deterministic PIT-safe dataset snapshot and immutable GCS bytes;
5. runs an out-of-time holdout and minimum-size segment gates;
6. trains the actual configured OSS estimator through the shared training
   pipeline;
7. stores model, feature, validation, temporal-validation, model-card, and
   lineage artifacts with SHA-256 evidence;
8. registers a `DEV` candidate in remote MLflow without assigning a production
   alias.

## Governed promotion

Promotion is a separate command. The approval is version-bound, attributable,
time-stamped, and must come from a different actor.

```json
{
  "approval_id": "MRB-2026-0017",
  "model_name": "forecast_revenue_interval",
  "model_version": "2026.07.24.1",
  "decision": "approved",
  "approver": "reviewer@example.invalid",
  "role": "model-review-board",
  "approved_at": "2026-07-24T12:00:00Z",
  "release_type": "shadow",
  "reason": "Temporal and segment validation accepted"
}
```

```bash
python -m product_ops.modeling.release promote \
  --model forecastops \
  --version 2026.07.24.1 \
  --approval-file /secure-input/model-approval.json
```

`CANARY` and `FULL` also require `--rollback-target` naming an already
registered approved version. A first release can therefore enter `SHADOW`, but
cannot jump directly to production without a rollback candidate.
