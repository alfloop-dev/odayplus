# Assisted Listing Intake v1 — Release Runbook

Task: ODP-INTAKE-RELEASE-001 · Design: ODP-SD-INTAKE-001 v0.2.1
Normative sources:
`docs/operations/ODAY_PLUS_ASSISTED_LISTING_INTAKE_MIGRATION_ROLLOUT_RUNBOOK.md` (§4 phases, §5 rollback),
`docs/operations/ODAY_PLUS_ASSISTED_LISTING_INTAKE_RELIABILITY_PRIVACY_CONTRACT.md` (§4 restore order),
`docs/design/ODAY_PLUS_ASSISTED_LISTING_INTAKE_SYSTEM_DESIGN_RESPONSE.md` (§12 approvals).

This runbook is the operator flow for the governed release of assisted
listing intake v1: shadow processing, tenant/source write canary, UAT,
migration reconciliation, kill switch, rollback, restore, and the
fail-closed cutover gate.

## 1. Governance record (machine-readable)

| File | Role |
|---|---|
| `infra/assisted-listing-intake/feature_flags.yaml` | The 5 production flags. All `enabled: false` until every §12 approval is recorded. High-risk: enabling requires a dual approval through `shared/auth/feature_flags.py`. |
| `infra/assisted-listing-intake/release_authority.yaml` | §12 owner approval register. Humans record approvals here; automation never flips a row. An `approved` row without `approver` + `approved_at` + `evidence_ref` is treated as drift and fails the harness. |
| `infra/assisted-listing-intake/canary_plan.yaml` | Shadow acceptance metrics + 7-unit tenant/source write-canary ladder with entry gates. |
| `infra/assisted-listing-intake/rollback_triggers.yaml` | Kill-switch trigger register and the §5.2 mechanism order the rollback drill executes. |
| `infra/assisted-listing-intake/live_runtime_evidence.yaml` | Live runtime evidence register. Humans record the completed live targets (production shadow window, live staging E2E, live PITR/failover) and live canary unit results here; automation never flips `recorded`. `recorded: true` without the full attestation, a completed target without its own evidence, or a live claim while `recorded: false` is drift and fails the harness. |

## 2. The release harness

```bash
uv run --frozen --python 3.12 python \
  delivery_toolchain/release/assisted_listing_intake/run.py --phase all \
  --output-dir docs/evidence/completion/ODP-INTAKE-RELEASE-001 \
  --uat-report docs/evidence/e2e/raw_playwright_results.json
```

Pass only a report whose runner has just succeeded on this commit (see **uat**
below). The copy committed at that path is from an older commit and is refused.

Phases run in this fixed order; each emits `<phase>.json` evidence:

1. **readiness** — proves at runtime that: every production flag is off and
   the governance engine rejects enable-without-dual-approval; every §12 row
   pending keeps its fail-closed effect active; memory/SQLite persistence
   and the in-memory object store are staging/CI surrogates that are never
   reported as production; `ODP_PERSISTENCE` unset silently falls back to
   memory (recorded as a deployment-gate hazard); GCS without credentials
   fails closed.
2. **migration** — staging backfill for two tenants through the real
   ODP-INTAKE-MIGRATION-001 harness, per-tenant shadow verification
   (counts + checksums, blocking findings must be 0), cross-tenant overlap
   check, then the scoped rollback proof on an isolated copy.
3. **shadow** — shadow processing canary at drill volume through the real
   intake state machine + snapshot service + durable audit/outbox. Measures
   every `shadow_acceptance` metric in the canary plan: tenant isolation,
   unknown/blocked source fail-closed, 0 ambiguous auto-merges, 0 automatic
   promotions, exact-duplicate agreement, field parity, snapshot checksum
   reconciliation, audit/outbox loss 0.
4. **killswitch** — fires a *detected* trigger (a real checksum mismatch
   surfaced by snapshot integrity verification → `TRG-CHECKSUM`) and
   executes the §5.2 mechanism steps in order: disable flags + refuse new
   work, evidence retained read-only, drain/park in-flight jobs with
   fence-token proof (stale fence rejected), event publication stopped with
   unpublished outbox rows retained, legacy-authoritative fact recorded,
   governance-only reversal paths recorded. Emits the full evidence packet
   (trigger, actor, flag versions, task counts, aggregate versions, outbox
   range, snapshot manifest, reconciliation results, tenant impact,
   release-authority state).
5. **restore** — reliability contract §4 restore order, steps 1–9, on
   isolated copies of the drill runtime and staging record: residency
   config, PITR-surrogate restore with table count/checksum validation,
   audit hash-chain verification, snapshot↔object-store reconciliation,
   identity redirect cycle check, listing revision/candidate uniqueness,
   job/idempotency/outbox reconciliation, projection rebuild from outbox,
   read-only validation then controlled write enablement. Runs **after**
   the kill-switch drill (§5.2 step 8 hands off to it).
6. **canary** — the 7-unit write-canary ladder in strict order. Units 1–2
   (internal tenant: assisted-entry-only, then one approved retrieval
   source) execute real write flows on the staging surrogate. Units 3–7
   (production) transition only on their **exact entry gates**:
   - no evidence of the live environment that is independent of this harness can
     be supplied yet, so they always come out **BLOCKED**, whatever the registers
     say; a production unit executing today would itself be a release failure;
   - every other entry gate (§12 approvals, live staging runtime evidence, the
     previous unit, the error budget) still applies and is listed beside it;
   - a production unit counts as **passed** only via a human-recorded live
     result in `live_runtime_evidence.yaml → canary_units`; a recorded
     live failure halts the ladder and fails the drill.
   The ladder halts at the first blocked/awaiting unit. Promotion stays
   separately gated (`assisted_intake_v1_promotion`).
7. **uat** — role-based operator UAT. The input is the sealed artifact that
   the product runner records, never a bare Playwright JSON report:

   ```bash
   # Clean checkout of the commit under release (the runner refuses tracked
   # edits); Docker with compose, Node 20 and uv (Python 3.12) installed.
   # Ports 3100, 8099, 8077, 38299, 38300 and 5438 must be free.
   # Paste the whole block: the subshell stops at the first failure and its exit
   # status is the result.
   (
     set -euo pipefail
     test -z "$(git status --short)"   # clean checkout
     make product-e2e-bootstrap        # Node modules, Python environment, Chromium

     # Required before running the native URL_MANUAL fixture, matching CI
     # (.github/workflows/ci.yml): intake_score_synthetic.py starts the host
     # production Web build while the Docker POC stack stays separate.
     ODP_PRODUCT_MODE=production \
       NEXT_PUBLIC_ODP_PRODUCT_MODE=production \
       ODP_DATA_BINDING_MODE=live \
       NEXT_PUBLIC_ODP_DATA_BINDING_MODE=live \
       ODP_E2E_MODE=false \
       NEXT_PUBLIC_ODP_E2E_MODE=false \
       npm run build --workspace=@oday-plus/web

     # Disposable PostGIS server, same image and port as CI. The fixture creates
     # and drops its own scratch databases; never point this at a shared database.
     # The name is this shell's own, so cleanup cannot remove another container.
     postgis="intake-uat-postgis-$$"
     trap 'docker rm -f "$postgis" >/dev/null 2>&1 || true' EXIT
     docker run -d --name "$postgis" -p 127.0.0.1:5438:5432 \
       -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=odp_score_browser_ci \
       postgis/postgis:16-3.5
     ready=0
     for _ in $(seq 60); do
       if timeout 5 docker exec "$postgis" pg_isready -h 127.0.0.1 -U postgres \
         -d odp_score_browser_ci; then ready=1; break; fi
       sleep 1
     done
     if [ "$ready" != 1 ]; then
       echo "PostGIS was not ready after 60 attempts" >&2
       exit 1
     fi
     export INTAKE_TEST_DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5438/odp_score_browser_ci

     # Exit 0 needs every status on its "Runner status" line, cleanup included,
     # and the receipt check after it to be 0. Otherwise it is the first that was not.
     delivery_toolchain/e2e/run_product_e2e.sh
     uv run --frozen --python 3.12 python \
       delivery_toolchain/release/assisted_listing_intake/run.py --phase uat \
       --uat-report docs/evidence/e2e/raw_playwright_results.json \
       --output-dir docs/evidence/completion/ODP-INTAKE-RELEASE-001
   )
   ```

   One product run leaves three files in `docs/evidence/e2e/`, and `--phase uat`
   reads all three from the directory of `--uat-report`; copy or archive them
   together:

   | File | Written | Says |
   |---|---|---|
   | `raw_playwright_results.json` | after the browser stage | browser results and the same-run native record |
   | `raw_pytest_results.json` | after the Python stage | the Python acceptance results, sealed with the run id |
   | `PRODUCT_E2E_EXECUTION_RECEIPT.json` | last, after the stages ended, the stack was removed and every other step succeeded | digests, source, tree and commands of both files, and `runner_completion`: run id, start, `environment`, the exit code of `native`, `native_handoff`, `playwright`, `recorder` and `pytest`, `runner_exit_code` and `cleanup_exit_code` |

   `run_product_e2e.sh` supervises: it starts itself again with `--stages` and waits
   until that process has really ended. It alone reads `.env.e2e` and hands the resolved
   project, ports and diagnostics directory to the stages, so the stack they start is the
   one it inspects and removes. It then saves the container logs, removes the
   stack, puts the two raw files in place and deletes its private directories. Only if
   the stages and all of these steps exited 0 does it write the receipt, under a hidden
   name in the same directory. For the last step the runner process itself becomes the
   `mv` that gives it its public name, so the exit code of the rename is the exit code of
   the run, and no child can still publish once the runner is gone. `generated_at` is
   therefore the end of the whole packet.

   **Cancelling.** `INT`, `TERM` and `HUP` cancel the run until that last step begins,
   and then leave no receipt. That includes the moment in which the stages are being
   started: they are stopped as soon as the runner knows their process id, not run to
   their end. The last step first ignores these signals; from there on
   the run is no longer cancelled and ends with the result of the rename. `SIGKILL`
   before the rename leaves no public receipt either.

   A run that failed or was cancelled always exits nonzero, publishes no receipt and
   keeps the failures its stages had recorded on the "Runner status" line. The stages end
   with 0 only if they came to their end without a failure and without a signal, also
   one that somebody sent to them and not to the runner. The runner's exit code is that
   of the stages; if it is 0, that of the first log, move, cleanup or receipt step that
   failed ("Exit N after the stages: ..."); and without any failure 130, 143 or 129 for the
   signal. With several failures and signals at once, do not read more into the number
   than that the run failed. A stage whose exit could not be recorded fails the run too;
   the stages after it are then printed only.

   One execution owns `docs/evidence/e2e` from its start until its last process has
   ended. It holds a lock on that directory; a second run started meanwhile changes
   nothing and exits 75 ("Another product E2E run still owns ..."). The first thing the
   owner does is delete the earlier receipt.

   | How the run ended | Receipt |
   |---|---|
   | everything exited 0, stack and private directories removed, receipt checks passed | published |
   | a stage or a later step failed, or the receipt was refused | none; the raw files stay as diagnosis, the reasons are on stderr |
   | startup failed, the run or its receipt writer was killed, or `INT`/`TERM`/`HUP` arrived before the last step | none |
   | the rename failed, or the runner was killed just before it | none; a hidden `.PRODUCT_E2E_EXECUTION_RECEIPT.json.<run id>` stays, which no reader uses and the next run deletes first |
   | `ODP_E2E_KEEP_STACK=1` | none; keep the stack only for debugging |

   Because the receipt is a tracked file, `git status` shows it as deleted after a run
   without one; `git checkout -- docs/evidence/e2e` restores the committed (older,
   refused) copies. A mix of files from two runs is refused.

   Only that last step writes `runner_completion`, from the exit codes it observed
   itself. `generate_product_e2e_receipt.py --output <private file>` is a diagnosis of
   the two raw files: it takes no exit codes, writes no `runner_completion`, has no
   default destination, refuses the three public files, however the path is spelled, and
   only creates a new file: a name that exists, a link included, is refused.
   UAT refuses a receipt without `runner_completion`, so the raw files of a failed run
   cannot be sealed into a finished one afterwards. CI does the same after a green
   run (`collect_ci_product_e2e_evidence.py --expect-complete`), and judges the files it
   has archived: their digests, the recorded end, the source it captured at its start and
   the generation proof inside the receipt. It does not look at the working tree again, so
   the next run of the same checkout cannot change the verdict. A file that disappears
   while it is collected is named under `omitted` in `collection.json`, which is written
   in any case; with `--expect-complete` the collection then fails. `check_product_release_gate.py`
   and UAT read the files in the checkout and keep their working tree limits. Collecting a failed run and
   reading historical receipts do not need it; native records from before the runner
   wrote `environment` stay readable there, but never pass UAT or `--expect-complete`.

   **After a forced stop.** `INT`, `TERM` and `HUP` let the native fixture stop its own
   processes first. `SIGKILL`, a lost host session or an out-of-memory kill does not:
   the fixture starts its API (port 38299), Web server (port 38300) and browser in
   sessions of their own, which the runner does not reach. Look for them before the next
   run with `ss -ltnp 'sport = :38299 or sport = :38300'` and
   `pgrep -af 'intake_score_browser_server|--native-playwright-phase'`, check that they
   belong to this checkout, and stop them by process id. The compose stack and the
   PostGIS container may be left too: `docker compose -p oday-plus-e2e -f
   infra/docker/docker-compose.e2e.yml down --remove-orphans --volumes`, and
   `docker rm -f` with the container name from the block above.

   This produces drill evidence. `run_product_e2e.sh` always starts its own
   compose stack, local PostGIS and a loopback metadata emulator, and says
   `isolated_stack` in the native record, the Python file and the receipt. No other
   value is accepted, even if all three agree on it, and no option changes it. The
   run is **not** the governed staging run that §4 asks for. How evidence of a real
   staging environment is produced and accepted is decided by
   `ODP-INTAKE-MIGRATION-CUTOVER-RETIRE-261221`.

   `run_product_e2e.sh` starts the compose stack and its seed data, then runs
   `tests/integration/test_native_matching_case_command_postgresql.py::test_native_browser_password_session_and_registered_worker_read_real_persisted_result -k URL_MANUAL`.
   That fixture starts the host uvicorn API, the host production Next.js server,
   a loopback metadata emulator, and the registered worker, creates
   `ODP_NATIVE_BROWSER_SCENARIO_FILE`, runs the single 18-spec/130-test
   Playwright phase, and only after Playwright exits verifies worker errors and
   persisted URL/manual/no-URL SQL readback. `npx playwright test <spec>` alone
   has no scenario file, database, host Web server, or worker, so its native
   cases fail.

   | Mode | Selection | Cases in the UAT spec | Accepted by cutover as UAT |
   |---|---|---|---|
   | product | all 18 specs, 130 tests, `ODP_OPERATOR_PRODUCT_GATE=1` | 8; the replay case also runs the identity, manual and no-URL confirmation | yes, with same-run native verification; cutover stays blocked for its formal conditions |
   | standalone | only `operator-assisted-listing-intake.spec.ts` (no extra siblings) | 9; the confirmation is its own case | no; no runner records how it ended, so `uat`, `all` and `cutover` fail. Its cases and counts are still reported |

   The maintained entry points produce either the full 18-spec/130-test product
   packet (`run_product_e2e.sh`) or the 3-spec filtered `native5` run (direct
   pytest against `tests/support/intake_score_synthetic.py`). There is no
   maintained standalone 9-case artifact producer. The mode is read from the
   command Playwright recorded, not from the case count, and standalone mode
   rejects any extra sibling spec.

   In product mode the phase asks Playwright itself (`npx playwright test --list`,
   the 18 specs) which cases this checkout selects and compares them with the packet
   by `<spec>::<title>`. One missing case and one unrelated green case still total
   130 and are refused. The checkout therefore needs its Node modules
   (`make product-e2e-bootstrap` or `npm ci`); without them the phase fails and says
   that the selection is unknown. The same holds for a listing that contradicts itself,
   for example in its project ids or totals, even if it names 130 cases: `expected` is
   then `null` with the reason. Listing and report go through one source check
   (`inspect_playwright_sources`: `rootDir`, `configFile`, project `testDir`, and the file
   of each suite and spec), and the listing must also come from the checkout it was asked of.
   A suite may take its file from a suite around it; one that has none from either is a
   contradiction in both, even if its specs name their files.

   The phase reuses the shared parser and artifact checks in
   `delivery_toolchain/e2e/product_e2e_receipt.py` and fails closed when:
   - the report is missing, unreadable, not UTF-8, malformed or not sealed;
   - the pytest file or the receipt beside the report is missing
     or malformed, the receipt does not match both files, a stage, the runner or its
     cleanup did not exit 0, the run ids of the browser record, the Python file and the
     receipt differ, or a time is out of runner order or in the future;
   - the runner exited nonzero or reported a top-level error;
   - the sealed artifact lacks same-run `native_verification` proving
     `native_exit_code == 0`, `browser_returncode == 0`, `profile == "URL_MANUAL"`,
     `web_mode == "production"`, empty `worker_errors`, a non-empty `run_id`,
     matching `source`/`tree`, and non-empty persisted URL/manual/no-URL
     admission and match records. `validate_native_verification`, the
     function the recorder itself uses, owns these rules: a `failure` record,
     an extra or missing field, or an empty or unknown row is refused. The
     recorder has already compared `run_id` with the run's `ODP_E2E_RUN_ID`.
     `uat.json` keeps the whole record as `evidence.native_verification`,
     including the failure text, native exit and worker errors of a refused
     run. Artifacts sealed before PR #2244 (`2d40837611`) hold no such record
     and are refused. Every row must name its case: `intake_id` and `job_id` in
     both manual groups, also `parser_run_id` in parser rows, and `intake_id`,
     `match_case_id` and `outcome` in match rows. `outcome` must be `NEW`, the only
     result the producer accepts, and no two rows may share a `job_id`, a
     `parser_run_id` or a `match_case_id`. Another row may repeat a parser run or
     match case only as a reference to one of those rows. URL, parser and match rows
     must carry `confirmed_intake_id`; the no-URL rows must share one other
     `intake_id`. The set must be complete, as the
     URL_MANUAL producer leaves it: 4 rows for each of the two manual groups (one per
     successful stage job), 1 parser row and 1 match row. Fewer or more is refused. A row that
     references a `parser_run_id` or `match_case_id` must belong to the same
     `intake_id` as the row that owns that identity; cross-intake references to
     existing IDs are refused;
   - the tested commit is not this checkout. Later commits are accepted only
     in the E2E evidence files, `live_runtime_evidence.yaml`,
     `release_authority.yaml` and this release's completion evidence directory;
     uncommitted working-tree edits to `infra/assisted-listing-intake/*.yaml`
     are always rejected. `--phase cutover` applies the same check to a cached
     `uat.json`, so a product commit after the run makes both invalid;
   - the command was filtered or sharded, or reporter config/project metadata
     contradicts `workers=1`, `actualWorkers=1`, `retries=0`, `repeatEach=1`,
     `grep={}`, `tags=[]`, matching `version`, or `project=chromium`;
   - `rootDir`, `testDir`, the config file, a suite file and a spec file do not
     agree on one canonical path. A reporter path is read once: absolute paths
     under the recorded `rootDir`, all others relative to it, so
     `tests/e2e/<spec>` below `rootDir` is a different file, while a checkout that
     itself lives below a directory called `tests/e2e` is fine. Rows with a wrong
     or conflicting path count as neither listed, executed nor passed;
   - a selected case is missing, an unselected one is present, or the selection
     cannot be listed;
   - a required case is missing, undeclared, duplicated, skipped, retried,
     flaky, timed out, interrupted, failed, an expected failure, or reports
     per-attempt errors. A case that is duplicated, has no result or not exactly
     one `chromium` entry, or has an unknown attempt status counts as listed,
     not executed. So does one whose attempt has no valid `startTime` or no
     `workerIndex` of 0 or more: Playwright records both for every attempt it
     really began. An attempt that ran on the wrong worker counts as executed,
     not as passed;
   - `stats.startTime`/`stats.duration` or an attempt falls outside the
     recorded runner window, whose end is written in whole seconds and may be
     exceeded by 1 s, or an attempt ends more than 1 ms after the reporter's own
     window, that runner window ends in the future, a time or duration
     cannot be represented, or `stats` contradict the results;
   - an attempt did not run on `parallelIndex` 0, or two attempts overlap by
     more than the reporter's 1 ms precision (one worker runs one at a time).

   The sealed payload is parsed once, by `validate_raw_artifact`; the phase uses
   the projection that function has just compared with the payload. A receipt
   built in this process is not checked again. `validate_uat_drill_result`
   checks a cached `uat.json` when `--phase cutover` reads it back, with the same
   window, attempt, command, native and runner-completion rules, and reads it with
   the strict decoder: a repeated key or a non-finite number is refused. Every
   verdict a run is about to give is replaced before it starts, the summary and
   `cutover.json` first, so a failure, an unreadable input, config drift or a crash
   never leaves an earlier green one. If any of them cannot be replaced, no phase
   runs: the command exits 2, prints a refused verdict and names the files that are
   still from an earlier run. Do not use those files.

   `uat.json`, the `--uat-report` file and the two files beside it must be regular files
   or links to one. A FIFO, a device, a directory or a file without read permission is
   refused at once, and the verdict names it.

   None of the three evidence files may also be an output of the same run, whether by
   path, symbolic link or hard link. The command then leaves that file as it is, writes a
   refused verdict to every other output, prints the reason and exits 2. Keep the
   evidence outside `--output-dir`, or under names that are not `<phase>.json`.

   `uat.json` keeps three things apart. `case_counts` counts expected cases only, for
   the whole `packet` (130) and for the `intake_spec` (8), in the columns `expected`,
   `listed`, `executed` and `passed`; each column is a subset of the one before, so
   refusing one attempt of an intake case lowers `passed` by one in both rows and
   nothing else.
   `missing_packet_cases` and `unexpected_packet_cases` name the differences.
   When the selection is unknown, `packet_selection_unknown` holds the reason,
   `case_counts.packet.expected` and both lists are `null`, the other three columns
   count what the report holds, and the phase fails.
   `reported_counts` and `stats` are the reporter's own claims before any check.
8. **cutover** — governed cutover gate. Evaluates the §12 register, flag
   manifest, and live-evidence register loaded at start, and re-validates a
   cached `shadow.json` or `uat.json`. A corrupt cache never stops it from
   overwriting `cutover.json` with that run's diagnosis.

   It always comes out **BLOCKED** today, for `--phase all` and `--phase cutover`
   alike. The first reason is that independent evidence of the staging environment is
   missing: the only runner starts an isolated stack, and the live register is filled
   in by hand, so neither can show which environment was tested.
   `missing_formal_conditions` in `cutover.json` and in the printed summary lists
   every condition that is still open:
   - independent staging environment evidence (always);
   - pending §12 approvals;
   - live staging runtime evidence that is not recorded;
   - production canary units 3–7 without a recorded pass, or a spent error budget;
   - the production canary drill (always, while the first condition is open). The
     ladder is never read as complete from a cached `canary.json`.

   `blocked_reasons` begins with the same list and adds what is wrong with this run:
   an invalid UAT, an invalid shadow report, a failed drill, cached
   phases, stale canary evidence or a flag enabled too early.

   Two outcomes are possible:
   - **BLOCKED**, exit 0 (the expected state): every production flag is off and every
     drill, including a valid isolated UAT, is green;
   - **failed**, exit 1: a drill (including UAT) failed or a flag is enabled early.

   A valid isolated UAT is drill evidence. It never turns into `cutover_authorized` or
   into `transition_allowed` for a production unit.

Exit codes: `0` all executed phases passed (including cutover *correctly
blocked*), `1` a phase failed, `2` governance-config drift (fail closed).

Note: `killswitch`/`restore` share drill databases — run them in one
invocation (`--phase all`) or pass a persistent `--work-dir`.

## 3. What the drills do NOT claim

The drills execute the production adapters (durable queue/outbox/audit,
state machine, snapshot service, migration harness) against the SQLite
staging surrogate and in-memory GCS surrogate. Every report carries
`environment: staging-surrogate`, `production_ready: false`, and
`not_executed_targets` marking what still needs the live environment:

- production shadow window (≥ 7 days or 10k rows),
- live Cloud SQL PITR restore + regional failover drills,
- live staging E2E with GCS/Cloud Tasks/Pub/Sub,
- production canary units 3–7.

No legacy, SQLite, memory, fixture, or silent-fallback path is presented
as production-ready; the readiness phase proves each rejection at runtime.

## 4. Recording a §12 approval (human release authority only)

1. Owner reviews the drill evidence under
   `docs/evidence/completion/ODP-INTAKE-RELEASE-001/`.
2. Edit `infra/assisted-listing-intake/release_authority.yaml`: set the
   row's `status: approved` and fill `approver`, `approved_at` (UTC ISO),
   `evidence_ref` (link to the exact evidence file/commit).
3. Commit via a task PR. Automation must never flip a row; the harness
   treats an approved row without those fields as drift and blocks.
4. Re-run `--phase all`. Cutover unblocks only when **all** rows are approved,
   live staging runtime evidence is recorded, the current register proves
   passing results through canary unit 7, and every prior phase completed in
   that same process. A standalone `--phase cutover` never authorizes release.
   Until independent evidence of the staging environment can be supplied (§2.8),
   cutover stays blocked even when all of this holds.

### Recording live staging runtime evidence (human release authority only)

The governed input for live evidence is
`infra/assisted-listing-intake/live_runtime_evidence.yaml` — there is no
CLI override. To record it:

1. Complete the live targets in the register (production shadow window,
   live staging E2E over GCS/Cloud Tasks/Pub/Sub, live Cloud SQL PITR +
   regional failover) and collect their evidence artifacts.
2. Set each target `status: completed` with `completed_at` (UTC ISO) and a
   per-target `evidence_ref`, then set `recorded: true` with
   `recorded_by`, `recorded_at`, `evidence_ref`, and the
   `error_budget_intact` attestation.
3. As live canary units 3–7 complete, append their results under
   `canary_units` (`unit`, `passed`, `completed_at`, `evidence_ref`).
   The harness accepts a production unit as passed **only** from this
   record — never from a surrogate execution.
4. Commit via a task PR and re-run `--phase canary` after each unit result.
   After units 3–7 all pass, run `--phase all` for governed cutover.
   Cutover rejects incomplete ladders, older-register evidence, and cached
   phase summaries not produced in the current process.

The register is schema-validated fail-closed at load: `recorded: true`
missing any attestation field or required target, a completed target or
canary unit without its own evidence, or a live claim while
`recorded: false` blocks the harness as drift (exit code 2).

## 5. Enabling a production flag (after full §12 approval only)

Flags are high-risk: `FeatureFlagRegistry.enable` requires ≥ 2 recorded
approvers, and the manifest loader rejects `enabled: true` without them.

**Only `assisted_intake_v1_read` can be enabled today.** The runtime registry
(`DurableFeatureFlagRegistry` in
`shared/infrastructure/persistence/feature_flags.py`) refuses `enable` for every
other Intake flag with `INTAKE_FLAG_CONSUMER_NOT_INTEGRATED`. The reasons differ:

- `write` is partly wired. The Operator and worker writers already ask
  `NetworkListingService._refuse_cut_over_write`, which reads
  `assisted_intake_v1_write` and would refuse a legacy write to a source that has
  moved. Enabling it stays refused until the open writers are decided and the release
  authority approves; "Legacy writer wiring status" in
  `docs/operations/ODAY_PLUS_ASSISTED_LISTING_INTAKE_MIGRATION_ROLLOUT_RUNBOOK.md`
  lists each writer.
- No product code reads `shadow`, `events` or `promotion` yet.

The `shadow`, `write`, `events` and `promotion` steps below are therefore the planned
order, not commands that work now. Do not work around the refusal.

Planned canary ladder order: `shadow` → `write` (per tenant/source unit) →
`events` → `promotion`. Never enable out of order, and re-run the harness after
each unit.

## 6. Kill switch / rollback (production incident)

Triggers: see `rollback_triggers.yaml` (§5.1). On any trigger:

1. Disable the tenant/source flags (dual-approval disable is NOT required
   to disarm — disabling is always allowed) and stop new Cloud Tasks.
2. Follow the §5.2 mechanism order exactly as the kill-switch drill does;
   the drill evidence (`killswitch.json`) is the executable reference.
3. If restore is required, follow the §4 restore order (`restore.json` is
   the executable reference).
4. Capture the evidence packet fields listed in
   `rollback_triggers.yaml → evidence_packet.required_fields`.

## 7. Release check: first deployment that includes migration 000041

Applies **once per environment**: to the first release that contains
`infra/db/migrations/000041_native_intake_source_freshness.sql` (Alembic `0035`,
PR #2052, merge `6faf46c7`) when that environment has not applied it yet:

```sql
SELECT version_num FROM public.oday_plus_alembic_version;  -- below 0035: this check applies
```

A first release into an empty environment has no old API, so the check is not applicable.

**Why.** Each queued SiteScore job stores a hash of its source's
`intake.source_registry` row, and the worker compares it again before and after
inference. This covers both job types: `intake-sitescore` (queued by a promotion
approval) and `sitescore-execution` (an operator's rescore). Releases before PR
#2052 hash every column; later releases leave out the two freshness columns that
000041 adds. The two sides agree on jobs queued before the migration, but the old
API and the new worker disagree on jobs queued after it. Such a job ends with `SITESCORE_ADMISSION_CHANGED`. Migration
000042 (Alembic `0036`) only fills those two columns and adds no further risk.

**What the deploy script already does.** Before the migration,
`product_ops/deployment/deploy_cloud_run_waji.sh` pauses the scheduler and worker
triggers, waits for old executions to end (PR #2066), and records recovery state
so failed or cancelled deployments can safely restore them (PR #2069). It then
records `migration-job` while running `run_migration_compatibility_gate`
(`execute_job "migration"` and compatibility smoke), clears `migration-job`,
deploys the immutable API candidate (`--no-traffic`), deploys the scheduler and
worker candidate jobs and runs one-shot candidate validation
(`execute_job "worker" ... --max-jobs,1`), deploys the Web candidate
(`--no-traffic`) and runs candidate smoke, promotes API/Web traffic to 100%,
runs the live E2E gate, and only resumes the triggers and marks the release
committed (`record_release_recovery phase committed`,
`DEPLOYMENT_COMMITTED=true`) after live E2E passes. It does not stop the old
API, which keeps all traffic until the candidate checks pass and can still queue
work. The script needs no change, and the queue does not have to be empty.

| Step | When | Action |
|---|---|---|
| 1. Pause score submission | Before the deployment starts its migration job (`execute_job "migration"`) | Tell reviewers and operators to stop every action that queues a score: approving a promotion, retrying a score job, and requesting or retrying a rescore on the network scoring page. This is an operator instruction: no switch in the deploy script enforces it. |
| 2. Keep it paused | From the migration until the deployment commits with the new API serving 100% traffic (`DEPLOYMENT_COMMITTED=true`) | Resume only after the deployment reaches its commit point: API traffic is 100% on the new revision, the live E2E gate has passed, and the triggers have resumed. Any failure or workflow cancellation before that commit point triggers rollback/recovery (returning traffic and/or triggers to the old release, or holding triggers `PAUSED` if interrupted while the migration job is still running). |
| 3. Check for failures | After the worker trigger has resumed and the queue has been processed | Run the query below for every tenant and record the result, including "0 rows". |
| 4. Handle any rows | Before closing the check | `intake-sitescore`, `FAILED`: on the new release, an authorized reviewer retries it through `POST /api/v1/jobs/{job_id}/retry`, which repeats the admission check and stores a new hash. `sitescore-execution`: a retry is refused with `SITESCORE_REPLAY_PINNED_INPUT_CHANGED` because the request keeps its old hash, and the failed request normally also blocks a new rescore of that candidate, so escalate it. Also escalate any `DEAD_LETTER` job: it has no attempts left. |

```sql
-- workflow.jobs is tenant-isolated: without app.tenant_id the result is empty, not clean.
BEGIN READ ONLY;
SELECT set_config('app.tenant_id', '<tenant uuid>', true);
SELECT job_id, job_type, status, attempt, updated_at
FROM workflow.jobs
WHERE job_type IN ('intake-sitescore', 'sitescore-execution')
  AND status IN ('FAILED', 'DEAD_LETTER')
  AND last_error->>'code' = 'SITESCORE_ADMISSION_CHANGED'
  AND updated_at >= '<migration start, UTC>';
ROLLBACK;
```

**Rolling back.** This includes automatic traffic and trigger restoration after
a failed or cancelled/interrupted deployment before `DEPLOYMENT_COMMITTED=true`
(PR #2069). The deploy script's `EXIT` handler restores API/Web traffic and
triggers on failure, `SIGINT`, or `SIGTERM`, and the workflow's
`Restore Cloud Scheduler triggers after an interrupted release` step stops any
lingering deploy script and completes trigger restoration from the recovery
record (`finalize_release_scheduler_triggers`). If interrupted while
`migration-job` is still running or its execution status cannot be read,
`restore_scheduler_triggers` holds the triggers `PAUSED` and fails until an
operator confirms migration completion and manually restores the triggers (do
not start another release first, or it will record `PAUSED` as the original
state). That closing step restores Cloud Scheduler triggers only; if the deploy
script was force-killed mid-recovery, verify API/Web traffic separately per
`docs/deployment/GCP_DEPLOY_GUIDE.md`. Returning to a release before PR #2052
does not remove the columns (the migrations are expand-only), so the old worker
hashes them too. Jobs queued before the migration, and jobs queued by the new
API, can then fail with the same code. Keep score submission paused, repeat step
3 after the old worker has run, and handle failures as in step 4 on whichever
release stays in service. Rolling back to a release that already contains PR
#2052 does not have this problem.

**Intake installed after Alembic.** The migration job runs Alembic first and the
Intake schema second. In a new environment 000041 and 000042 therefore find no Intake
context and skip. Apply both files, in that order, once Intake is installed; until
then every source reads `UNKNOWN`. 000042 refuses to run without 000041's columns.

## 8. Verification commands (release gate)

```bash
uv run --frozen --python 3.12 python -m pytest tests/ops/test_assisted_listing_intake_release.py -q
delivery_toolchain/e2e/run_product_e2e.sh  # needs INTAKE_TEST_DATABASE_URL, see §2 uat
python3 delivery_toolchain/e2e/check_product_release_gate.py
python3 delivery_toolchain/e2e/check_product_grade_ci_gates.py --require-go --report
git diff --check origin/dev...HEAD
```

### DEV-14 record (2026-12-31)

Parent: `ODP-INTAKE-MIGRATION-CUTOVER-RETIRE-261221`; delivery: PR #2242.
The records of the earlier rounds described mechanisms that no longer exist; they
remain in git at `9db50e46f13890991100be22662d8f692d988b25`.

**What was removed.** Reading the canary history from protected `dev`, ratifying
unit entries, inferring approval times, matching the UAT receipt with a governed
object, and the `live_staging` value a caller could declare: 28 functions and
constants in `drills.py`. They served the formal release path, which belongs to
the parent task. The limits that `dev` already had are unchanged and tested with
the new first condition switched off (`environment_shown` in the release tests).

**What the review of `19424a200d` changed.** The regressions fail on that commit:

| Finding | Before | Now | Regression |
|---|---|---|---|
| `INT` sent to the stages themselves after the last one was recorded as 0 | exit 0, receipt published | nonzero, no receipt | `test_stages_that_are_cancelled_never_complete_a_run`, `test_stages_that_someone_else_interrupts_never_complete_a_run` |
| `uat.json`, the report or a file beside it is a FIFO or a link to one | waited for ever | refused at once and named, as are directories and unreadable files | `test_run_cli_refuses_an_input_that_is_no_readable_file_at_once_and_names_it` |
| an evidence file is also an output of the run | overwritten, then read as the report | left as it is; the other outputs say why; exit 2 | `test_run_cli_never_replaces_the_evidence_it_was_given` |
| permissions of new reports, receipts and the native record | owner only | those of any new file, as on `dev` | `test_run_write_concurrent_writers_publish_complete_json`, `test_runner_hands_same_run_native_result_to_the_recorder` |

Removed for it: inferring from `playwright-payload.json` whether the stages had a result,
reading a failure back from their record to choose the exit code, and their exit 0
after an interrupt. Which of several failures gives the exit code is no longer promised.

**What the review of `dc9b2446c7` changed.** The regressions fail on that commit:

| Finding | Before | Now | Regression |
|---|---|---|---|
| listing with a suite that names no file, nor does one around it | used as the selection | expected `null` with the reason, nothing compared; the report is refused for the same reason | `test_run_cli_uat_with_an_unknown_selection_keeps_what_it_saw_and_compares_nothing`, `test_run_cli_uat_judges_a_nameless_source_in_the_report_like_one_in_the_listing` |
| stop between starting the stages and knowing their process id | the whole suite ran first | stopped at once | `test_runner_that_is_cancelled_at_any_moment_stops_and_leaves_no_receipt` |
| another run starts or is about to publish while CI judges its archive | a good archive was refused | the verdict stays the same | `test_the_verdict_on_an_archive_does_not_depend_on_what_the_checkout_does_next` |
| a file disappears between the check and the read | collection aborted without `collection.json` | named under `omitted` | `test_a_file_that_disappears_while_it_is_collected_is_named_in_the_manifest` |

**What the review of `af04c375ba` changed.** The regressions fail on that commit:

| Finding | Before | Now | Regression |
|---|---|---|---|
| listing with files, `testDir` or root of another checkout, or a spec under another suite | used as the selection, or false missing and extra cases | expected `null` with the reason, nothing compared | `test_run_cli_uat_with_an_unknown_selection_keeps_what_it_saw_and_compares_nothing` |
| another run publishes while CI archives | an unfinished or mixed archive was reported complete | the archived files decide | `test_a_successful_collection_judges_only_what_it_archived` |
| packet of the runner on `dev`, whose native record has no `environment` | refused even as history | readable; still refused by UAT and `--expect-complete` | `test_packets_of_both_runner_generations_stay_readable_but_only_a_finished_run_passes` |

**What the review of `712ef171a5` changed.** The regressions fail on that commit:

| Finding | Before | Now | Regression |
|---|---|---|---|
| nine-case report without a recorded end | `uat` and `all` passed, also from the cache | refused by `uat`, `all` and `cutover`; counts kept | `test_run_cli_refuses_every_mode_without_a_recorded_end_and_keeps_its_diagnosis` |
| runner killed while its `mv` was running | receipt published afterwards | the runner is the `mv`; nothing is published | `test_runner_becomes_the_rename_that_publishes` |
| `.env.e2e` that yields another project on each reading | another stack was "removed", cleanup 0 | read once, one project throughout | `test_runner_starts_diagnoses_and_removes_the_same_stack` |
| `--output` on the file about to be published | overwritten; CI accepted a receipt without completion | exit 2; `--expect-complete` needs a valid completion | `test_generator_cannot_touch_what_a_running_product_runner_will_publish`, `test_a_successful_collection_needs_the_receipt_of_a_finished_run` |
| listing of 130 cases with another project | used as the selection | expected `null` with the reason, UAT fails | `test_run_cli_uat_with_an_unknown_selection_keeps_what_it_saw_and_compares_nothing`, `test_product_case_listing_names_each_selected_case_or_fails` |

**What the review of `5e40c63968` changed.** Each row was reproduced on
that commit, through the release CLI, the generator command or the runner:

| Finding | Before | Now | Regression |
|---|---|---|---|
| raw files of a failed run sealed again with claimed exit codes | UAT passed | the command line takes no exit codes; without `runner_completion` UAT is refused | `test_run_cli_uat_accepts_only_what_the_runner_itself_published`, `test_receipt_command_line_only_diagnoses_and_never_completes_a_run` |
| generator writing a public receipt while a runner owns it | written | exit 2 | `test_generator_cannot_touch_what_a_running_product_runner_will_publish` |
| private directory removed after publishing; a failed move hid the first exit code | nonzero exit with a green receipt possible | the rename is the last step, and a later failure hides no earlier one | `test_runner_step_that_fails_after_the_stages_fails_the_run_but_hides_nothing`, `test_runner_becomes_the_rename_that_publishes` |
| product commit after the UAT | raw report refused, cached one accepted | both refused for the same reason | `test_run_cli_judges_the_source_of_a_report_and_of_its_cached_receipt_alike` |
| cached `canary.json` that claims a complete ladder | reported as complete | never complete, all formal conditions listed | `test_run_cli_cutover_never_reads_a_finished_ladder_from_the_canary_cache` |
| passed rows without a start or worker | counted as executed | listed only | `test_uat_separates_listed_executed_and_passed_cases`, `test_run_cli_uat_checks_actual_execution_not_spec_ok` |
| selection cannot be listed | expected 0, all cases called unexpected | expected `null` with the reason, nothing compared | `test_run_cli_uat_with_an_unknown_selection_keeps_what_it_saw_and_compares_nothing` |

**What this delivery adds to the two release scripts**, by acceptance item:

| Item | Names |
|---|---|
| 1. refuse skipped, unexecuted, misnamed, contradictory and incomplete runs | `_evaluate_uat_artifact`, `_inspect_uat_config`, `_inspect_uat_selection`, `_inspect_uat_rows`, `_uat_failure_reasons`, `_uat_windows`, `_end_time`, `_within`, `_uat_source_errors`, `_uat_product_paths`, `_uat_native_errors`, `_uat_completion_errors`, `_read_runner_receipt`, `validate_uat_drill_result` |
| 2. shared parser, designated cases, denominators, diagnosis | `_uat_receipt`, `_load_expected_uat_cases`, `_split_command`; the parsing, path, native-record and selection rules stay in `product_e2e_receipt.py` (`parse_playwright_payload`, `inspect_playwright_sources`, `validate_native_verification`, `list_product_playwright_cases`) |
| 3. no stale or partial verdict | `run.py`: `_write`, `_refused`, `_refuse_all`, `_is_same_file`, `_load_existing`; `packet_files` and `read_regular_file` in `product_e2e_receipt.py` |
| 4. keep every release limit | `independent_environment_errors`, used by `run_write_canary` and `run_cutover_gate` |

**The round before.** "Before" ran the public functions of `9db50e46f1` in a
separate clone:

| Input | Before | Now | Regression |
|---|---|---|---|
| browser, Python and receipt files all say `live_staging` | passed | refused | `test_run_cli_all_refuses_a_packet_that_claims_staging_in_every_field`, `test_packet_that_claims_staging_is_refused_however_consistent` |
| register fully approved and recorded, valid isolated UAT | depended on what the packet said about itself | UAT passes, cutover BLOCKED with formal conditions only, no unit cleared | `test_run_cli_passes_an_isolated_uat_and_still_blocks_the_cutover` |
| 3 URL or 1 manual admission rows, or 2 parser rows | passed | refused | `test_native_record_without_the_complete_set_of_a_run_is_refused`, `test_run_cli_uat_refuses_native_rows_without_one_case_identity` |
| one selected case replaced by an unrelated green one (still 130) | passed | refused, both named | `test_uat_product_packet_must_hold_exactly_the_selected_cases` |
| one attempt refused | counts of the packet and of the spec had different meanings | `listed` and `executed` stay, `passed` drops by one | `test_uat_separates_listed_executed_and_passed_cases` |
| second runner, or a killed receipt writer | shared files overwritten, or a receipt left behind | exit 75 and nothing changed; receipt withdrawn | `test_runner_that_overlaps_another_changes_nothing` and the other runner tests in `test_product_e2e_bootstrap_contract.py` |

**Real packet.** The files of CI run 52854653225 (`product-e2e-acceptance` of
`5e40c63968`, tested commit `0411b07d15`; the first real run of the supervising
runner, exit 0) were read by the phases above with a clone of that commit as the
checkout: `uat` 130 of 130 and 8 of 8; `all` and `cutover` exit 0, BLOCKED, five formal
conditions. This is drill evidence, not a staging UAT. The publishing rename first ran
for real in CI run 52873140619 of `af04c375ba`, with the same result. How the end of the
stages is taken over changed after that; its first real run is the CI of the submitted commit.

**Size.** Diff against `dev` over the changed files, added/removed lines: 6241/385 at
`9db50e46f1`, 4638/379 at `5e40c63968`. The final numbers, the test times and the CI
state of the submitted commit are on PR #2242, because this file is part of that
commit.

Still open, and owned by the parent task: independent evidence of a staging
environment and its acceptance, a governed staging run, migration reconciliation,
production shadow and canary, rollback observation, the named cutover approval, and
removal of the operator path. The year-end calendar failure of `product-db (1)`
was fixed by PR #2292, which this branch contains. No flag, governance register, deployment or data was changed.
