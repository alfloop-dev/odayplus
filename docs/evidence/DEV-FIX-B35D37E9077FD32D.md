# Native parser admission deadline — incremental investigation

Task: `DEV-FIX-B35D37E9077FD32D` (`native-parser-admission-deadline`).
Date: 2026-12-27. Owner: Pi. Assigned independent reviewer: Antigravity4.
**Not ready for review or done. Broader PostgreSQL regression is incomplete.**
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
- Final prerequisites + full `test_native_intake_parser_admission_postgresql.py`:
  **exit 0, 65 passed (31 + 34), 0 skipped**. Includes exact replay, version conflict,
  actual timeouts, expired SQL observation preserving GUCs, real lock wait,
  after-enqueue and after-final-confirmation expiry, earlier real-source expiry,
  audit/signing loss and atomic rollback. These controls do not increase any deadline.
- Security globs `test_native_intake_parser*.py`,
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

## Remaining work / integration ownership

1. Obtain complete broad integration receipts, with immediate per-test failure
   reporting, and diagnose the earlier changed_replay failure without calling
   it an environmental flake on the basis of one passing diagnostic.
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
