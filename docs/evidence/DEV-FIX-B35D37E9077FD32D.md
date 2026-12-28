# Native parser admission deadline — incremental investigation

Task: `DEV-FIX-B35D37E9077FD32D` (`native-parser-admission-deadline`).
Date: 2026-12-28. Owner: Antigravity5. Assigned independent reviewer: Codex.
**Ready for independent review by Codex (see `eighth_dispatch` below for the full 13-file broad PG summary, remaining shared-host load sensitivity, and downstream `DEV-FIX-616B9C8B365363B0` E2E rerun requirement).**
Machine-readable observations: [measurements](DEV-FIX-B35D37E9077FD32D-measurements.json).

## Baseline and actual entry point

- Initial task HEAD and `origin/dev`: `5d49060055492d9db46f36890e610dcbdf79824d`.
  At the last origin check, `b0c385360760ced4fee41853db00d540374107c0`
  has no intervening changes to the ten product/test files in this patch.
- Read the Intake runbook responsibility table before modifying owners.
- Read-only comparison: `2bdb0af00567b52a2a707d4857837012a6a483bf`,
  `tests/support/intake_score_synthetic.py:635–663`. `match_browser_manual`
  waits for the actual assisted-entry job, selects the actual MANUAL_ENTRY
  snapshot and Intake version, then calls `canonical_intake_parser().admit`.
- The framework card's recorded first failure is at
  `2026-12-27T21:22:43.596732Z`: `NativeParserConflict`,
  `NATIVE_PARSER_ROOT_DEADLINE_EXPIRED`, stage `match_browser_manual`.
  Source: `/home/lupin/odayplus/.orchestrator/worker-runtime/scratch/antigravity-20261227T203055Z-550c4790/full-e2e-run2.log`.
  Its error receipt does not identify the exact internal expired check.
  The healthy backlog and small checkpoint recorded there do not establish
  that checkpoint I/O alone caused this failure.
- Experiments use the existing `parser_admission_case`, which produces upstream
  submission, source-policy, human request and snapshot evidence through the
  actual owners, then calls the same formal PostgreSQL `admit` method.
  They are not a new full-browser/E2E run.

## Evidence-backed change

The existing `_check_pure_boundary` already distinguishes native command
budgets from unknown/overridden callbacks. Reuse it at **pure proof return
points**, not at SQL boundaries. No new budget, matcher, history cache or
persistence path is introduced.

| Pure return location | Removed deadline SELECTs per new admission |
| --- | ---: |
| Assisted request envelope, job admission, acceptance and successful history | 3 each (12 total) |
| Current source classification and manual-source proof | 2 each (4 total) |
| Pending-command exclusion return | 1 |
| Parser post-audit return, before fresh final prerequisites | 1 |
| **Total** | **18** |

Every changed return still checks the original monotonic deadline. Unknown
callbacks and subclasses overriding `__call__` retain their original callback.
All SQL, queue and SQL-clock acquisition boundaries retain their original
`before()` calls. The final `_confirm` still reconstructs **all** prerequisites,
including full historical closure, current human/source authority, current
configuration, release/artifact and signature checks. Pending commands still
prove the parent again; no proof is reused between logical verifiers.

Both original deadlines, the 750ms constant, statement_timeout/lock_timeout SQL,
tenant/namespace/version/snapshot/job predicates, lock order and transaction
ownership are unchanged. There are no retries or relaxed assertions.

The initial exploratory anchor also made the last post-confirmation check
in-memory-only. That is **not** the final candidate: `before.deadline` may be
shortened to the real source valid_until without shortening the original
monotonic root. Keep that final SQL observation on BOTH new admission and
replay, even without subsequent business SQL. A new control expires the real
source after confirmation but before the original monotonic deadline and
requires rejection with full rollback. Final measurements below include this
retained SQL check; the exploratory 191/171 counts are superseded.

## Measurements

Owned isolated container: `odp-parser-b35d37-pg`, image
`postgis/postgis:16-3.5` (image ID
`sha256:94146ac37bc61e2322f88016056c5920729cb8c64c8542ed590af8fc2abdac07`).
Loopback TCP, PostgreSQL 16, fsync/synchronous_commit on, 128MB shared buffers.
No application row is written by the background load. Its same-database scratch
relation contains 1,024 × approximately 20KB values; the load updates these
values and requests CHECKPOINT every 15s, matching the earlier framework
card's 20MB/15s experiment. The parser admission fixture uses normal
owned-OID-checked DROP. The interrupted broad run did not finish all fixture
teardowns; its remaining synthetic database was disposed of with this task's
owned container after verification, not by touching any shared database.

The task-local probe wraps `psycopg.Cursor.execute`, not an engine instance
(which would disable native closed-row readers), and records only statements,
call stacks, durations and stage names, never parameters. It includes the raw
identity-store cursor queries. BEGIN/COMMIT protocol traffic is not counted.

| Acquisition | Baseline | Candidate |
| --- | ---: | ---: |
| New admission total / deadline SQL | 210 / 106 | 192 / 88 |
| Exact admission replay total / deadline SQL | 189 / 100 | 172 / 83 |
| Initial and final verify, each | 60 | 54 |
| Pending history exclusion | 41 | 36 |
| Non-deadline SQL, new / replay | 104 / 89 | 104 / 89 |

Removing only deadline SELECTs yields **identical ordered SQL text sequences**
for both complete operations; their sequence hashes are in the JSON evidence.
This comparison does not compare parameters across independently minted data.
Code review must still check original parameter predicates and boundaries.

- Idle samples, new/replay: baseline **237.7/222.3ms**, candidate
  **233.5/243.0ms**. No idle wall-clock speedup is established.
- Same configured checkpoint load, new/replay: baseline **573.3/443.5ms**,
  candidate **244.3/209.2ms**. Checkpoint overlap and host scheduling were not
  synchronized; do not attribute this entire wall-clock delta to the patch.
- Controlled per-SQL client delay **2ms**, three predetermined independent
  trials per version, no retries within a trial:
  - Baseline: first trial expires in final prerequisite reconstruction;
    next two complete new+replay (**753.5/685.6**, **751.7/694.5ms**).
  - Candidate: all three complete new+replay (**677.8/615.0**,
    **691.6/659.3**, **700.9/622.3ms**).
  - End-to-end durations include transaction setup before budget construction;
    a total slightly above 750ms does not mean the root was extended.
- At **2.5ms/SQL**, both versions still refuse with the original root-expired
  error during final prerequisite reconstruction. This is a negative control,
  not a guarantee that the optimization tolerates arbitrary environmental load.
- Separate real row-lock control holds the Intake from another connection.
  Admission refuses with SQLSTATE **57014** after **754.3ms** end to end,
  with no partial persistence. This is an actual lock wait, unlike the
  per-query client-delay experiment. No pg_stat_activity wait sampling was
  performed for the original E2E failure; its lock/I/O/scheduling split remains
  unproven.

The demonstrated defect is unnecessary SQL fan-out at pure return points,
which consumes scarce root budget under round-trip latency. These experiments
**do not prove complete full-product E2E recovery** or eliminate environment
sensitivity from the remaining required SQL/proofs.

## Verification receipts and limitations

All commands used `uv run --python 3.12`; default Python 3.14 cannot install
this project's pinned pgserver wheel. Logs and JUnit files are in the scratch
path recorded in the JSON evidence.

- Baseline new regression test: **exit 1**, expected consecutive-deadline-SQL
  assertion, using exact baseline modules loaded from scratch before collection.
  The task worktree was not reverted or switched for this comparison.
- `tests/security/test_native_intake_parser_prerequisites.py`: **31 passed**.
- First-dispatch prerequisites + full `test_native_intake_parser_admission_postgresql.py`:
  **exit 0, 65 passed (31 + 34), 0 skipped**. Includes exact replay, version conflict,
  actual timeouts, expired SQL observation preserving GUCs, real lock wait,
  after-enqueue and after-final-confirmation expiry, earlier real-source expiry,
  audit/signing loss and atomic rollback. These controls do not increase any deadline.
- First-dispatch security globs `test_native_intake_parser*.py`,
  `test_native_intake_assisted_entry*.py`, `test_native_intake_source_policy*.py`,
  `test_native_intake_terminal*.py`: **exit 0, 1,572 passed, 0 skipped**.
  This includes the 31 prerequisites tests; do not double-count them.
- Ruff on all changed Python files and `git diff --check`: passed.
- **Incomplete broad integration attempt:** 13 files / 531 collected cases,
  original tool terminated after **1,200s**. No process-success receipt or
  JUnit was produced. Log has 265 completion markers, including one F at
  serial position 113; 266 cases were not completed. Comparing to the separate
  collection list identifies that position as
  `test_closed_human_input_and_exact_replay_intent[changed_replay]`.
  The original failure details were not emitted before termination, so its
  cause is **unknown**. A diagnostic run of that node is **exit 0, 1 passed**;
  it does not erase the failed suite marker or make the broad run successful.

## Base composition and completed broad run (second dispatch)

- Merged `origin/dev` `b0c385360760ced4fee41853db00d540374107c0` without
  resetting/rebasing either task anchor. Merge commit
  `76347d7ede821432e56da323a5cf471594f35659` was pushed normally.
  The sole incoming file is `scripts/orchestrator/test_rollout_supervisor_runtime.py`;
  there are no incoming Intake changes or merge conflicts.
- Composed-base `ConcurrentSelectionRolloutTests`: original child **exit 0**,
  **24 passed, 83 deselected, 89 subtests passed**. A preceding full-file
  attempt was terminated by the tool after 180s; its 15 progress dots are not
  a passing receipt. Only the completed selected class is claimed here.
- All 13 broad integration files now have an original child completion receipt
  and JUnit: **exit 1, 484 passed, 18 failed, 30 setup errors, 0 skipped**,
  **532 cases**, 2,360.0s including startup. This was `pytest -n 2
  --dist=loadfile`, not a serial continuation of the earlier incomplete run.
  The additional case is the already-committed source-deadline control.
- Eight files were entirely green: parser input (6), parser history rows (31),
  assisted history (11), assisted controls (31), source-policy budget (5),
  requester authority (30), nested producer budgets (7), terminal evidence (33).
  Parser admission itself was **26 passed / 4 failed / 4 setup errors**.
  In particular, the consecutive-pure-return regression expired on replay in
  the final `verify`, before a release SQL read. Removing 18/17 queries does
  **not** make every required proof fit under arbitrary host contention.
- The earlier `changed_replay` node passed in this full run. Its original
  first-run failure still has no detailed receipt, so its cause remains unknown.
  Three predetermined independent HTTP trials per version (two nodes each,
  no within-trial retries) returned baseline exits **1/1/1**, candidate
  **0/1/1**. Baseline trial 1 rejected the initial `changed_replay` request as
  `NATIVE_ASSISTED_CURRENT_PROOF_CONFLICT` at 777.7ms; candidate trials 1 and 2
  correctly returned 202 then the expected idempotency 409; candidate trial 3
  also rejected the initial request. Both versions had upstream SQL-timeout
  setup errors. These are observations of continuing load sensitivity, not
  proof of the original failure's cause or proof that every broad failure is
  pre-existing.
- This run overlapped this task's runtime-class verification and the six HTTP
  diagnostics, as well as other work on a shared 4-CPU host. Observed host
  load averages were approximately 8–12 during diagnostics, then lower after
  these children finished. It is not the controlled 2ms/SQL experiment above,
  and no host-load or original lock/I/O causal attribution is claimed.
- All original completion receipts, immediate failure logs, JUnit files and
  `broad-failure-summary.json` live in scratch
  `/home/lupin/odayplus/.orchestrator/worker-runtime/scratch/pi-20261227T223519Z-d0e5ffe7`.
  This dispatch uses a separate owned container `odp-parser-b35d37-v2-pg`,
  loopback port 33330, the same PostGIS image, and fresh synthetic databases.
- Extended the actual earlier-source-expiry control to **new and replay**:
  reserve the original approval before initial admission, let that same
  approval approach expiry outside either root, then expire it after final
  confirmation. No source timestamp changes between admission and replay;
  neither command clock is patched or extended. Both new and replay controls
  passed within the subsequent focused run.
- Post-anchor focused prerequisites + admission, **66 cases**, serial, with
  exception-only budget/cursor diagnostics: original child **exit 1, 65 passed,
  1 failed, 0 skipped**. The failed case is
  `test_admission_writes_roll_back_together_when_final_authority_or_audit_is_lost[key_after_enqueue]`.
  It expired in `pending.require_clear` → `terminal_closure` → assisted-history
  proof → the actual parser `_admission_budget`, **before reaching enqueue or
  the injected key loss**. It therefore did not test the intended final-authority
  assertion in this run. No assertion or deadline was relaxed, and this failed
  focused receipt is not replaced by the previous dispatch's 65-pass receipt.
  The expanded earlier-source-expiry controls both completed successfully in
  this same 66-case receipt; that does not make the entire suite successful.
- Final changed-file Ruff, JSON parse and `git diff --check` passed. All owned
  test children have completion receipts and exited. Before removing this
  dispatch's owned container, no `intake_test_*` or `oday_native_parser_*`
  database remained. The owned container was stopped and removed; no shared
  database, other worker or other project's state was changed.

## Failure inventory and separated controls (third dispatch)

Supplement: [48-case inventory and controlled follow-up](DEV-FIX-B35D37E9077FD32D-controlled-followup.json).
It preserves each original node, first observed exception chain, caller/leaf
frames, original exit receipt and JUnit digest. It does **not** label every
failure environmental, pre-existing or fixed. The eight HTTP-only conflicts
have no original internal exception receipt; their bottom-level cause remains
unknown. The interrupted first broad run also still lacks failure details.

| First observed boundary in the completed 48-case receipt | Cases |
| --- | ---: |
| Upstream source-policy admission deadline | 15 |
| Upstream recheck admission deadline | 2 |
| Upstream terminal-evidence SQL timeout | 7 |
| HTTP conflict without internal exception receipt | 8 |
| HTTP original-root expiry | 7 |
| Capture root expiry followed by cleanup SQL timeout | 1 |
| Upstream assisted admission deadline | 1 |
| Parser final prerequisite reconstruction | 2 |
| Parser pending exclusion | 1 |
| Parser final SQL source/root observation | 1 |
| Terminal exclusion/history root expiry | 3 |
| **Total (18 failures + 30 setup errors)** | **48** |

The capture/cleanup chain is inventory case 31: the **first** exception is
`NATIVE_COMMAND_ROOT_DEADLINE_EXPIRED` in the real capture intent; cleanup
subsequently times out in upstream terminal history. Reporting only its final
`QueryCanceled` would lose that first abnormal boundary. A failure during
fixture preparation or a test's preparatory command does not qualify the
named fault/assertion later in that test.

The third dispatch uses owned `odp-parser-b35d37-v3-pg`, same PostGIS image,
loopback 33331, normal unchanged PostgreSQL durability. Exact base modules
are exported from `b0c385360760ced4fee41853db00d540374107c0` before collection;
the product candidate is `2d7fa912634e94330979832b654fbbb16f2515a4`.
There is no overlapping test/HTTP child **from this task**. Other workers are
not controlled: operation traces include host load, which rose during the
later location controls. This is not an exclusive idle-host measurement.
Same synthetic fixture recipe/BODY is used, with independently minted IDs and
timestamps; no claim of byte-identical database snapshots is made.

Predetermined serial matrix: one independent invocation per version at
0, 2 and 4ms **client delay per SQL**, delayed only during the test call,
never fixture setup. Each invocation contains `key_after_enqueue`,
`changed_replay` and `disabled-True`; no within-cell retry. Original child
exits, baseline/candidate, are **0/0**, **0/1**, **1/1** respectively.
The full stage timings, SQL counts, remaining unchanged monotonic root,
enqueue reach and 10ms actual `pg_stat_activity` wait samples are in the
supplement; SQL parameters and credentials are not recorded.

- At 0ms, both versions reach the actual parser enqueue/key-loss seam, reject
  the removed signing capability, and verify all original persistence is
  unchanged. `changed_replay` is **202 then 409 idempotency conflict**, with
  unchanged snapshot; `disabled-True` is **202 then 403**, unchanged snapshot.
- At 2ms, parser enqueue/key-loss completes as intended in both versions:
  **577.3/510.9ms**, **149/137 SQL**, **72/60 deadline SQL**. The candidate's
  `changed_replay` **initial** request instead returns 409 concurrent change
  after SQL cancellation inside pending terminal history, so no changed replay
  or unchanged-snapshot assertion is reached in that cell. Baseline and the
  separate candidate disabled-account node pass. This is continuing failure,
  not evidence that the smaller SQL count guarantees liveness.
- At 4ms, both versions refuse at the original root rather than the intended
  key-loss error; baseline never reaches enqueue, candidate does. Both HTTP
  nodes refuse their initial request. These are refusal controls, not passes.
- Since 4ms did not locate expiry **inside** the parser pending-history path,
  one further predeclared location trial at 6ms/SQL per version was run (not a
  retry seeking green). Both fail **before enqueue**. Baseline reproduces the
  exact chain `require_clear -> terminal_closure -> committed_result ->
  _admission_budget`, **810.6ms**, 81 SQL, pending starts with only **71.2ms**
  root remaining. Candidate expires in the same pending history, at a pure
  producer-discovery root check: **790.2ms**, 92 SQL, pending starts with
  **231.4ms**. Those controls did not run the original rollback assertion
  after the unexpected error; do not count them as full rollback verification.
- No `Lock` wait was sampled in this matrix. Occasional IO and ClientRead
  samples were observed. 10ms sampling cannot exclude short locks, scheduler
  stalls, IO or CPU delay; artificial client delay is not real lock contention.

Strengthened the existing admission atomicity test, without relaxing its
exception assertion: persist fault-seam reach and rollback equality as JUnit
properties; require the actual injected seam once, and verify rollback even
when an unexpected earlier exception propagates. No additional product change
is justified by these controls.

### Post-anchor verification and bounded incomplete broad attempt

Anchor `072ae4d2f4dbf7ca5c9e6ab61f518a50fe07627b` is pushed. Sequential focused
prerequisites + admission, original child **exit 0: 66 passed, 0 skipped**, with
zero artificial delay and the same read-only diagnostics. JUnit confirms both
faults were reached exactly once and rollback equality was true; earlier real
source expiry rejects both **new and replay**. The actual timeout-settings
control passes, including leaving both GUCs unchanged on expired observation.
Real lock wait refuses after **757.7ms** with SQLSTATE **57014**, unchanged
persistence, and **65 sampled transactionid lock waits**. Equal configured
timeouts do not separately demonstrate a 55P03 lock-timeout firing; this actual
lock refusal was statement cancellation. This passing focused receipt does
not erase the earlier load-control failures.

Then, with no overlapping owned test child, ran the original 13-file selection
serially, without the timing plugin. **533 cases** were collected (one extra
case since the prior completed broad run, from parameterizing earlier source
expiry as new/replay). The predeclared **1800s** bound expired; the runner
terminated its own child process group and recorded **returncode unknown/null,
terminated child 143**, not a successful pytest exit. No JUnit was produced.
The existing log has **319 completed progress markers: 309 passed, 4 failed,
6 setup errors; 214 uncompleted**, including the then-running
`test_retryable_error_cannot_schedule_another_attempt_without_current_execution_authority[requester_role]`.
The 35 parser-admission nodes all have passing markers, independently of the
completed 66-pass focused receipt. Neither fact makes this broad attempt pass.

All ten immediate failure traces are retained as `failure-main.log`, with
individual boundary classifications and digests in the supplement. They
include upstream HTTP conflicts, actual source admission/capture deadlines,
terminal exclusion/history expiry and a zero retry-cancellation injection
count (expected three). The latter does not identify the earlier worker
state/error; it is **not** proof of successful bounded retry handling. The
121-withdrawal case fails its recheck request at sequence index 20. Neither
these conflicts nor the six setup errors have been cleared by a matching
completed baseline broad run. Five selected files were not reached.

No tests were restarted to obtain counts or a green receipt. The owned group
has a bounded termination receipt. No sessions remained on its synthetic
databases; one unfinished fixture database was disposed of with the owned
container (`docker stop` and `docker rm`, both exit 0), never with a shared
DB reset. Final JSON/diff checks passed. No other worker/service was modified.

## Remaining work / integration ownership

1. The original 48 cases are now classified by their actual observed boundary,
   but still require matching baseline qualification before being called
   pre-existing/environmental. The prior focused key-loss failure is reached
   and green in the latest no-delay run, while both versions still expire
   before that fault under the 6ms location control. The candidate also fails
   the changed-replay initial request in the 2ms cell. Do not submit this as
   eliminated load failure or repeat unchanged tests until green. Before
   another broad comparison, arrange a verification window/runtime budget that
   can finish the 13-file selection; the serial attempt exceeds 1800s. Baseline
   broad completion and five unreached candidate files remain missing. Profile
   the observed SQL/proof stages before changing any additional owner; genuine
   SQL/authority/history rechecks must remain. The original interrupted run's
   first failure cause is still unknown.
2. Recheck same-load results and SQL-boundary invariants with the independent
   reviewer. This incremental patch is not submitted for review yet; no
   same-head CI or reviewer approval is claimed.
3. When genuinely ready, use `task_finalize.sh` for remote PR-backed submission.
   Do not mark this investigation or the original E2E card done prematurely.
4. After merge, `DEV-FIX-616B9C8B365363B0` owns the synchronized full **130/18
   and 9/9** packet on the composed version. Its five files were not changed.
   Feed results back to `ODP-INTAKE-MIGRATION-CUTOVER-RETIRE-261221`; business
   acceptance, backfill/reconciliation/shadow/canary and authorized cutover
   remain that card's responsibility. No operator path was removed or switched.

## Same-budget dedup, partial-page break, and recheck batch wiring (fourth dispatch / helper lease `Antigravity3`)

- Helper agent `Antigravity3` continued from `a9b280db96f0a5f459edb577f4510f5385a77acf`
  on owned isolated PostGIS `odp-parser-b35d37-v4-pg` (`postgis/postgis:16-3.5`,
  loopback `127.0.0.1:33332`, stopped and removed after verification with 0
  remaining synthetic-DB sessions). Structured metrics live under
  `fourth_dispatch` in
  [DEV-FIX-B35D37E9077FD32D-controlled-followup.json](DEV-FIX-B35D37E9077FD32D-controlled-followup.json);
  scratch receipts live in
  `/home/lupin/odayplus/.orchestrator/worker-runtime/scratch/antigravity-20261228T004749Z-14758439`.
- **Changes (no deadline/timeout/authority/SQL-boundary relaxation):**
  1. `producer_read_view` deduplicates identical same-instance
     `NativeIntakeCommandBudget` guards across nested `_ProducerReadView` layers
     on the same connection/root (unknown callbacks, overridden `__call__`, and
     distinct budget instances keep all guards).
  2. `NativeIntakePendingCommands.require_clear` breaks immediately when
     `len(rows) < PROOF_BATCH_SIZE`, eliminating the redundant empty trailing
     `WITH candidates AS (...)` query.
  3. Wired `NativeHistoricalRecheckProof` to `native_terminal_evidence` and
     `native_producer_discovery` (with same-budget guard dedup), passed
     `_producer_reads(before)` from `NativeRecheckTerminalProof.read` for
     `SUCCEEDED`, and added `allow_recheck=False` to
     `NativeIntakeSourcePolicyOwner._event` so `_root_identity` checks
     `actor_ref` in one read instead of two.
  4. Replaced remaining pure-return `before()` calls in `withdrawal`,
     `NativeAssistedEntryTerminal.read`, `NativeRecheckTerminalProof.read`, and
     `NativeAssistedEntryJobProof.retry` with `_check_pure_boundary(before)`.
  5. Added two non-DB regression tests in
     `tests/security/test_native_intake_parser_prerequisites.py`.
- **Matched 0/2/4ms matrix (baseline `b0c3853` vs new candidate, exact 13 exported `modules/` files):**
  - Exits (baseline / candidate): 0ms **`0 / 0`**, 2ms **`1 / 0`**, 4ms **`1 / 1`**
    (4ms remains a negative refusal control).
  - 0ms SQL / deadline SQL / consecutive-deadline-SQL runs:
    - `parser_admit` (`key_after_enqueue` to seam): `149 / 72 / [4,2,3,4,2,2]`
      → **`135 / 59 / []`** (`-14 / -13`, 0 consecutive runs).
    - `changed_replay` initial HTTP 202: `138 / 64 / [3,2,2,2,2,2]`
      → **`103 / 43 / []`** (`-35 / -21`, 0 consecutive runs).
    - `changed_replay` replay HTTP 409: `82 / 40 / [3,2,2]`
      → **`63 / 29 / [2]`** (`-19 / -11`).
    - `past_manual` setup HTTP 202: `117 / 47 / [3,4,4,2,2,2,2,2,2]`
      → **`110 / 41 / [3,4,4,2]`** (`-7 / -6`; remaining runs are untouched on
      the recheck request path).
  - 2ms remaining monotonic root:
    - `key_after_enqueue`: baseline `-5.2ms` (FAIL) → candidate **`+214.1ms`** (PASS).
    - `changed_replay`: baseline `-1.9ms` (FAIL) → candidate **`+142.1ms`** (PASS, 202 then 409).
    - `disabled-True`: baseline `+2.8ms` (PASS) → candidate **`+261.3ms`** (PASS).
- **Verification receipts:**
  - Non-DB initial run: 378 passed / 1 failed (new test mock assertion, fixed);
    after Ruff `E731` fix, `ruff check` passed and
    `test_native_intake_parser_prerequisites.py` passed **33/33** (exit 0).
  - Suite A (`prerequisites`, `parser_admission`, `parser_history_rows`,
    `history_physical`): **114 passed, 0 failed, 5 setup errors** (exit 1; all 5
    errors were `parser_admission_case` setup timeouts ~01:05Z).
    `parser_admission_new` = **190 SQL / 87 deadline SQL** (was 210/106 baseline,
    192/88 prior candidate); `parser_admission_replay` = **170 / 82** (was
    189/100 baseline, 172/83 prior candidate). Both injected faults reached once
    with rollback equality `True`; lock wait refused at 753.6ms (`57014`).
  - Suite B (`terminal_evidence`, `terminal_evidence_nulls`,
    `nested_producer_budgets`, `source_policy_budget`, `producer_discovery`,
    `assisted_entry_history`): **74 passed, 0 failed, 4 setup errors** (exit 1;
    all 4 errors were `parser_admission_case` setup timeouts ~01:17–01:18Z).
  - Targeted formerly-failing cases + `source_policy_recheck`: **39 passed,
    6 failed, 1 setup error** (exit 1).
    `test_default_worker_retry_schedule_timeouts_stay_bounded` and
    `human-before_acceptance` **PASSED**. All 6 failures + 1 setup error were
    750ms root expiries on the recheck HTTP `request` / `admit_event` path under
    shared-host load (4-CPU host load reached 9.73; `over_121_real_withdrawals`
    advanced to index 56 vs prior 20).
- **Still open (NOT ready for review submission):**
  1. Investigate the remaining consecutive deadline SQL runs (`[3, 4, 4, 2]`) on
     `NativeIntakeSourcePolicyRecheckOwner.request` / `admit_event`.
  2. Complete the full 13-file broad PostgreSQL integration suite (and matching
     baseline comparison) in a clean verification window without setup-timeout
     contention.
  3. Independent review (`Antigravity4`), same-head CI, PR merge, and downstream
     `DEV-FIX-616B9C8B365363B0` synchronized E2E rerun remain open.

## Recheck route budget, duplicate root-identity removal, and guard dedup (fifth dispatch / helper lease `Antigravity3`)

- Helper agent `Antigravity3` continued from `a5e4b711d6796e62484a965a925dd7c4097ed82d`
  on owned isolated PostGIS `odp-parser-b35d37-v5-pg` (`postgis/postgis:16-3.5`,
  loopback `127.0.0.1:33333`, stopped and removed after verification with 0
  remaining synthetic-DB sessions or databases). Structured metrics live under
  `fifth_dispatch` in
  [DEV-FIX-B35D37E9077FD32D-controlled-followup.json](DEV-FIX-B35D37E9077FD32D-controlled-followup.json);
  scratch receipts live in
  `/home/lupin/odayplus/.orchestrator/worker-runtime/scratch/antigravity-20261228T014714Z-c96039d4`.
- **Changes (no deadline/timeout/authority/SQL-boundary relaxation):**
  1. `apps/api/app/routes/canonical_intakes.py` (`request_source_policy_recheck`):
     replaced the plain `lambda` budget passed to `owner.command_context(...)`
     with `NativeIntakeCommandBudget(owner.source)`.
  2. `modules/listing/application/native_intake_source_policy_recheck.py`:
     `_waiting` reuses the already-proven root identity binding (keeping
     `actor_ref` and `intake_id` checks plus `_check_pure_boundary(before)`)
     instead of issuing a second `_root_identity` read; `request` uses
     `_check_pure_boundary(before)` before `require_clear`; `_admission_receipt`,
     `_committed_result`, and `_source_producer` deduplicate `guard` via
     `_view_enforces_budget(self.graph, before)` without changing SQL statements
     or query order.
  3. `modules/listing/application/native_intake_assisted_entry_request_proof.py`:
     `_envelope_with_parent` combines `SHOW transaction_isolation` and
     `app.tenant_id` into one `current_setting` query; `read_with_parent` uses
     `_check_pure_boundary(before)` before returning.
  4. `modules/listing/application/native_intake_assisted_entry_request.py`
     (`read_receipt`) and `modules/listing/application/native_intake_source_policy.py`
     (`admit_event` replay branch): replaced pure-return `before()` calls with
     `_check_pure_boundary(before)`.
  5. Added 3 non-DB unit regression tests in
     `tests/security/test_native_intake_parser_prerequisites.py`.
- **Matched 0/2/4ms matrix (baseline `b0c3853` exported all 15 `apps/` & `modules/` files vs candidate):**
  - Exits (baseline / candidate): 0ms **`0 / 0`**, 2ms **`0 / 0`**, 4ms **`1 / 1`**
    (4ms remains a negative refusal control).
  - **ZERO consecutive deadline SQL runs (`consec=[]`) across every candidate
    operation in 0/2/4ms:**
    - `key_after_enqueue` setup HTTP 202: `68 / 27 / [3,2]` → **`65 / 24 / []`**.
    - `key_after_enqueue` `parser_admit`: `149 / 72 / [4,2,3,4,2,2]` → **`135 / 59 / []`**.
    - `changed_replay` setup HTTP 202 (recheck): `117 / 47 / [3,4,4,2,2,2,2,2,2]` → **`92 / 27 / []`** (`-25 / -20`).
    - `changed_replay` call HTTP 202: `138 / 64 / [3,2,2,2,2,2]` → **`103 / 43 / []`** (`-35 / -21`).
    - `changed_replay` replay HTTP 409: `82 / 40 / [3,2,2]` → **`60 / 27 / []`** (`-22 / -13`).
    - `disabled-True` setup HTTP 202 (recheck): `117 / 47 / [3,4,4,2,2,2,2,2,2]` → **`92 / 27 / []`**.
    - `disabled-True` call HTTP 202: `138 / 64 / [3,2,2,2,2,2]` → **`103 / 43 / []`**.
    - `disabled-True` call HTTP 403: `12 / 3 / []` → **`12 / 3 / []`**.
  - 2ms remaining monotonic root (baseline → candidate, both exit 0):
    - `key_after_enqueue` `parser_admit`: `+190.0ms` → **`+237.3ms`**.
    - `changed_replay` setup HTTP 202 / call HTTP 202 / replay HTTP 409:
      `+559.7 / +180.1 / +410.2ms` → **`+579.0 / +321.3 / +495.6ms`**.
    - `disabled-True` setup HTTP 202 / call HTTP 202 / call HTTP 403:
      `+576.1 / +131.0 / +726.4ms` → **`+610.4 / +295.8 / +723.8ms`**.
- **Verification receipts:**
  - `ruff check` passed on all modified Python files.
  - Non-DB security run: initial `194 passed, 1 failed` (new test mock mismatch,
    fixed); `test_native_intake_parser_prerequisites.py` after fix: **`36/36` passed**
    (exit 0, 1.03s).
  - `recheck-and-targeted` (44 cases): **`42 passed, 1 failed, 1 error, 0 skipped`**
    (exit 1, SHA-256 `c1d8ff1185689a8e3549cdf04bbe9551f2bf405ed14b151ae5286e3fc53f9e5b`).
    **All 42/42 tests in `test_native_intake_source_policy_recheck_postgresql.py` PASSED**
    (previously 5 failures in `fourth_dispatch`). `over_121` failed at index 52
    (`409 NATIVE_COMMAND_ROOT_DEADLINE_EXPIRED`); `historical_success` errored in
    `past_manual` fixture setup inside `native_terminal_evidence._live`
    (`NATIVE_COMMAND_ROOT_DEADLINE_EXPIRED`).
  - `focused-parser-and-budget` (76 cases): **`76 passed, 0 failed, 0 errors, 0 skipped`**
    (exit 0, SHA-256 `c80134dc114b855fe5f6b595719e74a45fe8f0a383718899b89e4d8ca055e4c8`):
    `prerequisites` 36/36, `parser_admission` 35/35, `source_policy_budget` 5/5.
    `parser_admission_new` = `190 SQL / 87 DL`, `parser_admission_replay` = `170 / 82`;
    both injected faults reached once with rollback equality `True`; lock wait
    refused at `753.39ms` (`57014`).
- **Still open (NOT ready for review submission):**
  1. Complete the full 13-file broad PostgreSQL integration suite (and matching
     baseline comparison) in a clean verification window.
  2. Investigate whether `over_121` (`409` at index 52) and `historical_success`
     setup expiry reflect shared-host load or remaining non-consecutive SQL work.
  3. Independent review (`Antigravity4`), same-head CI, PR merge, and downstream
     `DEV-FIX-616B9C8B365363B0` synchronized E2E rerun remain open.

## Diagnostic probe on `over_121`/`historical_success` and bounded broad Shard A attempt (sixth dispatch / helper lease `Antigravity3`)

- Helper agent `Antigravity3` continued from `89985cd326572f20bcc89f9ba65df70ccb1e02d0`
  (no product code modified) on owned isolated PostGIS `odp-parser-b35d37-v6-pg`
  (`postgis/postgis:16-3.5`, loopback `127.0.0.1:33334`, PostgreSQL 16.9,
  `fsync=on`, `synchronous_commit=on`, `shared_buffers=128MB`). Scratch receipts
  live in
  `/home/lupin/odayplus/.orchestrator/worker-runtime/scratch/antigravity-20261228T022810Z-e870e699`.
  Structured metrics live under `sixth_dispatch` in
  [DEV-FIX-B35D37E9077FD32D-controlled-followup.json](DEV-FIX-B35D37E9077FD32D-controlled-followup.json).
- **Read-only diagnostic probe (`diag_two_nodes.py`, serial, no deadline/assertion patching):**
  - Original child **exit 0, 2 passed, 0 failed, 0 errors, 0 skipped**
    (`109.022s`, load `6.88/4.97/4.75` → `5.55/5.12/4.83`, JUnit SHA-256
    `1bf81011e535aee6e272054ddd85a038dcb41d29a23b90a1a9998fdf683cebbc`, exit
    receipt SHA-256
    `4fd9c30da970946c34dbf3ca43a738ae24c806957f53a5efea69987b14dfd4f5`).
  - `test_over_121_real_withdrawals_across_both_lanes_allow_new_work_and_partition_progress`
    (48-case inventory **#21**, was `409` at idx 35 in broad / idx 52 in
    `fifth_dispatch`): **PASSED** (`57.877s`, 123 qualified jobless withdrawals,
    121 scanned before new admission). Across all 253 traces: `consec_deadline_runs=[]`,
    min root remaining **`152.92ms`**, max elapsed `668.44ms`. SQL count scales
    strictly by `PROOF_BATCH_SIZE=64`: POST[0] `92 SQL / 27 DL / 268.2ms`
    (`535.16ms` rem), POST[1..60] `130–134 SQL / 46–48 DL / 257.6–350.2ms`
    (`420.51–511.38ms` rem), POST[75..122] `144 SQL / 53 DL / 257.4–338.2ms`
    (`432.05–508.38ms` rem), final assisted POST[123] `117 SQL / 50 DL / 378.4ms`
    (`379.15ms` rem). No code-level redundant SQL/Python bottleneck was found;
    the prior expiries are consistent with shared-host load jitter.
  - `test_historical_success_allows_later_independent_review_but_rejects_changed_original_value`
    (48-case inventory **#39**, was upstream assisted deadline in broad /
    `past_manual` setup expiry in `fifth_dispatch`): **PASSED** (`8.582s`).
    Across all 6 setup traces: `consec_deadline_runs=[]`, min root remaining
    **`550.97ms`** (`recheck_admit` 80 SQL / 32 DL / 211.6ms; recheck POST
    92 SQL / 27 DL / 188.9ms / 579.1ms rem; assisted POST 103 SQL / 43 DL /
    196.4ms / 562.48ms rem).
  - All 5 `sql_exceptions` per node were expected fixture migration probes
    (`UndefinedTable 42P01: relation "core.tenants" does not exist`).
- **Broad suite Shard A (4 previously-failing non-parser files, `-n 2 --dist=loadfile`, 900s bound):**
  - Files: `assisted_entry_requests`, `source_policy`, `assisted_entry_execution`,
    `command_closure` (344 expected cases).
  - Original child **timed out at `900.034s`** (`returncode: null`,
    `timed_out: true`, load `6.12/5.28/4.89` → `6.63/8.20/7.19`, exit receipt
    SHA-256 `32f28e6bfd8e56a0a12989701ffe1f36bc5296e2c42ee5786f8308b5177c6090`,
    log SHA-256 `0d5bf475ad81b95ec981a4050986eda34e4532cbe88b7112fcf53e568500f991`).
    **No JUnit XML was produced.**
  - Log contains **243 completed progress markers** (`235 .`, `7 F`, `1 E`;
    **101 uncompleted**). Because `-q` with `-n 2 --dist=loadfile` does not emit
    failing nodeids or tracebacks before timeout, those 8 failures/errors have
    **unknown nodeids and causes**. This is NOT a passing receipt.
- **Broad suite Shard B (remaining 9 files, 189 cases):** **skipped** because
  Shard A finished at `02:50:11Z` (< 7 minutes before the `02:57:33Z` helper
  lease expiry).
- **48-case inventory cross-reference (strictly JUnit-backed):**
  - **2/48 verified passed** in `diag-2nodes.xml`: **#21** (`over_121`) and
    **#39** (`historical_success`).
  - **46/48 not verified on this head** (Shard A timed out without JUnit XML;
    Shard B skipped). Do not treat Shard A progress markers as clearing any of
    those 46 cases.
- **Container teardown:** `odp-parser-b35d37-v6-pg` had **0** non-self client
  sessions and **2** lingering unfinished fixture databases from timed-out
  Shard A (`intake_test_5638f76072c1`, `intake_test_d4647a069afa`), both
  disposed of with the owned container (`docker stop` and `docker rm`, both
  exit 0). No shared database or other worker was touched.
- **Still open (NOT ready for review submission):**
  1. Complete the 13-file broad suite in smaller per-file or longer-timeout
     shards (e.g., 1–2 files per invocation with `timeout >= 900s` and `-v` or
     immediate failure logging so any failure prints its nodeid/traceback even
     on timeout) to obtain full JUnit receipts for all 533 cases and cross-check
     the remaining 46/48 inventory cases.
  2. Matching baseline comparison on the same clean verification window.
  3. Independent review (`Antigravity4`), same-head CI, PR merge, and downstream
     `DEV-FIX-616B9C8B365363B0` synchronized E2E rerun remain open.

## Per-file serial broad PG verification (seventh dispatch / helper lease `Antigravity3`)

- Helper agent `Antigravity3` continued from `0f83792e546f26c79325abc6dfa4b362294884b4`
  (product code unchanged at `89985cd326572f20bcc89f9ba65df70ccb1e02d0`) on
  owned isolated PostGIS `odp-parser-b35d37-v7-pg` (`postgis/postgis:16-3.5`,
  image `sha256:94146ac37bc61e2322f88016056c5920729cb8c64c8542ed590af8fc2abdac07`,
  loopback `127.0.0.1:33335`, PostgreSQL 16.9, `fsync=on`,
  `synchronous_commit=on`, `shared_buffers=128MB`). Scratch receipts live in
  `/home/lupin/odayplus/.orchestrator/worker-runtime/scratch/antigravity-20261228T030343Z-e54ee654`.
  Structured metrics live under `seventh_dispatch` in
  [DEV-FIX-B35D37E9077FD32D-controlled-followup.json](DEV-FIX-B35D37E9077FD32D-controlled-followup.json).
- Ran `run_per_file_broad.py` serially (1 file per subprocess, `-v --tb=short`,
  hard cutoff `2026-12-28T03:27:00Z` ahead of the `03:33:43Z` lease expiry):

| File | Expected | Status | Exit | Elapsed | P / F / E / S | Load (before → after) | JUnit SHA-256 |
| --- | ---: | --- | ---: | ---: | --- | --- | --- |
| `command_closure` | 51 | completed | 1 | 344.9s | 50 / 1 / 0 / 0 | 10.4,5.48,5.33 → 6.54,6.89,6.12 | `1240ea715cd8a1e143bce4f4962768a7feb53881f0834751726c7dff9c857b04` |
| `assisted_entry_execution` | 42 | completed | 0 | 341.0s | 42 / 0 / 0 / 0 | 6.54,6.89,6.12 → 4.19,5.14,5.58 | `af2a6f61c4e0000dc09ef1ceaf113e42dbd042e6be9aac390b9fd12548abb40f` |
| `assisted_entry_requests` | 127 | timed out (cutoff) | null | 495.3s | no JUnit | 4.19,5.14,5.58 → 5.23,6.06,6.05 | none |
| Remaining 10 files | 313 | skipped (cutoff) | — | — | — | — | — |

- **`seventh_dispatch` JUnit totals:** 2/13 files completed (93 tests: **92 passed,
  1 failed, 0 errors, 0 skipped**), 1 timed out at cutoff, 10 skipped.
  - `assisted_entry_execution`: **42/42 passed** (previously 3 failed, 10 errors;
    all 13 prior inventory cases in this file passed).
  - `command_closure`: **50/51 passed** (previously 4 failed, 1 error). Sole
    failure: `test_over_121_real_withdrawals_across_both_lanes_allow_new_work_and_partition_progress`
    (inventory **#21**, `22.228s`, line 274: `AssertionError: (45, '{"detail":"NATIVE_RECHECK_CURRENT_PROOF_CONFLICT"}')`,
    `assert 409 == 202`). This same node passed in `sixth_dispatch` `diag-2nodes.xml`
    (`57.877s`, `consec=[]`, min rem `+152.92ms`).
  - `assisted_entry_requests` (log markers only, **no JUnit XML, no tracebacks**):
    68 verbose markers (`64 PASSED`, `3 FAILED`, `1 ERROR`):
    - `test_dual_sql_staff_steward_roles_keep_the_matrixs_staff_ownership_and_audit_role[True]` FAILED `[6%]`
    - `test_request_and_replay_require_both_current_human_and_current_manual_source[http_role-True]` FAILED `[7%]`
    - `test_request_and_replay_require_both_current_human_and_current_manual_source[sql_role-False]` ERROR `[8%]`
    - `test_request_and_replay_require_both_current_human_and_current_manual_source[sql_role-True]` FAILED `[9%]`
    Causes are unknown without JUnit/tracebacks; these markers do NOT clear any
    inventory case and are NOT a passing receipt.
- **48-case prior failure inventory cross-reference (strictly JUnit-backed):**
  - **`seventh_dispatch` only:** **17/48 verified passed** (#14, #16, #18, #22,
    #29, #30, #32, #35, #37, #39, #41–#46, #48), **1/48 verified failed** (#21),
    **30/48 not run or no JUnit**.
  - **Combined same-product-code `89985cd3` (reported separately from
    `seventh_dispatch` totals; spans `fifth_dispatch` `focused-parser-and-budget.xml`,
    `sixth_dispatch` `diag-2nodes.xml`, and `seventh_dispatch`
    `command_closure.xml` + `assisted_entry_execution.xml`):** exact-name match
    gives **24/48 verified passed** (#14, #16, #18, #22, #28–#33, #35–#48),
    **1/48 latest failed** (#21 — passed in `sixth_dispatch`, failed in
    `seventh_dispatch`), **23/48 unmatched** (22 unrun/no-JUnit: #1–#13, #15,
    #17, #19, #20, #23–#27; plus #34, which was parameterized into `[new]` and
    `[replay]` in `fifth_dispatch` `focused-parser-and-budget.xml`, where both
    variants passed).
- **Container teardown:** `odp-parser-b35d37-v7-pg` had **0** non-self client
  sessions and **1** lingering unfinished fixture database from timed-out
  `assisted_entry_requests` (`intake_test_7ee94c709da0`). Stopped and removed
  (`docker stop` rc `0`, `docker rm` rc `0`) at `2026-12-28T03:27:13Z`.
- **Still open (NOT ready for review submission):**
  1. Complete the remaining 11 broad PostgreSQL files serially with JUnit XML
     receipts (`assisted_entry_requests` with `timeout >= 900s` plus the 10
     skipped files).
  2. Investigate `#21` (`over_121`: `409 NATIVE_RECHECK_CURRENT_PROOF_CONFLICT` at
     idx 45 vs pass in `sixth_dispatch`) and the 4 verbose non-pass markers in
     `assisted_entry_requests` once captured with tracebacks.
  3. Matching baseline comparison on the same clean verification window.
  4. Independent review (`Antigravity4`), same-head CI, PR merge, and downstream
     `DEV-FIX-616B9C8B365363B0` synchronized E2E rerun remain open.

## Pre-HTTP diagnosis, remaining 11 broad PG files, `parser_history_rows` fix, and post-fix matched matrix (eighth dispatch / owner `Antigravity5`, reviewer `Codex`)

- Continued from `426854038f0442660e136b69129a6e69b77c4573` on owned isolated PostGIS
  `odp-parser-b35d37-v8-pg` (`postgis/postgis:16-3.5`, loopback `127.0.0.1:33336`,
  PostgreSQL 16.9, `fsync=on`, `synchronous_commit=on`, `shared_buffers=128MB`).
  Scratch receipts:
  `/home/lupin/odayplus/.orchestrator/worker-runtime/scratch/antigravity-20261228T040908Z-26f56e9b`.
  Structured receipts live under `eighth_dispatch` in
  [DEV-FIX-B35D37E9077FD32D-controlled-followup.json](DEV-FIX-B35D37E9077FD32D-controlled-followup.json).

### Pre-HTTP-mapping diagnosis of `over_121` (#21)

- `_recheck_errors` (`apps/api/app/routes/canonical_intakes.py:306–327`) maps
  both `NativeIntakeSourcePolicyConflict` (including
  `NATIVE_SOURCE_POLICY_ADMISSION_DEADLINE_EXPIRED`) and `JobFenceRejectedError`
  to HTTP `409 NATIVE_RECHECK_CURRENT_PROOF_CONFLICT`, whereas
  `NativeAssistedEntryConflict("NATIVE_COMMAND_ROOT_DEADLINE_EXPIRED")` passes
  through `_recheck_errors` to `_http_errors` (`409 NATIVE_COMMAND_ROOT_DEADLINE_EXPIRED`).
- Initial `over121-0ms` diagnostic wrapped `NativeIntakeSourcePolicyOwner._admission_budget`,
  which tripped the identity guard in `native_terminal_evidence.py:172` and
  disabled batched terminal evidence (`POST[0]` jumped `92→138 SQL`). Removed
  `_admission_budget` from the plugin and re-ran cleanly:
  - `over121-0ms-clean` (host load `7.52`, JUnit SHA-256
    `abb05c2817699adbc75043cac3f08a59f985f025562cc338175584f991b5f25a`): reproduced
    failure at index 86 (`409 NATIVE_COMMAND_ROOT_DEADLINE_EXPIRED`). Pre-HTTP
    exception captured inside `_recheck_errors`:
    `NativeAssistedEntryConflict("NATIVE_COMMAND_ROOT_DEADLINE_EXPIRED")` at
    `require_clear` → `check_in_memory()` (`root_remaining_ms=-36.34`, `112 SQL`,
    `45 DL`, `consec=[]`, `elapsed=840.65ms`). No source-policy, job-fence, or
    historical-closure defect found.
  - `over121-4ms-clean` (JUnit SHA-256
    `c7a05fdb9a536b7276f7a56e2c39f44d06b822bddd7ca47ce8b57d39af8324fc`): failed at
    index 0 with the same `NATIVE_COMMAND_ROOT_DEADLINE_EXPIRED` inside
    `_waiting` → `_input_binding` → `terminal_rows.finish()` (`78 SQL`, `28 DL`,
    `consec=[]`).
- Compare across dispatches: passed in `sixth_dispatch` (`diag-2nodes.xml`,
  `57.877s`, `consec=[]`, min rem `+152.92ms`), failed in `seventh_dispatch`
  (`command_closure.xml`, idx 45, `409 NATIVE_RECHECK_CURRENT_PROOF_CONFLICT`),
  reproduced in `eighth_dispatch` (`over121-0ms-clean`, idx 86,
  `409 NATIVE_COMMAND_ROOT_DEADLINE_EXPIRED`, `consec=[]`).

### Individual 4 `assisted_entry_requests` cases (`req_1`–`req_4`, 0ms)

- All 4 **PASSED (`rc=0`)** with JUnit XML receipts and `consec=[]`:
  - `req_1` (`dual_sql_staff_steward_roles[True]`): `6.898s`, min rem `452.07ms`, `c1d2f732...`
  - `req_2` (`http_role-True`): `8.095s`, min rem `502.04ms`, expected `403: ROLE_DENIED`, `02475f40...`
  - `req_3` (`sql_role-False`): `9.790s`, min rem `518.9ms`, expected `403: ROLE_DENIED`, `95250550...`
  - `req_4` (`sql_role-True`): `6.489s`, min rem `534.91ms`, expected `403: ROLE_DENIED`, `ff2e1c9b...`
- All 4 also passed inside the full 127-case `broad_assisted_entry_requests.xml`.

### Remaining 11 broad PostgreSQL files (serial, pre-fix product head `89985cd3`)

| File | Expected | Exit | Elapsed | P / F / E / S | Load (before → after) | JUnit SHA-256 |
| --- | ---: | ---: | ---: | --- | --- | --- |
| `assisted_entry_requests` | 127 | 1 | 829.8s | 125 / 2 / 0 / 0 | 6.17,7.44,7.31 → 8.03,7.14,6.99 | `4e47e6c7c38d4f9e94eef9c1a925452c38189c5657668e7e63469916ed969aad` |
| `source_policy` | 124 | 1 | 777.1s | 123 / 1 / 0 / 0 | 8.03,7.14,6.99 → 6.35,8.58,8.79 | `3201f616e0a6129590794f71e8917a92ecfa3629a74438de16601c0e288c386b` |
| `source_policy_budget` | 5 | 0 | 74.9s | 5 / 0 / 0 / 0 | 6.0,8.43,8.74 → 8.94,8.55,8.74 | see JSON |
| `assisted_entry_controls` | 31 | 0 | 158.3s | 31 / 0 / 0 / 0 | 8.94,8.55,8.74 → 9.62,10.14,9.4 | see JSON |
| `requester_authority` | 30 | 0 | 85.2s | 30 / 0 / 0 / 0 | 9.62,10.14,9.4 → 7.71,9.28,9.16 | see JSON |
| `parser_input` | 6 | 0 | 106.9s | 6 / 0 / 0 / 0 | 7.71,9.28,9.16 → 7.36,8.63,8.93 | see JSON |
| `nested_producer_budgets` | 7 | 1 | 108.0s | 6 / 0 / 1 / 0 | 7.36,8.63,8.93 → 9.27,8.74,8.93 | see JSON |
| `assisted_entry_history` | 11 | 0 | 103.5s | 11 / 0 / 0 / 0 | 9.27,8.74,8.93 → 7.8,8.31,8.75 | see JSON |
| `parser_history_rows` | 31 | 1 | 313.6s | 25 / 1 / 5 / 0 | 7.8,8.31,8.75 → 8.9,8.65,8.73 | see JSON |
| `terminal_evidence` | 33 | 0 | 303.5s | 33 / 0 / 0 / 0 | 8.9,8.65,8.73 → 8.57,8.69,8.7 | see JSON |
| `parser_admission` | 35 | 0 | 274.0s | 35 / 0 / 0 / 0 | 8.57,8.69,8.7 → 5.63,7.64,8.31 | see JSON |

- **11/11 completed with JUnit XML (0 timeouts, 0 skipped): 440 tests = 430 passed, 4 failed, 6 errors.**
- **Combined 13/13 serial broad files (`seventh_dispatch` 2 files + `eighth_dispatch` 11 files): 533 tests = 522 passed, 5 failed, 6 errors, 0 skipped** (vs prior parallel broad `484P/18F/30E`).
- **48-case prior failure inventory cross-reference (JUnit-backed):**
  - `eighth_dispatch_11_broad_only`: **28 passed, 1 failed (#9), 19 unmatched**.
  - `serial_13_broad_seventh_plus_eighth`: **45 passed, 2 failed (#9 `NATIVE_SOURCE_POLICY_ADMISSION_DEADLINE_EXPIRED`, #21 `over_121`), 1 unmatched (#34 parameterized into `[new]`/`[replay]`, both PASSED in `broad_parser_admission.xml`)**.

### Genuine regression caught and fixed (`parser_history_rows` 14/7 delta)

- The sole non-deadline failure across all 533 cases was
  `test_batch_and_original_reader_prove_identical_actual_history_with_fewer_SQL_guards`
  line 180 (`assert (95 - 83) == 14`).
- Root cause: `89985cd3` combined `SHOW transaction_isolation` and
  `SELECT current_setting('app.tenant_id',true)` inside the unbatched
  `if _history_rows is None:` branch of
  `NativeAssistedEntryRequestProof._envelope_with_parent`, removing 2 queries
  (1 SQL + 1 deadline SQL) from `traces[0]` without changing batched `traces[1]`.
- Minimal fix: reverted ONLY lines 104–108 of
  `modules/listing/application/native_intake_assisted_entry_request_proof.py`
  back to the two original root checks; kept `_check_pure_boundary(before)` at
  lines 173 and 236. Updated unit test
  `test_assisted_request_proof_uses_pure_return_boundary_and_retains_root_checks`
  in `tests/security/test_native_intake_parser_prerequisites.py` (`len(unknown) == 7`).
- Did **not** remove the second `command_context` in `owner.request(...)`
  (required trust boundary for direct callers).

### Post-fix verification receipts

- `ruff check` on all changed Python files: **All checks passed**.
- `post_fix_prerequisites.xml`: **36/36 passed** (`rc=0`, `cce7cdc8db121fdd445b77380c79a6b1837c62856c39d476da2141c3dcec659d`).
- `post_fix_parser_history_rows_delta.xml`: **1/1 passed** (`rc=0`, `88466d977d5f3881b790faecdb49457743fca35923864f68ae921750a083533e`; exact `14`/`7` delta restored).
- `post_fix_parser_history_rows.xml` (full file): **31/31 passed** (`rc=0`, `172.83s`, load `4.93`, `7637649d1841207cb85fb94bd5bcf2af95d94dae69b7b914b39b8aa5ec988d1a`).
- `post_fix_parser_admission.xml`: **32 passed, 0 failed, 3 setup errors** (`rc=1`, load `7.32`, `b310a8b5ba20b1176f8735b175ed797315651afed3b8da80223d006e83d61871`; all 3 errors were upstream 750ms setup deadlines in `parser_admission_case` — not retried to mask them).

### Post-fix matched clean-PG baseline (`b0c3853`) vs candidate matrix (0/2/4ms)

- Exits (baseline / candidate): **0ms `0 / 0`**, **2ms `0 / 0`**, **4ms `1 / 1`**.
- **Every candidate operation in 0/2/4ms had `consec_deadline_runs=[]`.**
- 0ms SQL / DL / consecutive deadline runs:
  - `key_after_enqueue` `parser_admit`: `149 / 72 / [4,2,3,4,2,2]` → **`135 / 59 / []`**.
  - `changed_replay` setup recheck `202`: `117 / 47 / [3,4,4,2,2,2,2,2,2]` → **`92 / 27 / []`**.
  - `changed_replay` call `202` / replay `409`: `138 / 64` + `82 / 40` → **`103 / 43 / []`** + **`62 / 28 / []`**.
  - `disabled-True` setup recheck `202` / call `202` / `403`: `117/47`, `138/64`, `12/3` → **`92/27/[]`**, **`103/43/[]`**, **`12/3/[]`**.
- 4ms/SQL client delay: baseline **`0P/3F`** (all 3 expired before completing); candidate **`2P/1F`** (`changed_replay` passed `202` in `741.4ms` / `rem=+37.9ms` and replay `409` in `415.5ms`; `disabled-True` passed `202` in `723.8ms` / `rem=+58.8ms` and `403` in `69.1ms`; `key_after_enqueue` refused via PG `QueryCanceled` `57014` before enqueue at `119/55/[]`).
- 0ms controls (`matched-candidate-0ms-controls.xml`, **3/3 passed**, `d1e0860443f76b2fbdb6e04476fe5864f1f167bd20e636fcabca6b849791b5ff`):
  - `test_parser_budget_sets_both_actual_local_timeouts_and_expiry_preserves_them`: passed.
  - `test_admission_and_replay_do_not_query_sql_for_consecutive_pure_returns`: passed (`new 190/87/[] 258.1ms rem=+495.3ms`; `replay 170/82/[] 274.4ms rem=+478.8ms`).
  - `test_admission_lock_wait_uses_the_original_root_and_rolls_back`: passed (`QueryCanceled` `57014`, `757.3ms`, `66` sampled `Lock:transactionid` waits).

### Container teardown and remaining boundaries

- `odp-parser-b35d37-v8-pg`: **0** active non-self sessions, **0** lingering synthetic databases (only `template_postgis`), stopped and removed at `2026-12-28T05:32:43Z`.
- Remaining boundaries: full 533-case broad PG suites still show occasional upstream 750ms deadline sensitivity under shared-host contention (load 6–10 on 4 CPUs); `DEV-FIX-616B9C8B365363B0` must rerun the synchronized full E2E (`130/18` and `9/9`) after merge, and `ODP-INTAKE-MIGRATION-CUTOVER-RETIRE-261221` retains business acceptance and cutover gates.
