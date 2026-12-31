# Runbook: the `dev` merge queue

Use when the merge queue on `dev` needs to be enabled, tuned, inspected, or
switched off.

Owning task: ODP-ORCH-MERGE-QUEUE-ACTIVATION-001. Prerequisite workflows landed
in ODP-ORCH-MERGE-QUEUE-ENABLEMENT-001 (PR #664, `02c847dd`).

## Why the queue exists

Every task lane branches from `dev` and merges back into it. With
"require branches to be up to date" (`strict`) on, a PR that starts its
~25 minute CI run is usually behind `dev` again before the run finishes, so it
re-runs, and re-runs again. The measured cost before the queue: 157 worker
dispatches over 8.4h to close 13 tasks, most of them re-chasing `dev` rather
than doing task work.

A merge queue removes that race. Instead of each PR proving itself against a
`dev` that keeps moving, the queue builds a temporary ref from `dev` plus the
queued PRs and runs the required checks once against that ref.

## What is configured, and where

The queue is **not** expressible in classic branch protection: GraphQL's
`updateBranchProtectionRule` mutation has no `requiresMergeQueue` input and the
REST branch-protection payload has no merge queue field. It is therefore a
repository **ruleset** named `dev-merge-queue`, while the four required
contexts stay on the classic rule. Rulesets and classic protection are
additive, so both apply.

Both surfaces are declared in `.github/branch-protection/policy.json` and
applied by `delivery_toolchain/github/apply_branch_protection.py`.

| Setting | Value | Why |
|---|---|---|
| `merge_method` | `MERGE` | Matches the existing closeout flow (`gh pr merge --merge`) and `dev`'s merge-commit history. Squash would rewrite the task commit and drop the `LLM-Agent` / `Task-ID` / `Reviewer` trailers the hooks enforce. |
| `grouping_strategy` | `ALLGREEN` | Every entry's own merge commit must be green, not just the group head. At this fleet's throughput (~1.5 merges/hour) the queue is rarely deeper than two, so the extra CI is cheap and a bad entry is ejected without bisecting the group. |
| `check_response_timeout_minutes` | `180` | The required `product` check waits for `product-db`, which can run up to 70 minutes once it has a runner. When several groups are live, jobs also wait for runners: on 2026-12-25 groups for #2130 and #2134 were ejected at 90 minutes while their jobs were still queued or running. On 2026-11-23, [merge group #1750](https://github.com/alfloop-dev/odayplus/actions/runs/45135581836) finished successfully after the previous 60-minute limit had ejected it. |
| `max_entries_to_build` | `5` | Cap on concurrent speculative CI runs. |
| `max_entries_to_merge` | `5` | Cap on how many PRs land in one group. |
| `min_entries_to_merge` | `2` | Minimum PRs to accumulate before merging group when available. Enables batching for concurrent PRs to reduce merge commit churn and base branch rebase races on `dev`. |
| `min_entries_to_merge_wait_minutes` | `10` | Bounded wait ceiling: holds a solo PR for up to 10 minutes to accumulate companion PRs before merging solo. Official GitHub documentation notes merge limits affect merges after build checks pass; offline configuration tests cannot verify GitHub timer start points or zero-added-latency claims, so real solo-PR timeline behavior is listed as a WP-35C live verification item. |

D21 confirmed the batch requirement. The `min_entries_to_merge = 2` and `min_entries_to_merge_wait_minutes = 10` parameters were first adopted by Codex as an adjustable engineering default; on 2026-10-02 they received itemized H08 sign-off (Option B) and live activation approval, and were applied to the `dev-merge-queue` ruleset and read back. Before that date the live ruleset still ran `1` / `5` minutes. See [`docs/evidence/human-decisions/ODP-MERGE-QUEUE-H08-ACTIVATION-001/README.md`](../evidence/human-decisions/ODP-MERGE-QUEUE-H08-ACTIVATION-001/README.md); live batch formation and real solo-PR hold time remain WP-35C observation items.
The `check_response_timeout_minutes` change from `60` to `90` (`ODP-DEV-MERGE-QUEUE-CHECK-TIMEOUT-261123`) received explicit H08 approval and live activation approval from the owner (蔡尚志) on 2026-11-27 in an interactive session, with all other queue parameters unchanged. Claude transcribed that approval; it is not the owner's own signature.
The change from `90` to `180` was approved by the user on 2026-12-25 and applied to the live ruleset (`20508144`) at 15:40Z, with every other parameter unchanged; `ODP-CI-CANCEL-SUPERSEDED-GROUP-20261225` brought `policy.json` in line afterwards. Do not run the apply script from a checkout that still says `90`: it would put the live limit back.
They transition repository policy from single-entry baseline (`min_entries_to_merge = 1`) to conservative batching.
Note that repository policy updates in `policy.json` (WP-35B) are distinct from live GitHub ruleset activation (WP-35C), which requires explicit operator authorization via `apply_branch_protection.py` and live solo-PR timeline receipt verification.
See [`docs/evidence/human-decisions/ODP-MERGE-QUEUE-BATCH-DESIGN-001/implementation-handoff.md`](../evidence/human-decisions/ODP-MERGE-QUEUE-BATCH-DESIGN-001/implementation-handoff.md) and [`docs/evidence/human-decisions/ODP-MERGE-QUEUE-BATCH-IMPLEMENTATION-001/README.md`](../evidence/human-decisions/ODP-MERGE-QUEUE-BATCH-IMPLEMENTATION-001/README.md).

### `strict` must be off on `dev`

`strict` ("require branches to be up to date before merging") is mutually
exclusive with a merge queue in practice: it forces every PR to be rebased onto
the current `dev` *before* it is even allowed to enter the queue, which is the
exact race the queue was installed to remove. `policy.json` therefore carries
`branches.dev.strict = false`; `main` has no queue and keeps
`strict = true`.

**A queue with `strict` still on is a half-applied state**: the queue is live,
direct merges are refused, and PRs still have to chase `dev` by hand. If
`mergeQueue(branch:"dev")` is non-null while
`branches/dev/protection/required_status_checks.strict` is `true`, either
finish the apply or roll the queue back — do not leave it there.

### Required checks on the merge group

A merge group is a different SHA from the PR head, so all four required
contexts have to report against it:

* `orchestrator`, `product`, `product-e2e-gate` — `.github/workflows/ci.yml`
  carries a `merge_group: [checks_requested]` trigger and none of these jobs
  are gated on the event type, so all three are eligible on a merge group.
  They have no `name:`; their `strategy` adds a suffix in a quick run only, which
  a merge group never is.
  `product` and `product-e2e-gate` are, however, skipped when `change-scope`
  classifies the whole change as `development_tooling` (`ci.yml:145`,
  `ci.yml:337`); GitHub counts a skipped required job as satisfied. That skip
  predates the queue and is bounded by `config/change-review-scopes.json` —
  note that `.github/workflows/` is itself a tooling prefix, so a
  workflow-only change is covered by `orchestrator` but not by
  `tests/contract`. `orchestrator` and `change-scope` carry no condition and
  always run.
* `task-review-gate` — normally stamped by the assigned reviewer onto the PR
  head. `.github/workflows/merge-queue-review-gate.yml` re-asserts it on the
  group SHA, and stamps *failure* when the admitted PR does not already carry a
  successful gate on its own head, so an unreviewed PR is ejected rather than
  merged.

If any of those stop reporting on `merge_group`, every queued PR times out and
is ejected — a queue that blocks all merges instead of speeding them up.

### Quick and full checks on a task PR

The first run of a task PR into `dev` runs quick checks only. **Re-run all jobs**
on that run runs every check. Both the PR's full run and the merge group's full
run are required, because they test different commits: the PR run tests the PR
merged into the `dev` of the moment it was pushed, the group tests it on the
current `dev` plus the PRs ahead of it. For PR #2185 the same head ran 16404 unit
tests on the PR and 16481 in the group.

| Run | Level |
|---|---|
| First attempt of a PR from `task/*` in this repository into `dev` | quick |
| The same run after **Re-run all jobs** | full |
| `task/OPS-ARCHIVE-AUTO-COMMIT-*`, any other branch, a fork, a PR into `main` | full |
| `merge_group`, `push`, `workflow_dispatch` | full, whatever the review state |

A quick run does this and nothing else:

* `orchestrator`: code boundaries, measurement defaults, requirement members,
  vocabularies, `ruff` over tooling and product code, config wiring;
* `product`: the repository secret scan, and the result of the two lanes below;
* product or mixed changes only: `product-api-contract` and `product-node`.

It runs no pytest suite, database, browser, dependency audit or performance check.

| What the PR shows | Meaning |
|---|---|
| `full-checks-requested` pending; `orchestrator (full checks not run)`, `product (full checks not run)` and `product-e2e-gate (full checks not run)` green | quick checks passed, the full checks are still owed. GitHub also lists the three required checks as expected, so the PR cannot enter the queue, approved or not |
| `full-checks-requested` green | the full checks were **started**. Only `orchestrator`, `product` and `product-e2e-gate` say how they ended |

A push is a new head: it has no status, no result and no approval, and starts with
a quick run again. The rule is the step `Decide between quick and full checks` in
`change-scope`; an unknown level runs everything.

To run the full checks of a PR by hand, use the newest `pull_request` run of its head:

```bash
gh api 'repos/alfloop-dev/odayplus/actions/workflows/ci.yml/runs?event=pull_request&head_sha=<head>&per_page=1' \
  --jq '.workflow_runs[0] | [.id, .run_attempt, .status, .conclusion] | @tsv'
gh run rerun <run id> --repo alfloop-dev/odayplus
```

* **Do not add `--failed` for this.** It keeps the level of the run: after a failed
  quick check it repeats the quick checks, after a failed full check it repeats
  only what failed.
* The run must have finished, and GitHub accepts a re-run for 30 days. After that,
  push a new version.
* A re-run tests the same merge commit as before, not a newer `dev`. The merge
  group covers the newer one.

### Superseded groups are cancelled

When an entry ahead of a PR leaves the queue, GitHub rebuilds that PR's group
on a new base. The workflow-level `concurrency` in `ci.yml` makes the new
group's CI run cancel the old one, which can no longer merge anything.

* **Only the same PR.** The key is the group commit's message (`Merge pull
  request #<n> from <branch>` plus the PR title). Groups of different PRs never
  share it and keep running side by side.
* **Never a push or a PR run.** Those use their own run id as the key, so a
  `dev` or `main` push always finishes and `automatic-dev-release` still sees
  its result.
* **If the key changes, nothing is cancelled.** Editing the PR title between
  two groups only means the old run finishes on its own.

Reading a `cancelled` CI run on `gh-readonly-queue/dev/pr-<n>-<base>`:

| What you see | Meaning | Action |
|---|---|---|
| A newer CI run exists for the same PR number | superseded; not a failure of the candidate | none; read the newer run |
| The PR has merged | the group was replaced before the merge | none |
| No newer CI run for that PR | cancelled by a person, a timeout or GitHub, not by this rule | find out who or what cancelled it, then treat it as a queue failure |

List a PR's groups, newest first:

```bash
gh api 'repos/alfloop-dev/odayplus/actions/workflows/ci.yml/runs?event=merge_group&per_page=100' \
  --jq '.workflow_runs[] | select(.head_branch | contains("/pr-<n>-")) | [.id, .status, .conclusion, .created_at] | @tsv'
```

* **`orchestrator`, `product` and `product-e2e-gate` show `failure` in the
  cancelled run.** They run with `always()`, so they still report, and they
  refuse the cancelled jobs they depend on. The new run stays `pending` until
  they finish. In the six runs cancelled by hand on 2026-12-25 that took from
  under 1 minute to about 11 minutes, mostly waiting for a runner.
* **Approval is kept.** `.orchestrator/github_reconciliation.py` counts
  `cancelled` as a failure, but records it as stale when a newer group for the
  same approved head is pending or successful. This rule always creates the
  newer run first. Cancelling by hand before a newer group exists does send the
  task back to review; that happened to #2130 on 2026-12-25 at 15:42Z.
* **Do not re-run a superseded run.** The re-run uses the same key and would
  cancel the live group.

### A `dev` push reuses its group's result

The last group of a merge becomes the `dev` commit itself, so the push would run
the same checks on the same SHA again. The push still starts CI and still gets
its own conclusion, which the automatic dev release and `promote-dev-to-main`
read. Its `change-scope` job looks once for a `merge_group` run it can stand on.

A run is reused only when all of this holds; anything else, including a failed
or slow GitHub lookup, runs every check as before:

* the push goes to `dev` and this is its first attempt;
* there is exactly one `merge_group` run of `ci.yml` for the SHA, in this
  repository's `dev` queue, completed with `success`;
* every job and shard the push needs, `performance-gate` included, is listed
  once in that run's attempt with `success`. What the push needs comes from
  `before..after`, not from the group's own range. A group whose own change is
  tooling-only skips the product jobs and cannot cover a push that also delivers
  a product change (PR #2204, run 52071315814).

| Question | Where to look |
|---|---|
| Was a run reused, and which one? | the push run's summary: `Reusing merge_group CI run <run id>/<attempt>` |
| Why not? | the step `Look for a complete merge group run of this commit` in `change-scope` |
| What does a reused push show? | the test jobs are skipped; `orchestrator`, `product` and `product-e2e-gate` still run and check that every one of them was skipped |

The rule lives in `delivery_toolchain/governance/verify_ci_product_jobs.py`.
Before an automatic dev release, `automatic_dev.py` looks the `merge_group` run
up and checks its jobs again; a green push with unexplained skipped jobs is
refused. On `pull_request` and `merge_group` runs reuse never applies, and the
required checks fail if their jobs were skipped.

A shard added to or removed from `ci.yml` must also change in
`verify_ci_product_jobs.py`. `tests/tooling/test_ci_product_parallel.py` fails
until both agree.

### Run every check by hand

For a PR, see "Quick and full checks on a task PR". Otherwise there are two ways,
and neither ever reuses a result:

* **A `dev` commit that already has a push run:** open that run and choose
  **Re-run all jobs**, or `gh run rerun <run id>`. This is also the way out when
  a reused push can no longer be released. Do not use **Re-run failed jobs** for
  this: it keeps the skipped jobs skipped.
* **The tip of a branch:**

  ```bash
  gh workflow run ci.yml --repo alfloop-dev/odayplus --ref dev
  gh run list --repo alfloop-dev/odayplus --workflow ci.yml --event workflow_dispatch --limit 3
  ```

  It always runs in `product_or_mixed` scope. The **Run workflow** button on the
  Actions page appears only once the `ci.yml` on `main`, the default branch, has
  the `workflow_dispatch` trigger too.

A manual run on `dev` does not request a dev release, because that needs the push
run. It is still a CI run on `dev`, so if it succeeds `promote-dev-to-main` starts
as it does after a push.

## Apply

```bash
python3 delivery_toolchain/github/apply_branch_protection.py
```

Applies classic protection to `dev` and `main` from the policy, then creates or
updates the `dev-merge-queue` ruleset, then reads back
`repository.mergeQueue(branch:"dev")` and fails if the state does not match.

Read-only inspection:

```bash
python3 delivery_toolchain/github/apply_branch_protection.py --verify-only
```

Requires an admin token (`viewerPermission: ADMIN`); a non-admin run prints the
HUMAN/OPS ACTION REQUIRED block with the settings to apply by hand.

## Rollback

Disabling the queue restores direct PR auto-merge:

```bash
python3 delivery_toolchain/github/apply_branch_protection.py --disable-merge-queue
```

This deletes the `dev-merge-queue` ruleset and re-applies classic protection
with `strict` forced back to `true` on every branch, which is the pre-queue
configuration. Nothing else has to be reverted:

* The supervisor's single admission path (see "Who admits a PR" below)
  issues `gh pr merge --auto --merge`, which GitHub handles as protected
  direct auto-merge when no queue is active and as queue enqueue when the
  queue is active. The queue probe is cached per supervisor process, so
  restart the supervisor after a rollback for CI-green PRs to take the
  no-queue route; until then they keep using `--auto --merge`, which is still
  valid on a base without a queue.
* The `merge_group` triggers in `ci.yml` and `merge-queue-review-gate.yml` are
  inert once nothing emits `merge_group` events.

Manual equivalent, if the script cannot be run:

```bash
gh api repos/alfloop-dev/odayplus/rulesets --jq '.[] | select(.name=="dev-merge-queue") | .id'
gh api -X DELETE repos/alfloop-dev/odayplus/rulesets/<id>
gh api -X PUT repos/alfloop-dev/odayplus/branches/dev/protection --input - <<'JSON'
{"required_status_checks":{"strict":true,"contexts":["orchestrator","product","product-e2e-gate","task-review-gate"]},"enforce_admins":true,"required_pull_request_reviews":null,"restrictions":null}
JSON
```

PRs already sitting in the queue are dequeued when the queue is deleted; they
stay open and can be merged directly again.

## Who admits a PR

Approved task PRs have exactly one admission owner:
`dispatch_ready_tasks` -> `advance_approved_prs_to_merge` ->
`route_approved_pr_to_merge` in `.orchestrator/dispatch_engine.py`. The GitHub
bus (`sync_github_bus` -> `sync_outbound`) used to issue its own
`gh pr merge --auto --merge` every poll as well, with no window or attempt
cap; it now only projects the dispatcher's record into bus state
(`auto_merge.owner = dispatch_engine.route_approved_pr_to_merge`) and makes no
GitHub call for task PRs. Archive housekeeping PRs
(`task/OPS-ARCHIVE-AUTO-COMMIT-*`) have no canonical task, so the bus still
arms those through the same `issue_pr_merge_admission` helper.

Each tick, for a `review_approved` task whose CI is green - or still running,
when `branch_workflow.task_pr.auto_merge` is on - the route:

1. **Reads back the PR** in the task's repository and refuses (`blocked`, no
   mutation) unless it is OPEN, targets the task base, comes from a branch
   naming the task, and its head is exactly `approved_head`. A moved head is
   unreviewed work and needs its own review. An unreadable PR or unreadable
   queue enrollment is `unknown`: nothing is issued and it is never treated
   as "not queued". "Not queued" must be stated, not inferred: the GraphQL
   node has to name the same PR number, head, base and source branch as the
   PR read just before it (a PR retargeted between the two reads is not this
   one), and read OPEN,
   `merged: false`, `isInMergeQueue: false` and a null `mergeQueueEntry`. A
   missing field, a contradiction (an entry beside `isInMergeQueue: false`,
   `state` and `merged` disagreeing) or another PR, head, base or branch is
   `unknown`. The GraphQL node carries no arming state, so "not admitted"
   also needs the PR view to say nothing is armed: an explicit null
   `autoMergeRequest`. A view without that field, or with anything other
   than null or GitHub's object, has not reported arming and is `unknown`
   before the mutation (nothing is issued) and in the step 6 readback
   (`unconfirmed`, attempt kept - never a refusal that refunds it).
2. **Does not re-issue** when GitHub already reports the PR armed
   (`autoMergeRequest`) or queued (`isInMergeQueue`); that observation is
   recorded with zero attempts. Armed and queued are held to the same whole
   answer as "not queued": only an OPEN PR holds a pending admission, so an
   `autoMergeRequest` on a PR view that is not OPEN, or `isInMergeQueue: true`
   on a node that is not OPEN with `merged: false` and a present (null or
   populated) `mergeQueueEntry`, is `unknown` - neither recorded as admitted
   nor read as absence. An OPEN, unmerged node with the flag set is queued
   whether or not GitHub has filled in the entry detail yet. The same rule
   classifies the step 6 readback.
3. **Bounds retries** on `task.merge_route` for that exact head: no re-issue
   within 30 minutes of the last one, and no more than four admissions
   (`stalled` is reported instead). The counter belongs to the head, not to
   the tree; a new head starts a new record only after a new review.
4. **Reserves the attempt first.** The incremented `merge_route` is committed
   through the canonical revision CAS (`commit_canonical_task_transition`)
   before `gh` is called. A rejected (stale) write reloads status and issues
   nothing that tick, so a concurrent writer cannot make an admission the
   counter does not know about. A committed write is not yet permission:
   the writer syncs and reloads after releasing its lock, and a reviewer
   reopen, a newly approved head, a retargeted PR/base/repository or a task
   leaving its approved state may be recorded in between. The reloaded task
   must still be the same task, repository, PR, base and approved head and
   still carry this reservation; otherwise nothing is issued and nothing
   stale is written back over the other writer's record (the committed
   attempt stays counted only if that record kept it). An offline mutation
   keeps the attempt because its outcome is unknown. Any other failed
   mutation is read back (step 6) before it is called a refusal - a 5xx or a
   dropped response can arrive after GitHub applied it: if GitHub shows the PR armed, queued or
   merged, that is the outcome; only a whole `not_admitted` readback restores
   the previous record (a definite refusal, retried next tick); anything it
   cannot settle is `unconfirmed` and keeps the counted attempt. A failed
   undraft is a refusal too, since no admission was issued after it.
5. **Issues one command**: `gh pr merge --auto --merge` (queue enqueue, or
   protected auto-merge on a base without a queue), or `gh pr merge --merge`
   only for a repository without a queue whose checks are already green and
   whose PR GitHub reports immediately mergeable (`CLEAN`, `HAS_HOOKS` or
   `UNSTABLE`, as `gh` itself defines it). A green PR still `BLOCKED` by a
   required review or rule, `BEHIND` under strict protection, or in draft is
   armed with `--auto --merge`, so GitHub merges it once protection is met.
   A draft is marked ready first on either route. Never `--admin`.
6. **Reads back again** and records `queued`, `armed`, `merged`, or
   `unconfirmed`. A zero exit alone is never recorded as queued or merged;
   `unconfirmed` still counts toward the window and the cap. The readback is
   bound to the head, base and branch checked in step 1: if any of them moved
   in between - in the PR view or in the GraphQL queue node - the answer
   belongs to another PR state and is recorded as
   `unconfirmed`, never as the approved head's `queued`/`armed`/`merged`; the
   next tick's step 1 then refuses a moved head or base, and anything still
   passing step 1 stays under the same window and cap. Base and branch are
   compared exactly, because git refs are case-sensitive (`dev` -> `DEV` is
   another base); only the hex head SHA is compared without case. Archive
   housekeeping PRs go through the same readers and the same binding.

Bounded recovery: a task reported `stalled` or `unconfirmed` is not retried
past the cap - look at the PR's queue entry and required checks. Clearing
`merge_route` by hand is not the recovery; it erases the counter that keeps
the retry bounded. A queue ejection (the PR conflicts with `dev` after an
earlier merge) returns the task to its owner to advance the base and be
reviewed again.

## Verify

```bash
gh api graphql -f query='{repository(owner:"alfloop-dev",name:"odayplus"){mergeQueue(branch:"dev"){id configuration{mergeMethod mergingStrategy checkResponseTimeout maximumEntriesToBuild maximumEntriesToMerge minimumEntriesToMerge minimumEntriesToMergeWaitTime}}}}'
gh api repos/alfloop-dev/odayplus/branches/dev/protection/required_status_checks --jq '{strict,contexts}'
```

Queue on and correctly configured means `mergeQueue` is non-null and `strict`
is `false`.

## Symptoms and first moves

| Symptom | Likely cause | First move |
|---|---|---|
| A PR is ejected with `checks_timed_out` | a required context did not report before the live deadline | compare the live timeout and ejection time with the `merge_group` workflow and job timestamps. If a context never appears, check the triggers in `ci.yml` and `merge-queue-review-gate.yml` |
| A `merge_group` CI run is `cancelled` | usually a newer group for the same PR replaced it | see "Superseded groups are cancelled" above |
| `gh pr merge` fails with a merge-queue error | a caller is still merging directly | that caller needs the `--auto` enqueue path |
| Queue merges nothing while PRs sit "ready to merge" | nothing is enqueueing them | check the task's `merge_route` and `next`: `blocked` / `unknown` / `stalled` say why; the dispatcher stage (`dispatch_ready_tasks`) must be running - it is skipped while watchdog safe mode, discussion planning, or a dirty control plane holds dispatch |
| PRs still report `BEHIND` | `strict` is still on for `dev` | re-apply the policy; see "`strict` must be off on `dev`" above |
| An approved PR waits on `orchestrator`, `product` and `product-e2e-gate` "expected" | only its quick checks ran | re-run all jobs of its `pull_request` run; see "Quick and full checks on a task PR" |
| Queue must go away now | any of the above, unresolved | run the rollback above |
