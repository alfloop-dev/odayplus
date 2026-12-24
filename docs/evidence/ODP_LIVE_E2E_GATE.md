# ODay Plus Live E2E Gate

`delivery_toolchain/e2e/check_live_e2e_gate.py` is the post-deployment proof that the
**promoted release actually works as a product**: an operator can authenticate,
the runtime is bound to live PostgreSQL / GCS / providers, every required MLflow
`production` alias resolves, the worker drains durable work to a terminal
success, the audit receipt survives the request that produced it, and the
release fetches no external source itself.

## Where it sits

Three gates, three different questions:

| Gate | Question |
| --- | --- |
| `product_ops/deployment/validate_cloud_run_live_deployment.py` | Is the *deployment topology* correct (preflight config, image signing, job receipts, candidate smoke)? |
| `delivery_toolchain/e2e/check_live_production_data.py` | Is the *data plane* real (direct PostgreSQL reconciliation against a commit-bound evidence manifest)? |
| `delivery_toolchain/e2e/check_live_e2e_gate.py` | Does the *product path through the promoted release* work end to end over HTTP? |

The live E2E gate runs inside `product_ops/deployment/deploy_cloud_run_waji.sh` **after**
`promote_service_traffic` and **before** `DEPLOYMENT_COMMITTED=true`. That
placement is the fail-closed contract: the gate exercises exactly the revision
users will get, and a non-zero exit falls through the script's `EXIT` trap so
`rollback_release_traffic` and `restore_scheduler_trigger` put the previous
release back.

## What it asserts

Every assertion is made against the deployed HTTP surface, bound to one exact
release SHA.

1. **Release binding** — `/platform/version` reports the expected 40-hex
   `release_sha`. Drift blocks.
2. **Runtime dependencies** — `/readiness` must report `requireLiveData`,
   `deploymentMode`, PostgreSQL persistence (durable + reachable +
   production-supported), live and healthy providers, `mlflow-production` model
   bindings with `autoSeeded=false`, a live operator data origin, and an empty
   `blockingReasons` list.

   `deploymentMode` binds the served runtime to the env *this* deploy
   configured. `apps/api/oday_api/runtime_mode.deployment_mode()` reads the
   `ODP_DEPLOY_ENV`/`ODAY_ENV`/`ODP_ENV` triple that
   `product_ops/deployment/deploy_cloud_run_waji.sh` writes into the API env payload, so a dev
   deploy reports `deploymentMode=dev`. The deploy script therefore passes
   `--expected-deployment "${ODP_LIVE_E2E_DEPLOYMENT_MODE:-${ODP_DEPLOY_ENV}}"`
   and the gate has **no** default for it (`config:expected_deployment` blocks
   when it is empty). It is not the live-ness assertion — `requireLiveData`,
   the persistence/provider/model checks, and the surrogate-marker scans carry
   that; `ODP_PRODUCT_MODE=production` is what makes a dev deploy a
   production-*mode* runtime. Defaulting this to `production` is the bug that
   made every dev deploy promote and then roll straight back.
3. **Authentication** — `GET /api/v1/operator/bootstrap` **without** credentials
   must be rejected with 401/403. An anonymous 200 blocks the release. The same
   route with the operator bearer token and role must return 200 with live
   provenance. `/operator` on the web origin must redirect to
   `/login?...returnTo=`. The web origin is **not** optional: an empty or
   unusable `--web-url` blocks (`config:web_url`,
   `auth:web_operator_requires_login`) rather than silently dropping the
   assertion while the gate still reports `ok`. The deploy script resolves both
   origins into variables before the gate invocation, because a failing
   `$( )` expanded directly into argv would yield an empty argument without
   tripping `set -e`.
4. **Model lineage and MLflow aliases** — `GET /api/v1/learninghub/models` must
   expose exactly one version carrying the `production` alias for each of
   `dealroom_avm`, `forecast_revenue_interval`, `heatzone_priority`, and
   `sitescore_propensity`, each with a dataset snapshot, feature schema version,
   recorded approval, and an object-store artifact URI (`gs://`, `s3://`,
   `https://`, `mlflow-artifacts:`). A missing alias blocks.
5. **Per-provider live connectivity** — `/readiness`
   `details.provider.probeEvidence.probes[*]` must carry, for **every** required
   provider id, a probe with `connectivity_healthy`, `authentication_accepted`,
   `response_valid`, `schema_valid` and `reason_code=ok`. These are real
   authenticated upstream calls (`modules/external_data/connectors/provider_connectivity.py`);
   the geocode probe POSTs an address and range-validates the returned
   coordinates. The aggregate `connectivityHealthy` boolean alone cannot carry a
   broken provider — a missing probe entry blocks.
6. **Retained ingestion history, and no new fetch** —
   `GET /api/v1/external-data/ingestion-runs` must be readable in either
   provider mode and must hold no run carrying this gate's correlation id. It is
   read after the worker probe has run. An empty history passes: nothing writes a
   run any more (see *No ingestion run is demanded*). When external providers are
   disabled, `/readiness` must also prove that they are.
7. **Worker and durable audit receipts** — in every provider mode the gate
   reads its own tenant from `GET /api/v1/auth/principal` (`worker:probe_tenant`;
   a missing tenant, or one that differs from `--operator-tenant`, blocks before
   anything is enqueued), then enqueues a real `store-ops-materialize` job for
   that tenant through `POST /api/v1/jobs` with an `Idempotency-Key`,
   replays it (which must return the same `job_id` with `created=false`),
   optionally triggers the worker Cloud Run Job, then polls
   `GET /api/v1/jobs/{job_id}` until the job reaches `succeeded`. It then reads
   `GET /api/v1/audit/events?correlation_id=...` back and requires the
   `job.enqueue` receipt for that job, the `idempotent_replay` receipt, and a
   hash-chained integrity envelope. This probe needs no external provider and is
   the only job the gate enqueues.
8. **No surrogates anywhere** — every response body is scanned with the marker
   vocabulary owned by `check_live_production_data.py` (imported, not copied, so
   the two gates cannot drift). A `fixture`, `mock`, `synthetic`, `seed`,
   `demo`, `sample`, `fake`, `memory`, or `sqlite` marker in any live response
   blocks.

## Failure output

Failures are grouped by the runtime dependency that owns them, and each carries
the next action:

```
Live E2E gate failed. Blocking runtime dependencies:
* mlflow: Publish/approve the MLflow model versions and point the 'production' alias at them (MLFLOW_TRACKING_URI registry).
  - models:heatzone:production_alias: model=heatzone_priority versionsWithProductionAlias=0 (exactly one required)
* worker: Restore the worker runtime: the Cloud Run worker job and its Cloud Scheduler trigger must drain the durable queue to a terminal state.
  - worker:terminal_success: status=queued attempts=0 error=none deadline=600.0s
```

The dependency vocabulary is `config`, `release`, `api-runtime`, `auth`,
`postgresql`, `object-store`, `provider`, `mlflow`, `external-data`, `worker`,
`audit`, `data-binding`.

## Inputs

| Input | Source |
| --- | --- |
| `--api-url` | promoted API service URL (`ODP_LIVE_E2E_API_URL`) |
| `--web-url` | promoted Web service URL (`ODP_LIVE_E2E_WEB_URL`), **required** |
| `--expected-sha` | `ODAY_RELEASE_SHA` |
| `--expected-deployment` | `ODP_LIVE_E2E_DEPLOYMENT_MODE` var, else `ODP_DEPLOY_ENV`. **No default** |
| operator bearer token | `ODP_OPERATOR_SMOKE_BEARER_TOKEN` (read from env, never printed) |
| `--operator-role` | `ODP_OPERATOR_SMOKE_ROLE` |
| required provider ids | `--required-provider` (repeatable) or `ODP_PRODUCTION_PROVIDER_IDS` |
| `--worker-job` / `--gcp-region` / `--gcp-project` | optional Cloud Run worker trigger; without them the gate waits for the scheduled worker |
| `--worker-deadline-seconds` | `ODP_LIVE_E2E_WORKER_DEADLINE_SECONDS` repo var (default 600) |

The bearer token is redacted from the report and from stdout. The API origin
must be a credential-free HTTPS origin on a non-example host; `--allow-http` is
only for an explicitly controlled non-production target.

### Grants the smoke principal must carry

`--operator-role` (`X-Operator-Role`) only *selects an Operator Console persona*
among the grants a principal already has; it cannot widen them
(`apps/api/oday_api/security/dependencies.py:_select_operator_role`). The
authorization the gate actually needs comes from the platform roles on the smoke
bearer token, and the routes it calls do not share one role
(`shared/auth/rbac.py`):

| Route the gate calls | Required permission | Roles granting it |
| --- | --- | --- |
| `GET /api/v1/operator/bootstrap` | `operator_console:view` | `operations_manager`, `regional_supervisor`, `expansion_user`, … |
| `GET /api/v1/learninghub/models` | `model:view` | `model_owner`, `release_owner` |
| `GET /api/v1/external-data/ingestion-runs` | `integration:view` | `data_owner` |
| `GET /api/v1/auth/principal` | any authenticated principal; it must carry a tenant | any |
| `GET /api/v1/audit/events` | `audit:view` | `data_owner`, `model_owner`, `operations_manager`, … |

So `ODP_OPERATOR_SMOKE_BEARER_TOKEN` must be issued to a principal holding
**several** roles (e.g. `operations_manager,model_owner,data_owner`). A
single-role token makes the gate fail on `models:registry` or
`data:ingestion_runs`; both now report the `auth` dependency rather than
`mlflow`/`external-data`, so the failure names the credential to widen instead
of sending an operator to republish an MLflow alias that already exists.

## Invocation

```bash
export ODP_OPERATOR_SMOKE_BEARER_TOKEN="<operator smoke token>"

python3 delivery_toolchain/e2e/check_live_e2e_gate.py \
  --api-url "https://<promoted-api-origin>" \
  --web-url "https://<promoted-web-origin>" \
  --expected-sha "<deployed commit SHA>" \
  --operator-role "<operator role>" \
  --worker-job "<worker cloud run job>" \
  --gcp-region "<region>" \
  --gcp-project "<project>" \
  --output .odp_data/deployment/live-e2e-gate.json
```

Missing inputs return exit code `1` before any request is issued, so an
unconfigured gate can never be mistaken for a passing one.

## Provenance spellings the runtime actually emits

A fail-closed gate is only useful if a healthy deployment can pass it. Two
provenance fields are spelled differently by the two surfaces that publish them,
and both were verified against the runtime source rather than against the test
doubles:

| Surface | Field | Healthy value |
| --- | --- | --- |
| `GET /readiness` | `details.data.origin.kind` | `authoritative` — the readiness probe publishes `OperatorLiveRepository.data_origin` verbatim (`apps/api/oday_api/main.py`, `modules/opsboard/application/operator_live_repository.py`) |
| `GET /api/v1/operator/bootstrap` | `meta.dataOrigin.kind` | `live` — `OperatorStateService._build_envelope` rewrites `kind` to the resolved data mode |
| `GET /api/v1/operator/bootstrap` | `meta.dataMode` | `live` — the envelope declares its mode under `meta`, not at the top level |

So the gate accepts `authoritative` **or** `live` for an origin kind, and reads
the declared data mode from `modes`/`details` (readiness) **or** `meta`
(envelope). The surrogate spellings (`fixture`, `r4-seed`) and the degraded
spelling (`unavailable`) still block.

## No ingestion run is demanded

odayplus no longer fetches external sources
(ODP-LEGACY-EXTERNAL-CUTOVER-RETIRE-261221). The scheduler enqueues no fetch,
`POST /api/v1/external-data/ingestion-runs` and an `external-fetch` job on
`POST /api/v1/jobs` answer 410, and an `external-fetch` job still in a queue
dead-letters on its first attempt. Source jobs belong to `oday-data-platform`.

The gate used to enqueue one `external-fetch` job per required snapshot provider
in live mode and then demand a succeeded run with matching row counts, lineage
and snapshot ids. No deployment can produce such a run now, so those checks
(`worker:ingestion_probe:*` and `data:<provider>:*`) are gone. An older run is
history, not evidence about the release under test, and is not judged.

What still blocks:

| Fact | Check |
| --- | --- |
| Every required provider answers an authenticated, schema-valid probe | `runtime:provider_probe:<provider_id>` |
| The required set contains at least one provider that publishes a dataset, not only a lookup | `config:snapshot_providers` |
| Every required provider id is known to the registry | `config:provider_registry_known` |
| Configured and runtime provider mode agree | `runtime:provider_mode_alignment`, `worker:provider_mode_alignment` |
| The worker takes the gate's own job to `succeeded` | `worker:*` |
| The audit receipts for that job are durable | `audit:*` |
| The run history is readable and holds no run of this gate | `data:ingestion_runs` |
| No surrogate value in the history | `data:no_surrogate_markers` |

This gate does not prove that a replacement source is producing data. At the
time of the retirement the data-platform collector had not enabled its sources;
see `docs/design/emgi/v0.4.1/LEGACY_EXTERNAL_DATA_DISPOSITION.yaml`.

`PROVIDER_CATEGORIES` mirrors the runtime registry. It is pinned, not imported,
because a release gate must not import runtime code from the artefact it is
judging. `SNAPSHOT_SOURCE_CATEGORIES` is the gate's own split of those
categories.

### Accepted operational side effect

The worker probe enqueues a real `store-ops-materialize` job for the smoke
principal's tenant. That tenant is the deployment's scheduled tenant, for which
the scheduler enqueues the same job on every tick. The job only re-projects
canonical data and writes nothing when the state is already current, so the probe
adds one extra idempotent refresh.

No provider mode enqueues a fetch.

### Known latent defect in a neighbouring gate (not fixed here)

`delivery_toolchain/e2e/check_live_production_data.py` asserts
`origin.get("kind") == "live"` against the same `/readiness` surface, which the
runtime never emits there. That gate is not wired into any deploy workflow, so
it blocks nothing today, but it would fail closed on the wrong dependency the
first time it is run against a healthy live deployment. Flagged for its owner
rather than loosened here, because it is a different task's deliverable.

## Tests

`tests/e2e/test_live_e2e_gate.py` starts from a fully live, fully passing
deployment and breaks exactly one runtime fact per test, asserting both that the
gate fails and that it names the dependency an operator would repair.
`tests/ops/test_cloud_run_live_deployment.py` pins the gate's position in the
deploy script between traffic promotion and release commit.

Because doubles that merely restate the gate's own assumptions can stay green
while the gate is unable to pass against the deployed runtime, the suite also
carries anti-drift contract tests bound to the runtime itself:

- the origin kind emitted by `OperatorLiveRepository`, the `meta.dataMode` key
  the operator envelope writes, every API path the gate calls, the
  `store-ops-materialize` job type registration in
  `apps/worker/oday_worker/handlers.py`, the audit integrity envelope in
  `shared/audit/events.py`, and the `/login?returnTo=` redirect in
  `apps/web/src/middleware.ts`;
- `PROVIDER_CATEGORIES` == `{p.provider_id: p.category for p in provider_registry()}`,
  every `SNAPSHOT_SOURCE_CATEGORIES` entry is a category that registry still has,
  and `DEFAULT_REQUIRED_PROVIDER_IDS` == `REQUIRED_PRODUCTION_PROVIDER_IDS`;
- the probe-evidence checks are run against a **real** `/readiness` response
  from a booted `create_app()` with a stubbed connectivity probe, so a key
  rename in `ProviderProbeEvidence.to_dict` or in the readiness handler fails
  the suite instead of passing against a hand-written fixture;
- the worker lifecycle is also run against the real API, durable queue and worker
  entrypoint, where the only job on the queue is the gate's own probe.

The checks kept after the fetch was retired each have a counterexample: every
required provider's probe is broken in turn while the history holds a good run
for it, the history is made unreadable, given a run with this gate's correlation
id, or given a surrogate value in both provider modes, and the worker and audit
receipts are broken one at a time. The fake job endpoint rejects any job type
other than the worker probe, so no test passes while the gate asks for a fetch.

## Verification record

Run on `task/ODP-LIVE-E2E-001` before review handoff. This is the record of that
task, not of later changes:

```
uv run pytest tests/e2e/test_live_e2e_gate.py tests/ops/test_cloud_run_live_deployment.py -q
# 89 passed

uv run ruff check delivery_toolchain/e2e/check_live_e2e_gate.py \
  tests/e2e/test_live_e2e_gate.py tests/ops/test_cloud_run_live_deployment.py
# All checks passed!

git diff --check origin/dev...HEAD
# clean
```
