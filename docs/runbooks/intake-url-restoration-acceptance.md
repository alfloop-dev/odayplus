# Intake inbox and detail URL restoration

Requirement: VDC-004 in
`docs/design/ODAY_PLUS_ASSISTED_LISTING_INTAKE_UI_VISUAL_DESIGN_RESPONSE_REVIEW_003.md`.
The R7 continuous detail composition and existing controls are retained.

The production container owns one Next navigation state. The inbox receives
controlled filters rather than maintaining another global-history writer.
The first API request uses the direct link's filters. Later responses from an
older filter or client cannot overwrite the current queue.

The shell remains the sole main landmark. Detail and its live summaries have
distinct region names. Inbox rows retain pointer opening while the existing
record ID provides a native keyboard open control beside the independent
review/retry action; interactive controls are not nested.

## Navigation fields

| Field | Contract |
| --- | --- |
| `search`, `intakeMethod`, `intakeStage`, `matchOutcome`, `slaState`, `heatZoneId` | Inbox filters. Changing a filter resets `page` to 1. The API's heat-zone query is `selectedHeatZoneId`. |
| `sourceId`, `submittedBy`, `ownerId`, `assignmentStatus`, `assignedAreaId` | Exact visible IDs/status, not display-name search. `source` remains shell context. |
| `observedFrom`, `observedTo`, `updatedFrom`, `updatedTo` | Inclusive timezone-bearing ISO 8601 ranges; unknown timestamps do not match. Invalid or reversed ranges are rejected by the API. |
| `masked`, `restricted`, `retryable` | Unset / `true` / `false`. Explicit false is sent as false; unknown facts do not match false. |
| `savedView` | `all`, `needsReview`, `awaitingEntry`, `blocked`, `processing`, `ready`. |
| `viewMode` | `list` or `map`; defaults to `list`. |
| `page`, `pageSize` | Positive safe integers; page size at most 100. Invalid values use the existing defaults 1 and 10. |
| `sortBy`, `sortOrder` | Existing column keys and `asc`/`desc`; defaults `updatedAt`/`desc`. |
| `selected`, `dialog` | Exact selected intake and existing add/detail/fix/decide/assignmentSla context. Conflicting repeated IDs do not pick the first record. |
| `section` | Existing continuous detail section. Clicking/focusing within a section replaces the current URL; direct load/reload restores its scroll target. Unknown values do not become CSS selectors. |

Legacy `stage`, `outcome`, `hz`, `view`, and known `sort` values are read.
When an inbox control changes, these aliases become the deterministic long
fields. Default values are omitted. Unrelated and repeated query parameters
are preserved, including shell workspace/tab and legacy source context.
`source` remains navigation context; `sourceId` is the distinct server filter.
An explicit inbox `heatZoneId` takes precedence over the surrounding workspace
selection; without an explicit inbox value, the workspace selection applies.
All filter dimensions reset page 1 and survive reload/share/back/forward.

The API orders by `id`, `sourceId`, `stage`, `updatedAt`, `submittedAt`,
`lastObservedAt`, and `dueAt`, with a stable ID tie-breaker and missing values
last in either direction. Legacy `submitted_at_desc`/`submitted_desc` and
`due_at_asc` restore the corresponding actual timestamp sort. Source-capture
time is not substituted for submission/update time, and SLA state is not a
deadline. Unavailable legacy facts remain unknown.

The UI handoff section 8.1 dimensions are represented in the existing compact,
wrapping filter row from the original design. They do not create a new panel or
disclosure layout. Filters run only after tenant/row authorization and masking;
counts describe the authorized queue before user filters, while total and
pagination describe the filtered result. Unknown counts are not shown as zero.
`retryable=false` requires an explicit false failure value, not an absent failure.

`/intake/{id}` takes precedence over query selection. A legacy
`#intake/{encoded-id}` is converted using replace navigation when no explicit
selection/path is present. Malformed or ambiguous links never choose another
record as a fallback. Other hash values and framework history state survive.

## Verification and release limits

Run the focused React suite:

```sh
npm run test --workspace=@oday-plus/web -- features/operator/network/intake
```

The supplemental three-width browser proof needs the repository `.venv`,
`npm ci`, an installed Playwright Chromium, a disposable PostGIS server on
loopback and a compiled web build. Three `next dev` servers would share one
`.next`, so this suite always runs `next start`.

Start the scratch database server. The container name, port and password are
local synthetic values:

```sh
docker run -d --name intake-url-pg \
  -e POSTGRES_USER=synthetic_browser \
  -e POSTGRES_PASSWORD=synthetic-browser-disposable-only \
  -e POSTGRES_DB=odp_score_browser_admin \
  -p 127.0.0.1:25432:5432 postgis/postgis:16-3.5
until docker exec intake-url-pg pg_isready -h 127.0.0.1 -U synthetic_browser; do sleep 1; done
```

Build the web workspace with the synthetic E2E environment. Rebuild it after
any web source change, because the browser command does not:

```sh
ODP_DATA_BINDING_MODE=fixture ODP_DEPLOY_ENV=e2e ODP_E2E_MODE=true ODP_PRODUCT_MODE=poc \
  NEXT_PUBLIC_ODP_DATA_BINDING_MODE=fixture NEXT_PUBLIC_ODP_DEPLOY_ENV=e2e \
  NEXT_PUBLIC_ODP_E2E_MODE=true NEXT_PUBLIC_ODP_PRODUCT_MODE=poc \
  npm run build --workspace=@oday-plus/web
```

Run the three widths:

```sh
ODP_INTAKE_URL_ADMIN_DATABASE_URL=postgresql://synthetic_browser:synthetic-browser-disposable-only@127.0.0.1:25432/odp_score_browser_admin \
  OPSBOARD_PORT=25500 ODP_API_PORT=25600 \
  npx playwright test --config tests/visual/operator-intake-url.config.ts
```

| Variable | Meaning |
| --- | --- |
| `ODP_INTAKE_URL_ADMIN_DATABASE_URL` | Required, also for `--list`. Loopback only; the role must be able to create and drop databases. |
| `ODP_API_PORT`, `OPSBOARD_PORT` | Base ports. The widths use base + 1 to + 3; the base port itself is used only by `operator-score-provenance.config.ts`. |
| `ODP_SCORE_BROWSER_CONTROL_KEY` | Optional. Key for the synthetic case endpoint; defaults to the shared local value. |
| `INTAKE_URL_EVIDENCE_DIR` | Optional. Directory for the screenshots and JSON of a completed width. |

The cases come from the existing synthetic PostgreSQL source
(`tests/support/intake_score_browser_server.py`), not from the retired
`network-listings/intake/submit` endpoint. That source has one fixed tenant and
no reset. Each width therefore owns a database, API and web server, and holds
exactly three cases: `possible-match` (the `NEEDS_REVIEW` case under test),
`assisted-entry-only` and `revision`. Request headers and the session role use
the tenant and submitter returned with those cases.

Every start drops and recreates the databases named
`odp_score_browser_intake_url_<ODP_API_PORT>_*`, so earlier runs leave no data
behind. Use different ports for concurrent runs. If an interrupted run leaves
its servers alive, the next start reports the port as already used; stop those
servers first. Remove the scratch server with `docker rm -f intake-url-pg`.

`operator-score-provenance.config.ts` takes the same command and variables. It
adds the product API and web pair on the base ports, because the provenance
case reads as `tenant-a`, which the synthetic source does not have.

The cases have no HeatZone and one source each. The links therefore carry an
explicit empty `heatZoneId`, and the three-row check clears the source filter
and restores it before sharing. Scroll assertions include the existing
sticky-header `scroll-padding-top` and the container's maximum scroll range;
the target must remain fully visible.

This suite uses the actual Next UI and FastAPI intake routes with explicitly
synthetic cases and test principals. It verifies navigation at 1440, 1024, and
390 pixels, including a fresh browser context. It uses one worker and zero
retries and does not replace the fixed acceptance inventory. No CI workflow
runs it.

Known product failure: when a filter changes again before the previous
navigation has rendered, `useIntakeInboxQuery.ts` falls back to the older
filters and drops the click in between. The three-row check then finds one row
because `savedView=needsReview` came back. The result depends on timing, so one
green run does not clear it. Do not add waits between the filter steps to hide
it. Separately, a busy host (load above the core count) can exceed the 5-second
assertion limit while the page still shows a loading message; rerun those on an
idle host.

Local navigation evidence is not six real-role UAT, independent VDC-005
approval, complete 40-screen visual signoff, or release authority. Formal
approval records and live runtime evidence remain pending until their actual
owners supply them. This runbook grants no production rollout.

## PostgreSQL startup regression found during verification

Parent CI also detected runtime DDL competing with an active eight-connection
approval flow. Runtime bootstrap now stores an exact SQL SHA256 marker with
the complete migration in one transaction, under the existing migration
advisory lock. Engines seeing that exact marker skip repeated DDL; production
schema validation remains enabled independently. This marker records applied
technical SQL, not workflow approval or release authority.

Changed migration bytes still require applying the migration, with the
deployment's approved migration window and privileges. This optimization does
not authorize schema changes against a live workload. The regression proof
holds a real job-table DML lock while another engine starts, and retains the
eight-connection approval/audit-chain check.

The Intake relation-only fixture now lists all required names. AVM fixtures
use the deployment's full Alembic schema, including the real OSS execution
cases that share that helper. These changes preserve the production boot
guard rather than removing missing-table checks.
