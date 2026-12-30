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
python3 delivery_toolchain/release/assisted_listing_intake/run.py --phase all \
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
   - while any required §12 approval is pending or live staging runtime
     evidence is unrecorded, they come out **BLOCKED** — a production unit
     executing today would itself be a release failure;
   - once a unit's gates pass on protected `dev` and its entry row has landed there
     (§2.8), it is marked **CLEARED for live execution**
     (`transition_allowed: true`) — the harness never executes a production unit on
     a surrogate. `ready_for_entry: true` means only that row is missing;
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
     # and the receipt check after it to be 0.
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
   | `PRODUCT_E2E_EXECUTION_RECEIPT.json` | after the stages ended and the stack was removed | digests, source, tree and commands of both files, and `runner_completion`: run id, start, `environment`, the exit code of `native`, `native_handoff`, `playwright`, `recorder` and `pytest`, `runner_exit_code` and `cleanup_exit_code` |

   `run_product_e2e.sh` supervises: it starts itself again with `--stages`, waits
   until that process has really ended, stops whatever it left behind, removes the
   stack, and only then writes the receipt. `generated_at` is therefore the end of
   the whole packet. The Python stage writes to a private file first and only its own
   output gets the run id, so an older file is never relabelled.

   | How the run ended | Receipt |
   |---|---|
   | everything exited 0, stack removed | passed |
   | a stage or the cleanup failed | failed; the command exits with the first failure |
   | startup failed, the stages were killed, or `INT`/`TERM`/`HUP` arrived, even just after the receipt was written | none |
   | `ODP_E2E_KEEP_STACK=1` | none; keep the stack only for debugging |

   Only a `SIGKILL` of the supervisor in the moment between writing the receipt and
   its own exit cannot withdraw it; everything the receipt states is finished by then.
   An earlier receipt is deleted at the very start of the supervisor, before sourcing
   `.env.e2e`, creating the temp directory, generating a UUID, or creating the
   diagnostics directory. Because it is a tracked file,
   `git status` shows it as deleted after a run without a receipt;
   `git checkout -- docs/evidence/e2e` restores the committed (older, refused)
   copies. A mix of files from two runs is refused, and so is a receipt rebuilt by
   hand with `generate_product_e2e_receipt.py`, which has no `runner_completion` or
   whose `runner_completion.environment` disagrees with the `environment` stamped in
   both `native_verification` and `raw_pytest_results.json`. Both publishing entry
   points (`generate_product_e2e_receipt.py` and `run.py`, plus the handoff writer in
   `run_product_e2e.sh`) write through per-call same-directory temp files replaced
   atomically, and `generate_receipt` hashes and parses each raw artifact from the
   same single `read_bytes()` buffer.

   This produces drill evidence. `run_product_e2e.sh` always starts its own
   compose stack, local PostGIS and a loopback metadata emulator, and its receipt
   says `environment: isolated_stack`. It is **not** the governed staging run that §4
   asks for, and cutover refuses it as one even if its digest is registered. For the governed run, all of these must exist first:

   - staging deployed from the commit under release, with GCS, Cloud Tasks and
     Pub/Sub live, and its migration reconciliation accepted;
   - staging accounts for the operator, manager and reviewer roles, issued by
     the staging owner (never copied into this repository);
   - the product packet run against that staging environment and sealed by
     `record_playwright_results.py` with its same-run native record, by a
     supervising runner whose receipt says `environment: live_staging`. **No
     maintained command does this today**; the only caller of the recorder is
     `run_product_e2e.sh`. This stays an open release condition;
   - a governed `gs://` or `https://` object holding
     `PRODUCT_E2E_EXECUTION_RECEIPT.json` byte for byte, that the release identity
     can read, and a release authority to record its URI and digest (§4). The receipt
     holds the digests of the other two files; keep them with it.

   With those in place, check the sealed artifact, have the record approved,
   then run the whole gate in one process. The second command needs network
   access to `github.com` and read access to the governed object:

   ```bash
   git fetch origin && git status --short   # clean, on the release commit
   uv run --frozen --python 3.12 python \
     delivery_toolchain/release/assisted_listing_intake/run.py --phase uat \
     --uat-report <packet directory>/raw_playwright_results.json --output-dir <new directory>
   # Release authority registers evidence.runner_receipt.receipt_sha256 (the sha256sum
   # of PRODUCT_E2E_EXECUTION_RECEIPT.json) through a task PR (§4).
   # After that PR has merged into dev, update this checkout to it:
   git fetch origin && git merge --ff-only origin/dev
   uv run --frozen --python 3.12 python \
     delivery_toolchain/release/assisted_listing_intake/run.py --phase all \
     --uat-report <same file> --output-dir <new directory>
   ```

   `run_product_e2e.sh` starts the compose stack and its seed data, then runs
   `tests/integration/test_native_matching_case_command_postgresql.py::test_native_browser_password_session_and_registered_worker_read_real_persisted_result -k URL_MANUAL`.
   That fixture starts the host uvicorn API, the host production Next.js server,
   a loopback metadata emulator, and the registered worker, creates
   `ODP_NATIVE_BROWSER_SCENARIO_FILE`, runs the single 18-spec/130-test
   Playwright phase, and only after Playwright exits verifies worker errors and
   persisted URL/manual/no-URL SQL readback. `npx playwright test <spec>` alone
   has no scenario file, database, host Web server, or worker, so its native
   cases fail.

   | Mode | Selection | Cases in the UAT spec | Can support cutover |
   |---|---|---|---|
   | product | all 18 specs, 130 tests, `ODP_OPERATOR_PRODUCT_GATE=1` | 8; the replay case also runs the identity, manual and no-URL confirmation | yes, only with same-run native verification and committed register binding (below) |
   | standalone | only `operator-assisted-listing-intake.spec.ts` (no extra siblings) | 9; the confirmation is its own case | no, drill/schema validation only — no maintained runner produces a standalone 9-case sealed artifact |

   The maintained entry points produce either the full 18-spec/130-test product
   packet (`run_product_e2e.sh`) or the 3-spec filtered `native5` run (direct
   pytest against `tests/support/intake_score_synthetic.py`). There is no
   maintained standalone 9-case artifact producer. The mode is read from the
   command Playwright recorded, not from the case count, and standalone mode
   rejects any extra sibling spec.

   The phase reuses the shared parser and artifact checks in
   `delivery_toolchain/e2e/product_e2e_receipt.py` and fails closed when:
   - the report is missing, unreadable, not UTF-8, malformed or not sealed;
   - in product mode, the pytest file or the receipt beside the report is missing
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
     `intake_id`. Admission and parser groups may hold several rows; there is exactly
     one match row, because `identity.match_cases` is unique per Intake. A row that
     references a `parser_run_id` or `match_case_id` must belong to the same
     `intake_id` as the row that owns that identity; cross-intake references to
     existing IDs are refused;
   - the tested commit is not this checkout. Later commits are accepted only
     in the E2E evidence files, `live_runtime_evidence.yaml`,
     `release_authority.yaml` and this release's completion evidence directory;
     uncommitted working-tree edits to `infra/assisted-listing-intake/*.yaml`
     are always rejected;
   - the command was filtered or sharded, or reporter config/project metadata
     contradicts `workers=1`, `actualWorkers=1`, `retries=0`, `repeatEach=1`,
     `grep={}`, `tags=[]`, matching `version`, or `project=chromium`;
   - `rootDir`, `testDir`, the config file, a suite file and a spec file do not
     agree on one canonical path. A reporter path is read once: absolute paths
     under the recorded `rootDir`, all others relative to it, so
     `tests/e2e/<spec>` below `rootDir` is a different file, while a checkout that
     itself lives below a directory called `tests/e2e` is fine. Rows with a wrong
     or conflicting path count as neither listed, executed nor passed;
   - a required case is missing, undeclared, duplicated, skipped, retried,
     flaky, timed out, interrupted, failed, an expected failure, or reports
     per-attempt errors. A case that is duplicated, has no result or not exactly
     one `chromium` entry, or has an unknown attempt status counts as listed,
     not executed;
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
   still from an earlier run. Do not use those files. The receipt lists `listed_required_cases`, `executed_required_cases` and
   `passed_required_cases` separately against `denominator`.
8. **cutover** — governed cutover gate. Evaluates the §12 register, flag
   manifest, and live-evidence register loaded at start, and re-validates a
   cached `shadow.json` or `uat.json`. A corrupt cache never stops it from
   overwriting `cutover.json` with that run's diagnosis.

   When every §12 row is approved and live evidence is recorded, it also proves
   that the data it used is the approved data (`governance_source` in
   `cutover.json` keeps the commit and the five file digests):
   - the approved source is the current tip of protected `dev` on
     `github.com/alfloop-dev/odayplus`, read with `git ls-remote`. A local
     commit, an uncommitted edit or `--infra-dir` never authorizes;
   - the five governance files are parsed from that commit by the same loader
     and compared with the data this process loaded, and with the files on disk,
     so swapping a file before or after loading is refused;
   - the tested UAT commit must be part of that `dev` history, and `dev` may hold
     only evidence and release records on top of it. A later product change on
     `dev` makes the UAT stale even if this checkout has not been updated;
   - `live_staging_e2e_gcs_cloud_tasks_pubsub.evidence_ref` must be exactly one
     object and its digest, `gs://<bucket>/<object>#sha256:<digest>` or
     `https://<host>/<object>#sha256:<digest>`. The digest is the one of the whole
     completion receipt this run reconciled with both raw files, so another Python
     file, another receipt or another packet beside the report is refused;
   - the object is read back last (`gcloud storage cat` for `gs://`) and must hold
     exactly those bytes. Nothing is read while the approved source is missing,
     unreadable or different, or while any claim contradicts another.

   If the remote or the object cannot be read, cutover stays blocked.

   Recorded live claims must also agree with each other and with
   `canary_plan.yaml`. No time may be in the future, and:
   - the end of the whole UAT packet (`generated_at` of its receipt, not the end of
     the browser stage) <= its target `completed_at`, and every target `completed_at`
     <= `recorded_at`;
   - every production unit, unit 3 included, has been **entered** on protected `dev`
     before it started. The entry is one row in `live_runtime_evidence.yaml`:

     ```yaml
     canary_entries:
       - unit: 3
         admitted_by: "<release authority>"
         evidence_ref: "<canary.json that said ready_for_entry>"
     ```

     The row has no time field. The entry time is the time of the merge that brought
     it into `dev` (`git log --first-parent`), which nobody can write or back-date.
     A commit with duplicate or malformed `canary_entries` rows does not count as
     an entry; later deleting the duplicate only enters the unit from the cleaned
     merge.
     The records in that merge must already meet the unit's gates: the approvals it
     names, `recorded: true` with `recorded_at` at or after every completed target,
     a recorded pass of the previous unit that itself finished after that previous
     unit's own entry and matches the current register result, and, where the plan
     asks for it, an intact error budget. The unit has to finish after its entry
     landed, and no version merged before it finished may withdraw an approval, the
     live record or the previous pass. `--phase canary` reads the same protected
     `dev` history and refuses local unmerged changes to `canary_plan.yaml` or
     `live_runtime_evidence.yaml` instead of clearing units or counting unmerged
     results.

   So one task PR per step: approvals and live evidence, then the entry of unit 3;
   run unit 3; then its result together with the entry of unit 4; and so on. Local
   edits and open PRs never clear a unit. An entry merged too early stays invalid:
   remove the row, merge, and enter the unit again once its gates hold.

   A contradiction blocks every production unit in `canary.json`: none is cleared
   and the ladder is not complete. If the branch history cannot be read (no
   network, shallow clone), every production unit stays blocked, exit 0. A gate or
   entry that has simply not landed yet is pending, exit 0.

   Do not move `recorded_at` when appending canary results: it is the time the
   live staging evidence was attested, which unit 3 has to follow.

   Three outcomes:
   - **BLOCKED**, exit 0 (today's expected state): a gate is still pending — a
     §12 row, live evidence, a canary unit, the final release-authority approval,
     or a source that could not be read — with every production flag off and
     every drill (including valid UAT) green;
   - **AUTHORIZED** (`cutover_authorized: true`), exit 0: every check above
     holds, the product UAT artifact is the registered one, units 3–7 each have a
     current passing live result, and all prior phases ran in the same
     `--phase all` process. A cached report cannot authorize, so `--phase cutover`
     alone is diagnostic and remains blocked;
   - **failed**, exit 1, even when all flags are off: recorded claims contradict
     each other, the UAT run or the approved source (`evidence_contradictions`),
     a flag is enabled too early, or a drill (including UAT) failed.

   The release authority approves twice: before unit 3, as the plan requires,
   and again after unit 7. Merge the first approval into `dev` before the entry of
   unit 3, or with it; after unit 7 update the same row and merge it again. Until `approved_at`
   is at or after the last governed result, the final approval counts as pending.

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
3. Commit via a task PR and merge it before the entry row of the unit it is for: the
   records on `dev` at that merge are what the unit was started on (§2.8). Automation must
   never flip a row; the harness treats an approved row without those fields as
   drift and blocks.
4. Re-run `--phase all`. Cutover unblocks only when **all** rows are approved,
   live staging runtime evidence is recorded, the current register proves
   passing results through canary unit 7, and every prior phase completed in
   that same process. A standalone `--phase cutover` never authorizes release.

### Recording live staging runtime evidence (human release authority only)

The governed input for live evidence is
`infra/assisted-listing-intake/live_runtime_evidence.yaml` — there is no
CLI override. To record it:

1. Complete the live targets in the register (production shadow window,
   live staging E2E over GCS/Cloud Tasks/Pub/Sub, live Cloud SQL PITR +
   regional failover) and collect their evidence artifacts.
2. Set each target `status: completed` with `completed_at` (UTC ISO) and a
   per-target `evidence_ref`. The `live_staging_e2e_gcs_cloud_tasks_pubsub`
   reference must be the object and digest of the accepted product UAT
   completion receipt (`uat.json → evidence.runner_receipt.receipt_sha256`), written
   exactly as `gs://<bucket>/<object>#sha256:<digest>` (or `https://`). `completed_at`
   may not be earlier than that receipt's `generated_at`. The harness reads the object
   back and refuses a receipt that names an isolated stack, but a receipt only states
   its environment: the release authority confirms that it really was staging. Then set `recorded: true` with
   `recorded_by`, `recorded_at`, `evidence_ref`, and the
   `error_budget_intact` attestation.
3. Before each live canary unit starts, merge its `canary_entries` row (§2.8). As
   units 3–7 complete, append their results under `canary_units` (`unit`, `passed`,
   `completed_at`, `evidence_ref`).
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
other Intake flag with `INTAKE_FLAG_CONSUMER_NOT_INTEGRATED`, because no product
code reads them yet. The `shadow`, `write`, `events` and `promotion` steps below
are the planned order, not commands that work now; each needs its consumer wired
and accepted first. Do not work around the refusal.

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
python3 -m pytest tests/ops/test_assisted_listing_intake_release.py -q
delivery_toolchain/e2e/run_product_e2e.sh  # needs INTAKE_TEST_DATABASE_URL, see §2 uat
python3 delivery_toolchain/e2e/check_product_release_gate.py
python3 delivery_toolchain/e2e/check_product_grade_ci_gates.py --require-go --report
git diff --check origin/dev...HEAD
```

### DEV-14 isolated regression record (2026-12-28)

Parent: `ODP-INTAKE-MIGRATION-CUTOVER-RETIRE-261221`; delivery: PR #2242.
Tested code: `44a64c2f6438c4b775e653e4e150becf7682223d`.
Baseline: `df3b4c1f793daf566d8ef57a86f08b9eced39587` (`origin/dev`).
These are fabricated reporter inputs and disposable drill databases, **not**
a browser UAT, live migration, shadow/canary result or cutover approval.

The original baseline `run.main --phase uat` and the corrected entry point
were each called on four isolated inputs. The corrected input was wrapped
by the existing recorder; no release register was changed:

| Input | Baseline exit / passed | Corrected exit / passed | Corrected listed / executed / accepted |
|---|---|---|---|
| complete standalone positive control | 0 / true | 0 / true | 9 / 9 / 9 |
| all skipped, `spec.ok=true`, `unexpected=0` | 0 / true (false green) | 1 / false | 9 / 0 / 0 |
| unrelated `<target>.backup`, all results green | 0 / true (false green) | 1 / false | 0 / 0 / 0 |
| explicit failed attempt | 1 / false | 1 / false | 9 / 9 / 8 |

The permanent CLI regression also covers zero suites, zero specs, missing
project results and contradictory statistics (8 cases total). Boolean zero
statistics have 3 additional receipt-level checks. All 11 passed (exit 0).

First-review finding coverage:

| Finding | Existing entry / regression |
|---|---|
| 1. source and release authority | shared `validate_raw_artifact` / `verify_evidence_relationship`; stale source, exit, digest, and `--phase all` registered/unbound controls |
| 2. exact selection | product 8/130 versus standalone 9/9; both real Playwright `--list` selections; missing ninth case; product-only cutover |
| 3. file identity | root/config/project checks; 5 equivalent/nested path forms and 21 wrong/conflicting path cases |
| 4. runner failures | top-level errors, project, timing, retry and attempt status; 27 runner-contradiction cases |
| 5. malformed input | fresh UAT/all receipt replacement; malformed/UTF-8/cache cutover controls; actual CLI subprocess |
| 6. denominator | 12 listed/executed/accepted outcome cases; shared result counts; duplicate and missing-result rejection |

Full regression command (Python 3.12; the default 3.14 cannot install the
locked `pgserver` wheel):

```bash
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 uv run --frozen --python 3.12 python -m pytest \
  tests/ops/test_assisted_listing_intake_release.py \
  tests/e2e/test_acceptance_coverage.py \
  tests/tooling/test_ci_product_e2e_evidence.py -q --junitxml=<scratch>/verification.xml
```

Result: **341 passed, 1 failed, 0 skipped**, exit 1 (342 total).
Release: 258 passed / 1 failed; shared receipt regression: 69 passed,
including the previously deselected inventory check; CI evidence tooling:
14 passed. The unchanged migration cleanup CLI test exceeded its existing
30-second child-process deadline: it failed both full runs and one isolated
retry, and passed one isolated retry with bounded BLAS/OMP threads. The final
full run still failed at its same-path rejection subprocess; do not report
this suite as fully green or treat the isolated pass as resolving the timeout.
Ruff on all three changed Python files and `git diff --check` passed (exit 0).
Same-head CI and independent review must be checked on the resubmitted PR;
the earlier green CI for `a0df6a33bcfa4ffac14bf17045622f52487263d1` does not
verify this revision. No shared parser, product test, flag, runtime writer,
deployment or governance register was changed by this delivery.

### DEV-14 Round-2 anchor record (2026-12-28)

Parent: `ODP-INTAKE-MIGRATION-CUTOVER-RETIRE-261221`; delivery: PR #2242.
Base: `9e4f931eb6f9ae771859ccc0ebbde0ea8af90603` (already merged `origin/dev`
`df3b4c1f793daf566d8ef57a86f08b9eced39587`).
PR #2242 check status on `9e4f931e`: all 6 workflow runs (`CI` 52392691155,
`EMGI consumer repository boundary` 52392691117, `Tooling scope review gate`
52392691178, plus prior `a0df6a33` runs) completed `SUCCESS`; only the
`task-review-gate` status context was `FAILURE` due to Codex's Round-2 reopen.

Round-2 finding coverage within the 4 owned files:

| Finding | Existing entry / regression |
|---|---|
| 1. same-run native verification | `drills._inspect_uat_native_verification` requires sealed `native_verification` (`native_exit_code=0`, `browser_returncode=0`, `profile=URL_MANUAL`, `web_mode=production`, empty `worker_errors`, matching `source`, non-empty URL/manual/no-URL admissions & match); 12 CLI `uat`/`all` negative cases. **External blocker**: `run_product_e2e.sh` / `record_playwright_results.py` do not yet emit `native_verification` (owned by `DEV-FIX-616B9C8B365363B0` / `DEV-FIX-566894C65FA2F9DD`). |
| 2. governance trust boundary | `drills.governed_infra_errors` rejects alternate `--infra-dir`, uncommitted/drifted files under `infra/assisted-listing-intake/`; `_uat_source_errors` rejects uncommitted governance YAML; `uat_authorization_errors` requires `gs://`/`https://` external URI and timezone-aware chronological ordering (`target >= uat_ended`, `recorded >= targets`, `canary >= target`, `Release authority >= latest evidence`). |
| 3. nested bad cache | `validate_uat_drill_result` and `_uat_result_failure_reasons` type-check `test_id`, `mode`, `artifact_sha256`, and `attempt.status` before hashing/set lookup; 5 formal CLI `cutover` regressions overwrite stale green `cutover.json` with `rc=1` and fresh diagnosis. |
| 4. standalone + sibling | `_evaluate_uat_artifact` enforces `seen_specs == {DEFAULT_UAT_SPEC}` and exact length in standalone mode and re-runs `validate_uat_drill_result` before writing `uat.json` (and in `run.py` before writing); formal CLI regression confirms `rc=1`, failed `uat.json`, and matching `summary["uat_validation_errors"]`. |
| 5. reporter config, attempt errors, timing | `_inspect_uat_config` checks `workers=1`, `actualWorkers=1`, `retries=0`, `repeatEach=1`, `grep={}`, `tags=[]`, `version`; `_inspect_uat_suites` requires `attempt.errors=[]` and no `attempt.error`; `_evaluate_uat_artifact` checks `stats` window inside `run` window and attempts inside both windows; 16 contradiction cases plus real committed `raw_playwright_results.json` shape check. |
| 6. denominator accuracy | Single-pass `_inspect_uat_suites` excludes wrong-path and conflicting suite/spec rows from `listed`/`executed`/`passed`, counts zero-project-results and unknown attempt status as listed-not-executed, excludes duplicates from `passed_required_cases` (`listed=8, executed=8, passed=7`). |
| 7. reproducible runbook | §2.7 adds `make product-e2e-bootstrap`, host production Web build env/command, PostGIS + host API/Web/worker prerequisites, removes unproducible standalone 9-case runner claim, and notes the open `native_verification` producer gap; §2.8 aligns governance trust boundary and cache re-validation. |

Full 3-file regression command (Python 3.12):

```bash
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 uv run --frozen --python 3.12 python -m pytest \
  tests/ops/test_assisted_listing_intake_release.py \
  tests/e2e/test_acceptance_coverage.py \
  tests/tooling/test_ci_product_e2e_evidence.py -q --junitxml=/tmp/dev14-r2-verification.xml
```

Result: **387 passed, 1 failed, 0 errors, 0 skipped**, exit 1 (388 total).
Release: **304 passed / 1 failed** (305 total); shared receipt regression:
**69 passed** (including inventory); CI evidence tooling: **14 passed**.
`ruff check` on the three changed Python files and `git diff --check` passed
(exit 0).

Timeout diagnosis on the single unchanged failure
(`test_original_migration_cleanup_cli_uses_new_copy_and_preserves_wal_source`):
the 30-second subprocess limit was NOT altered. Running
`uv run --frozen --python 3.12 python -X importtime -c "import product_ops.migrations.assisted_listing_intake.migrate"`
under host load (`load average: 24.12, 25.20, 23.30`) measured **70.4s**
cumulative import time (`shared.infrastructure.persistence` accounted for
`56.0s`), so the child timed out during module import before executing SQLite
rollback work. Do not claim this suite is fully green.

Open external blockers at that time (superseded by the Round-3 record below):
1. `DEV-FIX-616B9C8B365363B0` (`blocked`) still owns `run_product_e2e.sh` /
   `intake_score_synthetic.py` / `test_native_matching_case_command_postgresql.py`;
   no existing `origin/dev` producer seals same-run `native_verification` into
   `raw_playwright_results.json`.
2. `DEV-FIX-566894C65FA2F9DD` (`in_progress`) is not yet merged to `origin/dev`
   (branch tip observed at `1a49f795f24525cd35dab914131c74230b93c553`).

### DEV-14 Round-3 anchor record (2026-12-29)

Tested code: `8124c5dd6d5e463fe59510827b58130bd5db0671`, which contains
`origin/dev` `1159b5cddabd20ef75854038305b0b2706fc83b8` (PR #2257 included).
Later commits in this round change this document only.

**The 30-second timeout is host load on a heavy import, not a DEV-14
regression.** The limit, the assertions and the CLI are unchanged.

| Check of `test_original_migration_cleanup_cli_uses_new_copy_and_preserves_wal_source` | Result |
|---|---|
| candidate and `origin/dev` copy, same time, same host (load 24-34 on 4 cores) | both fail at the first CLI call, `TimeoutExpired` at 30 s |
| CLI `--help`, 3 runs each, candidate / `origin/dev` | wall 72-103 s / 88-160 s; CPU 10.2-10.5 s / 12.0-13.0 s; waiting for a CPU 59-93 s / 76-145 s |
| CI on `a5b83ee82c` (run 52414643150, `product-lint-unit (1)`) | executed (its id is in the shard receipt) and passed within 30 s |

The import itself is also heavier than the CLI needs. With pandas, scipy,
sklearn, evidently and mlflow replaced by stubs it takes 3.6 s of CPU instead of
about 9-13 s. All of them are loaded at the top of one file outside this card:
`modules/learninghub/infrastructure/__init__.py` (lines 3 and 8). It is reached
from `shared/infrastructure/persistence/model_ready.py:32` and
`repositories.py:92,100`. `modules/learninghub/application/release.py:70` takes
the same names at import time, so a fix there must defer both. DEV-14 does not
change these files.

**Native record contract.** Before this round the gate accepted nine records
that the producer never writes for a verified run: missing, blank or non-string
`run_id`, a `failure` text, an extra field, an empty row, an unknown row key, a
null row value, and an extra `source` key. All nine are now refused, with
formal `uat` and `all` CLI regressions.

**Isolated composition with PR #2244** (`6dcbb72866570e469dbc810fbd44b807865f48b0`,
not merged; a private clone, so not evidence for a merged version). The real
`write_native_verification_result`, the handoff block taken from
`run_product_e2e.sh`, the #2244 recorder and `run.py --phase uat` were chained.
The browser report was synthetic:

| Case | Recorder / UAT exit | UAT passed |
|---|---|---|
| same run | 0 / 0, `native_run_id` equals the run's id | true |
| native exit 1; worker failure file; other `run_id`; other tree; empty matches | 1 / 1 | false |
| recorder called without the native record | 0 / 1 | false |

The #2244 `validate_native_verification` and this gate agree on all ten probe
records. After #2244 merges, the shared function replaces the local check.

**Regression** (Python 3.12, one BLAS/OMP thread, original limits, three
parallel parts whose totals match the collected count):

| Files | Candidate `8124c5dd` | Composition with #2244 |
|---|---|---|
| `test_assisted_listing_intake_release.py` (315) | 314 passed, 1 failed | 314 passed, 1 failed (2 Playwright `--list` cases needed a second call with Node modules) |
| `test_acceptance_coverage.py` (69) | 69 passed | not run here, belongs to #2244 |
| `test_ci_product_e2e_evidence.py` (14) | 14 passed | not run here, belongs to #2244 |
| `test_product_e2e_bootstrap_contract.py` (34) | 34 passed | not run here |

The one failure in each column is the 30-second timeout above. The local suite
is therefore not fully green; CI on the pushed commit decides that case.

Before review submission: PR #2244 must merge, this branch must take the new
`dev`, the shared validator must replace the local one, and one real
`run_product_e2e.sh` artifact from that commit must be checked. None of the
above is formal UAT, migration acceptance or cutover authorization.

### DEV-14 Round-4 record (2026-12-30)

Tested code: `9bd5402fffc2c384be9239a598278f068fad45c6`, which contains
`origin/dev` `2d40837611dc09a366caf184c8a9777f9396f167` (PR #2244 merged).
Later commits in this round change this document only. This record replaces the
open items of the Round-2 and Round-3 records above.

**One native rule.** `drills._inspect_uat_native_verification`, its field sets
and the four copied summary fields (`native_verified`, `native_run_id`,
`native_exit_code`, `native_profile`) are gone. The recorder, the `uat` phase,
the cached `uat.json` check and the cutover gate all call
`product_e2e_receipt.validate_native_verification`. `_inspect_uat_suites` no
longer repeats report rules that `parse_playwright_payload` owns. It keeps the
canonical path rule, the listed/executed/passed split and the attempt error text.

**One record through every entry point.**
`test_product_runner_record_decides_uat_cache_and_cutover` runs the real
`write_native_verification_result`, the handoff block read from
`run_product_e2e.sh`, the recorder, `--phase uat` and a cached
`--phase cutover`. The browser report is synthetic and has 8 of 8 cases passed
in every row:

| Case | Handoff / recorder / UAT / cutover exit | UAT |
|---|---|---|
| same run | 0 / 0 / 0 / 0 | passed, cutover still not authorized |
| native exit 1; worker failure file; no result; browser exit 1 | 1 / 1 / 1 / 1 | refused, failure text kept |
| other `run_id`; other tree; empty match rows | 0 / 1 / 1 / 1 | refused, failure text kept |
| recorder called without the native record | 0 / 0 / 1 / 1 | refused |

With the native check removed in a scratch copy, 12 of these tests fail.

**Real `run_product_e2e.sh` artifacts.** Both come from merge-queue CI. Each was
given to `--phase uat` and then a cached `--phase cutover`, with a clone at the
tested commit as the source. Neither contains the DEV-14 code.

| CI run / tested commit | Artifact | Gate |
|---|---|---|
| 52662290084 / `cf389411aa`, before #2244 | 130 of 130 passed, 8 of 8 UAT cases passed, no native record | exit 1 / 1, only error: missing same-run `native_verification` |
| 52676367995 / `cb61e77b51`, with #2244 | 110 passed, 1 failed (`socket hang up` in `operator-network-assisted-intake.spec.ts`), 19 skipped, 8 of 8 UAT cases passed, native exit 1 | exit 1 / 1, native failure and attempt error text kept |

The passing artifact must come from the reviewed commit itself, so its run id,
digest and gate result are recorded on PR #2242 and not in this file.

**Regression** (Python 3.12, one BLAS/OMP thread, original limits):

| Files | Result |
|---|---|
| `test_assisted_listing_intake_release.py` (335) | 335 passed, 0 failed, 0 skipped, exit 0 |
| `test_acceptance_coverage.py`, `test_ci_product_e2e_evidence.py`, `test_product_e2e_bootstrap_contract.py` (462) | 462 passed, 0 failed, 0 skipped, exit 0 |

**The 30-second timeout no longer occurs.** The limit and the assertions of
`test_original_migration_cleanup_cli_uses_new_copy_and_preserves_wal_source`
are unchanged. It passed in the full run (9.2 s for all three CLI calls), and
again alone at the same time as an `origin/dev` copy (7.6 s and 9.2 s). One
`rollback` CLI call, three runs each, both copies at the same time:

| Stage | Candidate | `origin/dev` `2d40837611` |
|---|---|---|
| process start | 0.05-0.09 s | 0.05-0.25 s |
| import, wall / CPU | 1.6-2.7 s / 1.3-1.5 s | 2.1-4.5 s / 1.7-1.9 s |
| WAL rollback, wall / CPU | 0.06-0.48 s / 0.03 s | 0.05-0.16 s / 0.03 s |

Host load was 7.6-16.1, lower than the 24-34 of Round 3. The import itself also
became lighter: importing the CLI took 10-13 s of CPU in Round 3 and now loads
none of mlflow, evidently, scipy, sklearn, pandas or `modules.learninghub`. The
base has the same result, so this comes from `dev`, not from DEV-14.

CI run 52631797244 on the previous head `14d11fc414` finished with 29 jobs
passed and one skipped (`Request automatic dev release after checks`). It does
not verify this head.

Still open, and not claimed here: a governed staging run (§2.7), migration
reconciliation, production shadow and canary, cutover approval, and removal of
the operator path. No flag, governance register, deployment or data was changed.

### DEV-14 Round-5 record (2026-12-30)

Starts from `bc355ad70dac15940f6fbc2c66a07db6faacc0dd` with `origin/dev`
`05c50890f2ff70d6566306ab547f7087a24e2614` merged. Where it differs, this record
replaces the earlier ones; `drills.governed_infra_errors` named in Round 2 is
gone. The counterexamples were first reproduced on the starting commit.

| Fourth-review finding | Before | Now | Regression |
|---|---|---|---|
| 1. extra `tests/e2e/` level in a suite path | exit 0, 8 of 8 passed | exit 1, 0 listed | `test_uat_rejects_same_name_and_conflicting_files`, `test_uat_accepts_both_reporter_path_forms_from_any_checkout` |
| 2. unreviewed governance data | a local commit authorized | bound to the `dev` tip, the loaded data, the disk and the registered object | `test_cutover_binds_the_data_it_used_to_the_approved_source`, `test_run_cli_all_separates_contradictory_claims_from_pending_gates` |
| 3. native rows without one case identity | accepted | still accepted in this round; closed in Round 6 | `test_run_cli_uat_refuses_native_rows_without_one_case_identity` |
| 4. overlapping attempts, wrong project | exit 0; wrong project counted as executed | exit 1; not executed | `test_uat_single_worker_attempts_may_touch_but_not_overlap`, `test_uat_separates_listed_executed_and_passed_cases` |
| 5. huge duration, calendar edge, cached attempt outside the window | uncaught `OverflowError`; cached attempt accepted | exit 1, old `cutover.json` replaced | `test_run_cli_cutover_overwrites_green_receipt_on_a_bad_cached_uat` |
| 6. contradictory canary claims with all flags off | exit 0 | exit 1; pending gates stay exit 0 | `test_run_cli_all_separates_contradictory_claims_from_pending_gates` |
| 7. runner failure followed by an old report | UAT step still ran | UAT step skipped | `test_runbook_uat_block_only_consumes_the_report_of_a_runner_that_passed` |
| 8. repeated parsing and checks | payload parsed twice, receipt checked four times | one parse, no second check in the same process | `test_uat_requires_a_successful_sealed_run_of_the_current_source` |

Finding 3 belonged to `validate_native_verification` in
`delivery_toolchain/e2e/product_e2e_receipt.py`, outside this task's files. This
round kept 13 strict expected failures as evidence; Round 6 removed them.

**Real packets**, formal `--phase uat`, then a cached `--phase cutover`, in a
clone at each tested commit:

| CI run / tested commit | Packet | UAT |
|---|---|---|
| 52681795965 / `25f58522d3` | 130 of 130 passed, 0 skipped, native 0 | exit 0, 8 of 8 |
| 52675446755 / `2d40837611` | 130 of 130 passed, 0 skipped, native 0 | exit 0, 8 of 8 |
| 52676367995 / `cb61e77b51` | 110 passed, 1 failed, 19 skipped, native 1 | exit 1 |
| 52662290084 / `cf389411aa` | 130 of 130 passed, no native record | exit 1 |

The smallest gap between two attempts in the first packet is 3 ms, so the 1 ms
overlap limit does not reject a real run. These are isolated CI runs. None of
this is formal UAT, migration acceptance or cutover authorization.

### DEV-14 Round-6 record (2026-12-30)

Tested code: `d76eb06e268d6593d47df3c25ec64e1aacd091e3`, which contains
`origin/dev` `01acfd0fa95e718a443c6feb3cd87d6a9c574f23` (PR #2284 merged). The
later commit in this round adds this record only.

**Finding 3 is closed.** `validate_native_verification` now requires the case
identity of every row and compares it across rows. `drills.py` and `run.py` did
not change; they already call that function. The 13 expected failures are now
normal regressions, with three missing variants added. Each of the 16 cases
checks the refusal reason, that the native record is the only reason, and that a
cached `--phase cutover` also exits 1. Records with one row and with several rows
per group pass. With the validator from before PR #2284 swapped in, in memory,
all 16 fail and the two accepted records still pass.

The other seven fourth-review findings keep the Round-5 behavior and regressions
listed above; all of them ran in the release suite below.

**Real packets**, formal `--phase uat`, in a clone at each tested commit:

| CI run / tested commit | Packet | UAT |
|---|---|---|
| 52706393799 / `2380965a2c` (Round-5 head) | 130 of 130 passed, 0 skipped, native 0 | exit 0, 8 of 8 |
| 52681795965 / `25f58522d3` (Round-4 head) | 130 of 130 passed, 0 skipped, native 0 | exit 0, 8 of 8 |
| 52676367995 / `cb61e77b51` | 110 passed, 1 failed, 19 skipped, native 1 | exit 1 |
| 52662290084 / `cf389411aa` | 130 of 130 passed, no native record | exit 1 |

A cached `--phase cutover` authorized none of them. It exits 1 for the two
passing packets as well, because the output directory held no receipts of the
other drill phases; it reports no UAT error for them. None of these runs tested
the Round-6 code: the packet of the reviewed commit is recorded on PR #2242.

**Regression** (Python 3.12, one BLAS/OMP thread, original limits, host load
about 20 on 4 cores):

| Files | Result |
|---|---|
| `test_assisted_listing_intake_release.py` (419) | 419 passed, 0 failed, 0 skipped, no expected failure, exit 0 |
| `test_acceptance_coverage.py` (472), `test_ci_product_e2e_evidence.py` (59), `test_product_e2e_bootstrap_contract.py` (34) | 565 passed, 0 failed, 0 skipped, exit 0 |

Still open, and owned by the parent task: a governed staging run (§2.7),
migration reconciliation, production shadow and canary, rollback observation,
the named cutover approval, and removal of the operator path. No flag,
governance register, deployment or data was changed. None of this is formal UAT,
migration acceptance or cutover authorization.

### DEV-14 Round-7 record (2026-12-30)

Tested code: `7454eb06e50546f212e8321ab629c0b171a4f4ab`, which contains
`origin/dev` `5f5d562472` (PR #2256 merged). The later commit in this round adds
this record only.

All eight findings of the fourth review are answered. "Before" was measured by
running the new cases against the unchanged Round-6 code (`08828916c1`) in a
separate clone; a small shim only supplied the names the tests import.

| Finding | Before | Now | Regression |
|---|---|---|---|
| 1. later product change on protected `dev` | exit 0, authorized | contradiction, exit 1; evidence and release records on top are still accepted | `remote_product_change`, `remote_release_record` in `test_run_cli_all_needs_approvals_in_force_and_a_source_the_branch_still_ships`; `test_evidence_relationship_can_be_checked_against_another_branch_tip` |
| 2. entry approvals and unit order | approvals dated or merged after unit 3 authorized cutover; a contradictory register still cleared units | approvals must have been on `dev` before the unit finished; a contradiction clears no unit; unreadable or shallow history stays blocked | the other cases of the same test; `test_canary_clears_nothing_while_the_register_contradicts_itself` |
| 3. runner that did not finish | a green browser artifact alone passed, also after a failed Python stage, an interruption or with an older receipt | the same-run receipt, written last, must hold five stage exits of 0 and both file digests, source, tree, command and times | `test_run_cli_uat_needs_the_receipt_of_a_runner_that_finished`, `test_runner_writes_the_receipt_last_with_every_stage_exit`, `test_runner_that_stops_early_leaves_no_receipt`, `test_receipt_records_that_its_own_runner_finished` |
| 4. seal inside the governed object | missing or wrong seal authorized | contradiction, exit 1 | `object_without_seal`, `object_with_other_seal` |
| 5. untrusted or unreadable input | duplicate key and non-finite cache accepted; closed directory, long name or bad UTF-8 crashed and left the old green file | strict decoder; every verdict is replaced before the run starts | `test_run_cli_leaves_no_green_verdict_when_an_input_cannot_be_trusted_or_read`, `test_run_cli_replaces_old_verdicts_even_when_the_run_stops_early` |
| 6. time and path tolerance | reporter overrun of 2 ms and 500 ms accepted; a checkout below `tests/e2e` got a wrong file name | 1 s for the runner's whole seconds, 1 ms for the reporter; paths resolved once from `rootDir` | `test_uat_applies_each_clock_precision_only_to_its_own_window`, `test_reporter_paths_resolve_against_the_reports_own_root` |
| 7. native outcome and jobs | outcome other than `NEW` and a job shared by two rows accepted | refused in `validate_native_verification`; one and several rows still pass | `test_native_match_that_is_not_a_new_listing_is_refused`, `test_native_rows_that_claim_the_same_job_are_refused` |
| 8. fixture count and §2.7 block | count 129 depended on a file that changes; the block went on after a failed step and waited for PostGIS without limit | count derived from the inventory; the block stops at the first failure, waits at most 60 attempts and always removes its own container | `test_uat_reads_the_real_recorded_reporter_shape`, `test_runbook_uat_block_stops_at_the_first_failure_and_cleans_up` |

On the Round-6 code 58 of the 174 selected release cases and 23 of the 24 shared
cases failed. Those that passed there are accepted inputs and refusals that
already worked.

**One defect found while testing this round:** past approval registers were first
parsed together with the other governance files of the current `dev` tip, so one
broken file there made an approved unit look unapproved. Each version is now read
with the files of its own commit (`2a36f5b220`).

**Real packets.** The receipts of earlier CI runs, such as 52706393799, have no
`runner_completion`, so UAT refuses them now. The packet of the reviewed commit is
recorded on PR #2242.

**Regression** (Python 3.12, one BLAS/OMP thread, original limits, host load
25 to 40 on 4 cores):

| Files | Result |
|---|---|
| `test_assisted_listing_intake_release.py` (543, in 3 processes) | 543 passed, 0 failed, 0 skipped, each exit 0 |
| `test_acceptance_coverage.py` (489) | 489 passed, 0 failed, 0 skipped, exit 0 |
| `test_product_e2e_bootstrap_contract.py` (41), `test_ci_product_e2e_evidence.py` (59) | 100 passed, 0 failed, 0 skipped, each exit 0 |

**CI.** Run 52771458757, attempt 1, on the Round-6 commit ended red only in
`product-db (1)`: 1 failed, 1231 passed. The case is
`test_native_workflow_actions_use_live_sql_registry_directory_and_approver`, with
`INTAKE_WORKFLOW_POLICY_UNAVAILABLE`. Its fixture calendar ends on 2026-12-31
(`tests/intake_registry_fixture.py:65`) and the test asks for "now plus one day".
Run 52776341385 of an unrelated branch failed the same way. That file is outside
this task and needs its own fix.

Still open, and owned by the parent task: a governed staging run (§2.7),
migration reconciliation, production shadow and canary, rollback observation,
the named cutover approval, and removal of the operator path. No flag,
governance register, deployment or data was changed. None of this is formal UAT,
migration acceptance or cutover authorization.

### DEV-14 Round-8 record (2026-12-30)

Tested code: `4c015282564dbf6e539cdb0486ac89cfcd1d1483`, on
`origin/dev` `5f5d562471`. The later commit in this round changes this runbook only.

All seven findings of the fifth review are answered. "Before" was reproduced through
the public commands in a separate clone of the reviewed commit (`a3b2d188f3`), for
finding 6 through the shared validator, and for finding 2 by reading the script. Test and function names in
older records above that no longer exist were replaced in this round.

| Finding | Before | Now | Regression |
|---|---|---|---|
| 1. governed object covers one file | replacing the local Python file and rebuilding the receipt still authorized cutover | the registered digest and the governed object are the whole completion receipt; `environment: isolated_stack` is never accepted as live | `isolated`, `swapped_pytest`, `rebuilt_packet`, `browser_digest`, `other_digest` in `test_run_cli_all_phase_authorizes_only_a_registered_product_run`; `object_differs` in `test_run_cli_all_separates_contradictory_claims_from_pending_gates` |
| 2. runner vouched for its own exit | receipt written before the exit, cleanup failure hidden by `\|\| true`, shared pytest file | a supervisor observes the real exit and the cleanup, then writes; one run id on browser record, Python file and receipt | `test_runner_records_how_the_stages_and_the_cleanup_really_ended`, `test_runner_that_is_stopped_leaves_no_receipt_and_no_stack`, `test_runner_that_keeps_its_stack_claims_no_completion`, `test_pytest_stage_seals_only_what_it_ran_itself`, `test_python_results_of_another_execution_do_not_complete_a_run` |
| 3. end of the packet | registration between browser end and packet end, and future times, accepted | raw report and cached `uat.json` share one end, the receipt's `generated_at`, and one upper bound, now | `target_before_packet_end` in `test_run_cli_all_separates_contradictory_claims_from_pending_gates`; `receipt_from_the_future`, `pytest_ends_in_the_future` in `test_run_cli_uat_needs_the_receipt_of_a_runner_that_finished`; `future_end`, `future_pytest` in `test_run_cli_cutover_overwrites_green_receipt_on_a_bad_cached_uat` |
| 4. entry of the first and later units | a local, unmerged approval cleared unit 3; start time unknown | an entry row counts from its merge into `dev`, and that version must already meet the gates | `test_run_cli_canary_clears_the_first_unit_only_from_the_protected_branch`, `test_run_cli_all_needs_every_unit_entered_on_gates_the_branch_already_met` |
| 5. object read too early | object read although the source had drifted | zero reads when the source is missing, different or unverifiable, or a claim contradicts another | `test_cutover_binds_the_data_it_used_to_the_approved_source` and the read counter in the three `all` tests above |
| 6. native identities | repeated `parser_run_id` and `match_case_id` accepted | refused in the shared `validate_native_verification`, as are two match cases of one Intake and references to rows that do not exist; several different parser rows still pass | `test_native_rows_that_claim_the_same_parser_run_are_refused`, `test_native_record_with_a_second_match_of_one_intake_is_refused`, `test_native_rows_may_refer_to_one_identity_but_not_contradict_it` |
| 7. first write fails | an old authorized `cutover.json` and total report stayed | the final verdicts are withdrawn first, files are replaced whole; if one cannot be replaced no phase runs, exit 2, and the stale files are named | `test_run_cli_all_that_cannot_write_leaves_no_verdict_that_counts` |

**Regression** (`uv run --frozen --python 3.12 python -m pytest -q`, one BLAS/OMP
thread, original limits, host load about 12 to 14):

| Files | Result | Duration |
|---|---|---|
| `test_assisted_listing_intake_release.py` (589, `-n 3`) | 589 passed, 0 failed, 0 skipped, exit 0 | 586 s |
| `test_acceptance_coverage.py` (501) | 501 passed, 0 failed, 0 skipped, exit 0 | 338 s |
| `test_product_e2e_bootstrap_contract.py` (46), `test_ci_product_e2e_evidence.py` (59) | 105 passed, 0 failed, 0 skipped, exit 0 | 231 s |

The runbook was still being edited during that run, so the cases that execute its
§2.7 block were run again on the final text: exit 0.

`run_product_e2e.sh` was tested here with stand-ins for Docker, Playwright and
pytest only. Its first real run with the supervisor is the
`product-e2e-acceptance` job of this round's CI; the result is recorded on PR #2242.

**CI of the reviewed commit.** Run 52794226712, attempt 1, on `a3b2d188f3`:
only `product-db (1)` failed, and with it the summary job `product`: 1 failed,
1231 passed in 1336 s. The case is
`test_native_workflow_actions_use_live_sql_registry_directory_and_approver`; the
next-day pause returned 503 `INTAKE_WORKFLOW_POLICY_UNAVAILABLE` at 17:47 UTC,
which is 01:47 on 2026-12-31 in Taipei. The fixture calendar evaluated for that
moment refuses with "Registry calendar coverage is unavailable" and accepts 15:59
UTC, so the cause is its last day, 2026-12-31. The fix is PR #2292, outside this
task. Until it is merged and synced here, this job stays red.

Limits: `canary_entries` is read by this harness only; the loader in
`intake_release_governance.py` ignores the row. No maintained command produces a
`live_staging` receipt yet (§2.7), so cutover cannot be authorized today.

Still open, and owned by the parent task: a governed staging run, migration
reconciliation, production shadow and canary, rollback observation, the named
cutover approval, and removal of the operator path. No flag, governance register,
deployment or data was changed. None of this is formal UAT, migration acceptance or
cutover authorization.

### DEV-14 Round-9 record (2026-12-30)

Tested code: `271261a55d7f346f4145af95f25c5f7249910f14` (anchored on top of
`d4c7806b1078c43731865f150f2092314328bd1a`, PR #2242 → `dev`). Later edits in
this round update only two stale test fixtures (`opened=False` and pytest
`environment`) and this runbook record.

All six findings of the sixth review (v37 reopen
`646007652fa54940b9edbf54d3e0b17f`) were reproduced in isolation before fixing
and re-verified after fixing via the formal entry points:

| v37 finding | Before | After | Regression |
|---|---|---|---|
| 1. isolated raw repackaged as `live_staging` | `generate_receipt` returned `passed`; `run_uat` passed; `uat_authorization_errors` returned `[]` | `environment` stamped in `native_verification` and `raw_pytest_results.json`; `validate_runner_completion`, `uat_authorization_errors`, and `check_governed_uat_object` all require matching `live_staging` | `test_receipt_records_that_its_own_runner_finished[repackaged live]`, `test_run_cli_all_phase_authorizes_only_a_registered_product_run[repackaged_isolated_as_live]` |
| 2. retroactive canary ratification & historical duplicate entries | unit 3 completed before its own entry when unit 4 entered then edited after unit 4 entered → accepted; duplicate `canary_entries` row later deleted still used earlier timestamp | `_unmet_snapshot_gates` requires predecessor pass after its own entry and identical to current register; `canary_entry_state` skips snapshots with malformed/duplicate `canary_entries` rows; same-merge `result_and_next_entry_in_one_merge` still passes | `unit3_before_own_entry_retro_after_unit4`, `unit3_before_own_entry_retro_between_3_and_4`, `historical_duplicate_entry_deleted`, `result_and_next_entry_in_one_merge` |
| 3. formal `--phase canary` trusted local unmerged rules/results | local gate removal + unmerged unit 3 result gave `rc=0`, `passed=true`, `transition_allowed=true`, `live_result_recorded=true` | `read_governance_history` compares tip via shared `_compare_governance_tip`; `run.py --phase canary` always reads it; `run_write_canary` evaluates production units from `tip_config` and fails closed (`rc=1`, `live_register_consistent`) on local drift while preserving genuine pending/offline diagnostics | `local_gate_removed`, `local_completed_unit_added`, `entry_only_local`, `evidence_only_local`, `no_entry_yet`, `entry_landed`, `branch_unreadable` |
| 4. early startup failure left prior green receipt | `ODP_E2E_DIAGNOSTICS_DIR` as regular file failed `mkdir` before `rm -f`; old receipt survived and passed `run_uat` | `run_product_e2e.sh` removes `PRODUCT_RECEIPT` before env sourcing, `mktemp`, UUID, `date`, and `mkdir`, and removes stale diagnostics only when `DIAGNOSTICS_DIR` is a directory | `test_runner_early_startup_failure_invalidates_prior_receipt` (`diagnostics_is_file`, `tmpdir_is_file`, `uuid_fails`, plus re-entry) |
| 5. native cross-intake ID references | `pure_manual_admissions[0]` referencing URL case's `parser_run_id` / `match_case_id` passed `validate_native_verification` | `validate_native_verification` tracks owning `intake_id` per ID and rejects cross-intake references; same-intake multi-row references remain accepted | `test_native_cross_intake_references_are_refused`, `test_run_cli_uat_refuses_native_rows_without_one_case_identity` (`manual-refs-url-parser`, `manual-refs-url-match`) |
| 6. fixed temp publish & raw double-read | concurrent `_write_whole` hit 3 `FileNotFoundError`s on `.out.json.tmp`; `generate_receipt` read raw file twice and returned `exit_code=0` after mid-read swap | `_write_whole`, `run._write`, and `run_product_e2e.sh` handoff use per-call `tempfile.mkstemp` in the target directory + atomic `os.replace` with cleanup; `generate_receipt` hashes and parses one `read_bytes()` buffer | `test_write_whole_concurrent_writers_and_single_read_generation`, `test_run_write_concurrent_writers_publish_complete_json` |

**Regression** (`OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 uv run --frozen --python 3.12 python -m pytest -q`,
host load 14.9–22.9 on 4 cores; production code unchanged between the full runs
and the two targeted fixture reruns):

| Suites | Result | Duration |
|---|---|---|
| `test_assisted_listing_intake_release.py` (598, `-n 3`) | 597 passed, 1 stale fixture failed (`opened=False` rerun passed) → **598 passed, 0 failed, 0 skipped** | 625 s |
| `test_acceptance_coverage.py` (506) | 504 passed, 2 stale fixture cases failed (`artifact["environment"]` rerun passed) → **506 passed, 0 failed, 0 skipped** | 223 s |
| `test_product_e2e_bootstrap_contract.py` + `test_ci_product_e2e_evidence.py` (108) | **108 passed, 0 failed, 0 skipped** (exit 0) | 331 s |

`ruff check` on all 7 modified Python files and `git diff --check origin/dev...HEAD`
passed (exit 0). External PR #2292 (`product-db (1)` fixture calendar) was still
OPEN at this check and was not touched. Same-head CI on the submitted PR #2242
head must be checked separately; earlier CI run `52811183200` is not reused.

Still open, and owned by the parent task: a governed staging run, migration
reconciliation, production shadow and canary, rollback observation, the named
cutover approval, and removal of the operator path. No flag, governance register,
deployment or data was changed. None of this is formal UAT, migration acceptance or
cutover authorization.
