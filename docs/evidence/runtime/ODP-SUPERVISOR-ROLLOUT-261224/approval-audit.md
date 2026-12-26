# Supervisor Rollout Pre-Flight Independent Approval Audit & Risk A/B Verification

> 換版目標 `878025ee` 的最新稽核在[第 8 節](#8-換版目標-878025ee-的核准稽核2026-12-24)。下方摘要與第 1 至 6 節只涵蓋 `e4d8c52d..53021cfc`。

## Metadata & Scope

| Item | Value |
| --- | --- |
| Task ID | `ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224-DEV` |
| Original Card / Reconnection Point | `ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224` (candidate `68185e665500f73c285f94aa2be16678f0302359` untouched; push, test, and dev-write approval conditions remain unchanged) |
| Fixed Audit Range | `e4d8c52d165eab13688e57c76ccfda57d2b9dd8e..53021cfcafdf62d0d44e900fda140d84277643de` |
| First-Parent Commit Count | **31** (31 PR merges, 0 direct commits; matches `git log --first-parent --oneline <range> \| wc -l`) |
| Author / Auditor | `Antigravity2` (`antigravity_secondary`) |
| Assigned Reviewer | `Claude2` (`claude_lupin`) |
| Mode | Read-only audit; only adds this report file. No code, config, `.orchestrator/worker_failure_policy.py` (PR #1950), credentials, or live supervisor/queue modified. |

## Executive Summary

| Check | Result | Detail |
| --- | --- | --- |
| Independent Approval Audit (31/31) | **PASS** | All 31 PR merges have canonical pre-merge independent approval on the exact merged head SHA (`approved_head == p2 == PR headRefOid`) and `appr_ts <= merge_commit_date <= mergedAt`. `Tooling scope review gate` and `CI` are **not** counted as independent review. |
| Account-Pool Independence (31/31) | **PASS** | Verified via `dispatch_policy.review_is_independent` across `owner`, `review_submission.source_authors`, and all non-merge commit `LLM-Agent` trailers (`Claude=claude_main`, `Claude2=claude_lupin`, `Antigravity/3/6/7=antigravity_main`, `Antigravity2=antigravity_secondary`, `Pi=pi_chatgpt`). |
| Merge-Tree Recomputation (31/31, incl. 5 `.orchestrator/` merges) | **PASS** | For all 31 merges, recomputed `git merge-tree --write-tree <p1> <p2>` equals `<merge>^{tree}`, `git diff-tree --cc` is empty, and `git diff --name-only <p1> <merge>` equals `git diff --name-only <merge-base> <p2>`. Zero out-of-scope diffs. |
| `scripts/ai_status.py` & `scripts/orchestrator/*` | **0 changes** | None of the 31 merges touched `scripts/ai_status.py`, `scripts/orchestrator/*`, or any other file under `scripts/`. |
| `independent approval outstanding` Breakdown | **0 truly unapproved / 0 missing task records** | 3 active `review_approved` (not yet closed to `done`: PR #2069, #2078, #2075); 28 archived in `ai-task-archive/tasks/` (12 oldest rotated out of active `ai-activity-log.jsonl`, recoverable from `archive.handoffs` + `task-review-gate`); 31/31 have empty GitHub PR `reviews: []`. |
| Risk A (`permission_broker.py classify` @ `53021cfc`) | **PARTIAL / CAVEAT** | `gh pr merge` (`defer`/`deny`), `rm -rf <path>` (`defer`/`deny`), bare/HEAD/protected-branch `git push` (`defer`/`deny`), `gcloud` mutating verbs (`defer`), and MCP-escalated Bash (`claude_permission_prompt_mcp.py:119`) are **fixed** (PR #2086, #2080). **Residual caveat**: explicit pushes to non-protected named branches such as `fix/seed-dev-orders-reread-tooling-261224` still classify as `allow` in `permission_broker.py`. |
| Risk B (`worker_lifecycle.py` @ `53021cfc`) | **FIXED** | PR #2079 + PR #2085 fixed both paths. Live MCP-waiting workers are not double-launched on `allow` and not marked `failed` on `deny`. Exiting workers (`deferred_tool_use` or `runner_status='failed'`) are waited on until process exit before resuming once or failing. |
| Out-of-Scope Follow-Up (PR #1950) | **TRACKED** | `.orchestrator/worker_failure_policy.py:4361-4363` (`resume_claude_worker` omits `--permission-prompt-tool`) belongs to PR #1950 and was **not** modified. |
| Rollout Recommendation | **CONDITIONAL GO** | No unapproved commits in `e4d8c52d..53021cfc`; Risk B fixed. Supervisor should decide on (1) closing the 3 active `review_approved` cards (#2069, #2078, #2075), (2) whether broker `allow` for `fix/*` branch push is acceptable (relying on MCP escalation) or needs a narrow follow-up before original card push, and (3) tracking PR #1950. |

---

## 1. Complete First-Parent Commit & Independent Approval Ledger (31 / 31)

> **Independence Rule:** `Tooling scope review gate` and `CI` are automated checks only and are **never** counted as independent review. Every approval below is verified from canonical Pantheon records (`ai-status.json` / `ai-task-archive/tasks/<TASK_ID>.json` / `ai-activity-log.jsonl` / `archive.handoffs`), corroborated by GitHub `task-review-gate` status context on the exact head SHA, and checked with `dispatch_policy.agent_account_pool_id` / `review_is_independent`.
>
> **Verified Account Pools (`scripts/ai_status.py:4060-4086`, `.orchestrator/dispatch_policy.py:717-720`):**
> - `Claude` -> `claude_main` | `Claude2` -> `claude_lupin`
> - `Antigravity`, `Antigravity3`, `Antigravity6`, `Antigravity7` -> `antigravity_main` | `Antigravity2` -> `antigravity_secondary`
> - `Pi` -> `pi_chatgpt`
>
> **GitHub Metadata Note:** Across all 31 PRs, `author.login` and `mergedBy.login` are `ajoe734` (shared account) and GitHub PR `reviews` is `[]`. Canonical board/archive records are the authoritative author/reviewer identity source.

| # | PR | Task ID | Owner / Source Authors (commit `LLM-Agent`) | Reviewer / Approver (pool) | Approved Head SHA (`== p2 == PR head`) | Approval Time & Source | `task-review-gate` | Same-SHA CI (Workflow `#run_id`: ok/total) | Merge SHA & Time (`git` / GH `mergedAt`) | Board Source & Status |
| -: | -: | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | #2085 | `DEV-FIX-F97E8BA18323B48C` | owner:`Claude2` | `Antigravity2` / `Antigravity2`<br>(`antigravity_secondary`, indep=`True`) | `5e6a9b35cc`<br>(`5e6a9b35cc`) | `2026-12-24T07:47:25Z`<br>ai-activity-log.jsonl(review_approved) | `SUCCESS`<br>`2026-12-24T07:47:27Z` | CI `#51536738933`: PASS (14ok/8skip/22)<br>EMGI consumer repository boundary `#51536738773`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51536738805`: PASS (2ok/0skip/2) | `53021cfcaf`<br>git:`2026-12-24T07:48:27Z`<br>gh:`2026-12-24T08:05:10Z` | `archive` / `done` |
| 2 | #2086 | `DEV-FIX-D26F5858E574F5A7` | owner:`Claude2` | `Antigravity2` / `Antigravity2`<br>(`antigravity_secondary`, indep=`True`) | `0c5b42eb1b`<br>(`0c5b42eb1b`) | `2026-12-24T07:36:19Z`<br>ai-activity-log.jsonl(review_approved) | `SUCCESS`<br>`2026-12-24T07:36:22Z` | CI `#51535605256`: PASS (14ok/8skip/22)<br>EMGI consumer repository boundary `#51535605096`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51535605343`: PASS (2ok/0skip/2) | `388f859a79`<br>git:`2026-12-24T07:40:39Z`<br>gh:`2026-12-24T07:51:52Z` | `archive` / `done` |
| 3 | #2077 | `ODP-LEGACY-EXTERNAL-CUTOVER-RETIRE-261221` | owner:`Claude2` | `Antigravity2` / `Antigravity2`<br>(`antigravity_secondary`, indep=`True`) | `b8b38ffe66`<br>(`b8b38ffe66`) | `2026-12-24T07:15:16Z`<br>ai-activity-log.jsonl(review_approved) | `SUCCESS`<br>`2026-12-24T07:15:20Z` | CI `#51499936635`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51499936455`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51499936530`: PASS (2ok/0skip/2) | `31c689082b`<br>git:`2026-12-24T07:16:05Z`<br>gh:`2026-12-24T07:45:16Z` | `archive` / `done` |
| 4 | #2082 | `ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-8` | owner:`Claude2` | `Antigravity2` / `Antigravity2`<br>(`antigravity_secondary`, indep=`True`) | `7f35f26924`<br>(`7f35f26924`) | `2026-12-24T06:12:56Z`<br>ai-activity-log.jsonl(review_approved) | `SUCCESS`<br>`2026-12-24T06:13:01Z` | CI `#51518553844`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51518553872`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51518553868`: PASS (2ok/0skip/2) | `53c45e9411`<br>git:`2026-12-24T06:17:13Z`<br>gh:`2026-12-24T06:48:20Z` | `archive` / `done` |
| 5 | #2079 | `DEV-FIX-9B12E42411A13C48` | owner:`Claude2` | `Antigravity2` / `Antigravity2`<br>(`antigravity_secondary`, indep=`True`) | `510ded034d`<br>(`510ded034d`) | `2026-12-24T05:32:35Z`<br>ai-activity-log.jsonl(review_approved) | `SUCCESS`<br>`2026-12-24T05:32:39Z` | CI `#51516884007`: PASS (14ok/8skip/22)<br>EMGI consumer repository boundary `#51516883816`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51516883842`: PASS (2ok/0skip/2) | `9454f8e713`<br>git:`2026-12-24T05:37:24Z`<br>gh:`2026-12-24T06:00:00Z` | `archive` / `done` |
| 6 | #2069 | `DEV-FIX-6D87A6B140C433A0` | owner:`Claude` | `Antigravity2` / `Antigravity2`<br>(`antigravity_secondary`, indep=`True`) | `6fd8f62532`<br>(`6fd8f62532`) | `2026-12-24T05:21:35Z`<br>ai-activity-log.jsonl(review_approved) | `SUCCESS`<br>`2026-12-24T05:21:41Z` | CI `#51488800683`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51488800659`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51488800730`: PASS (2ok/0skip/2) | `a7d4814135`<br>git:`2026-12-24T05:22:41Z`<br>gh:`2026-12-24T06:00:00Z` | `active` / `review_approved` |
| 7 | #2080 | `DEV-FIX-C3EE627E5E9D0A0C` | owner:`Antigravity2` | `Claude2` / `Claude2`<br>(`claude_lupin`, indep=`True`) | `c588eeccd3`<br>(`c588eeccd3`) | `2026-12-24T05:09:04Z`<br>ai-activity-log.jsonl(review_approved) | `SUCCESS`<br>`2026-12-24T05:09:10Z` | CI `#51512855012`: PASS (14ok/8skip/22)<br>EMGI consumer repository boundary `#51512854996`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51512855007`: PASS (2ok/0skip/2) | `d54d45eb6e`<br>git:`2026-12-24T05:17:17Z`<br>gh:`2026-12-24T05:35:38Z` | `archive` / `done` |
| 8 | #2072 | `ODP-INTAKE-MIGRATION-CUTOVER-RETIRE-261221-DEV` | owner:`Claude2`<br>src:`Claude` | `Antigravity2` / `Antigravity2`<br>(`antigravity_secondary`, indep=`True`) | `59b059d3dc`<br>(`59b059d3dc`) | `2026-12-24T05:04:45Z`<br>ai-activity-log.jsonl(review_approved) | `SUCCESS`<br>`2026-12-24T05:04:49Z` | Assisted Listing Intake Design Contract Gate `#51502973631`: PASS (1ok/0skip/1)<br>CI `#51502973604`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51502973560`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51502973702`: PASS (2ok/0skip/2) | `372051b4a6`<br>git:`2026-12-24T05:05:35Z`<br>gh:`2026-12-24T05:35:38Z` | `archive` / `done` |
| 9 | #2074 | `ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-7` | owner:`Claude2` | `Antigravity2` / `Antigravity2`<br>(`antigravity_secondary`, indep=`True`) | `9273e9a34d`<br>(`9273e9a34d`) | `2026-12-24T04:09:40Z`<br>ai-activity-log.jsonl(review_approved) | `SUCCESS`<br>`2026-12-24T04:09:44Z` | CI `#51497296833`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51497296857`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51497296841`: PASS (2ok/0skip/2) | `84d5b7f90b`<br>git:`2026-12-24T04:10:15Z`<br>gh:`2026-12-24T04:40:33Z` | `archive` / `done` |
| 10 | #2078 | `DEV-FIX-B6BADE7D67247963` | owner:`Claude` | `Claude2` / `Claude2`<br>(`claude_lupin`, indep=`True`) | `0ed687c9d6`<br>(`0ed687c9d6`) | `2026-12-24T03:51:48Z`<br>ai-activity-log.jsonl(review_approved) | `SUCCESS`<br>`2026-12-24T03:52:01Z` | CI `#51501966260`: PASS (14ok/8skip/22)<br>EMGI consumer repository boundary `#51501966377`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51501966228`: PASS (2ok/0skip/2) | `a09826ad58`<br>git:`2026-12-24T03:58:16Z`<br>gh:`2026-12-24T04:25:21Z` | `active` / `review_approved` |
| 11 | #2075 | `DEV-FIX-E41027A52C336538` | owner:`Claude` | `Antigravity2` / `Antigravity2`<br>(`antigravity_secondary`, indep=`True`) | `20fd955e1e`<br>(`20fd955e1e`) | `2026-12-24T03:42:37Z`<br>ai-activity-log.jsonl(review_approved) | `SUCCESS`<br>`2026-12-24T03:43:23Z` | CI `#51495842035`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51495842157`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51495842218`: PASS (2ok/0skip/2) | `595fca32f8`<br>git:`2026-12-24T03:49:40Z`<br>gh:`2026-12-24T04:25:21Z` | `active` / `review_approved` |
| 12 | #2068 | `ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001-DEV-5` | owner:`Claude2` | `Claude` / `Claude`<br>(`claude_main`, indep=`True`) | `669586e2b2`<br>(`669586e2b2`) | `2026-12-23T18:41:11Z`<br>ai-activity-log.jsonl(review_approved) | `SUCCESS`<br>`2026-12-23T18:41:16Z` | CI `#51398616077`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51398615624`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51398615680`: PASS (2ok/0skip/2) | `f0c16f8241`<br>git:`2026-12-23T18:41:56Z`<br>gh:`2026-12-23T19:12:51Z` | `archive` / `done` |
| 13 | #2066 | `DEV-FIX-3FB6A5909C6DFD6D` | owner:`Claude2` | `Claude` / `Claude`<br>(`claude_main`, indep=`True`) | `76486eb3fb`<br>(`76486eb3fb`) | `2026-12-23T13:04:18Z`<br>ai-activity-log.jsonl(review_approved) | `SUCCESS`<br>`2026-12-23T13:04:20Z` | CI `#51326689539`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51326689425`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51326689474`: PASS (2ok/0skip/2) | `b8e822e149`<br>git:`2026-12-23T13:07:47Z`<br>gh:`2026-12-23T13:41:02Z` | `archive` / `done` |
| 14 | #2065 | `ODP-LEGACY-EXTERNAL-CUTOVER-RETIRE-261221-DEV` | owner:`Claude` | `Claude2` / `Claude2`<br>(`claude_lupin`, indep=`True`) | `2152f29beb`<br>(`2152f29beb`) | `2026-12-23T12:19:57Z`<br>ai-activity-log.jsonl(review_approved) | `SUCCESS`<br>`2026-12-23T12:19:58Z` | CI `#51323991600`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51323991804`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51323991750`: PASS (2ok/0skip/2) | `bb90617e3f`<br>git:`2026-12-23T12:20:26Z`<br>gh:`2026-12-23T12:58:39Z` | `archive` / `done` |
| 15 | #2063 | `ODP-DELIVERABLE-REPORTS-AVM-ATTACHMENTS-261221` | owner:`Claude`<br>src:`Pi`,`Antigravity6`,`Claude`<br>git:`Claude`,`Antigravity6`,`Pi` | `Claude2` / `Claude2`<br>(`claude_lupin`, indep=`True`) | `7f15ad7e4e`<br>(`7f15ad7e4e`) | `2026-12-23T12:12:41Z`<br>ai-activity-log.jsonl(review_approved) | `SUCCESS`<br>`2026-12-23T12:12:44Z` | CI `#51322310490`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51322310492`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51322310503`: PASS (2ok/0skip/2) | `a2eec58242`<br>git:`2026-12-23T12:16:36Z`<br>gh:`2026-12-23T12:48:39Z` | `archive` / `done` |
| 16 | #2064 | `ODP-PRODUCTION-MODEL-REGISTRY-001-DEV-3` | owner:`Claude` | `Antigravity2` / `Antigravity2`<br>(`antigravity_secondary`, indep=`True`) | `557883b66f`<br>(`557883b66f`) | `2026-12-23T10:52:28Z`<br>ai-activity-log.jsonl(review_approved) | `SUCCESS`<br>`2026-12-23T10:52:30Z` | CI `#51307367033`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51307367207`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51307367188`: PASS (2ok/0skip/2) | `7606ea9ed5`<br>git:`2026-12-23T10:52:49Z`<br>gh:`2026-12-23T11:25:19Z` | `archive` / `done` |
| 17 | #2061 | `ODP-LISTING-RADAR-PHOTOS-HISTORY-261221` | owner:`Claude` | `Claude2` / `Claude2`<br>(`claude_lupin`, indep=`True`) | `8cc9d3b464`<br>(`8cc9d3b464`) | `2026-12-23T09:57:08Z`<br>ai-activity-log.jsonl(review_approved) | `SUCCESS`<br>`2026-12-23T09:57:13Z` | CI `#51296351749`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51296351739`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51296351704`: PASS (2ok/0skip/2) | `7271e8974b`<br>git:`2026-12-23T09:57:46Z`<br>gh:`2026-12-23T10:26:01Z` | `archive` / `done` |
| 18 | #2058 | `ODP-DEV-ORDER-RUN-SETTLEMENT-261223` | owner:`Claude2` | `Antigravity2` / `Antigravity2`<br>(`antigravity_secondary`, indep=`True`) | `c83be0a02e`<br>(`c83be0a02e`) | `2026-12-23T08:36:12Z`<br>ai-activity-log.jsonl(review_approved) | `SUCCESS`<br>`2026-12-23T08:36:17Z` | CI `#51280732605`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51280732624`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51280732592`: PASS (2ok/0skip/2) | `329e9c1558`<br>git:`2026-12-23T08:36:48Z`<br>gh:`2026-12-23T09:11:34Z` | `archive` / `done` |
| 19 | #2052 | `ODP-INTAKE-CANONICAL-FRESHNESS-261221` | owner:`Claude` | `Claude2` / `Claude2`<br>(`claude_lupin`, indep=`True`) | `72074d3bef`<br>(`72074d3bef`) | `2026-12-23T06:56:40Z`<br>ai-activity-log.jsonl(review_approved) | `SUCCESS`<br>`2026-12-23T06:56:43Z` | Assisted Listing Intake Design Contract Gate `#51265513390`: PASS (1ok/0skip/1)<br>CI `#51265513394`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51265513553`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51265513543`: PASS (2ok/0skip/2) | `6faf46c71a`<br>git:`2026-12-23T06:57:12Z`<br>gh:`2026-12-23T07:24:25Z` | `archive` / `done` |
| 20 | #2017 | `ODP-MODEL-QUALITY-VALIDATION-BINDING-261221` | owner:`Antigravity2`<br>src:`Antigravity3`,`Pi`,`Antigravity7`,`Claude`,`Antigravity2`<br>git:`Antigravity2`,`Claude`,`Antigravity7`,`Pi`,`Antigravity3` | `Claude2` / `Claude2`<br>(`claude_lupin`, indep=`True`) | `c72775b151`<br>(`c72775b151`) | `2026-12-23T02:02:28Z`<br>archive.handoffs | `SUCCESS`<br>`2026-12-23T02:02:31Z` | CI `#51216370843`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51216370805`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51216370951`: PASS (2ok/0skip/2) | `a163a0799d`<br>git:`2026-12-23T02:02:57Z`<br>gh:`2026-12-23T02:34:31Z` | `archive` / `done` |
| 21 | #2025 | `ODP-EMGI-DATA-PLATFORM-TRANSPORT-261221` | owner:`Claude`<br>src:`Claude2`,`Claude`<br>git:`Claude`,`Claude2` | `Antigravity2` / `Antigravity2`<br>(`antigravity_secondary`, indep=`True`) | `e72f8e9c18`<br>(`e72f8e9c18`) | `2026-12-23T00:58:36Z`<br>archive.handoffs | `SUCCESS`<br>`2026-12-23T00:58:41Z` | CI `#50983519447`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#50983519645`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#50983519482`: PASS (2ok/0skip/2) | `0eaf3681ef`<br>git:`2026-12-23T01:40:02Z`<br>gh:`2026-12-23T02:15:38Z` | `archive` / `done` |
| 22 | #2053 | `ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-6` | owner:`Claude2`<br>src:`Antigravity2` | `Claude` / `Claude`<br>(`claude_main`, indep=`True`) | `833e2af733`<br>(`833e2af733`) | `2026-12-23T00:45:00Z`<br>archive.handoffs | `SUCCESS`<br>`2026-12-23T00:45:09Z` | CI `#51204756171`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51204756133`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51204756134`: PASS (2ok/0skip/2) | `37bedcbe42`<br>git:`2026-12-23T00:46:09Z`<br>gh:`2026-12-23T01:23:01Z` | `archive` / `done` |
| 23 | #2027 | `ODP-SITESCORE-V3-FEASIBILITY-ECONOMICS-WIRING-261221` | owner:`Claude2`<br>src:`Antigravity6`,`Claude`,`Claude2`<br>git:`Claude2`,`Claude`,`Antigravity6` | `Antigravity2` / `Antigravity2`<br>(`antigravity_secondary`, indep=`True`) | `8c98932df8`<br>(`8c98932df8`) | `2026-12-23T00:41:40Z`<br>archive.handoffs | `SUCCESS`<br>`2026-12-23T00:41:45Z` | CI `#51196288604`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51196288797`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51196288578`: PASS (2ok/0skip/2) | `d8c1643872`<br>git:`2026-12-23T00:42:31Z`<br>gh:`2026-12-23T01:12:59Z` | `archive` / `done` |
| 24 | #2050 | `ODP-LISTING-RADAR-PHOTOS-HISTORY-261221-DEV-2` | owner:`Antigravity2` | `Claude` / `Claude`<br>(`claude_main`, indep=`True`) | `6f59bf5ff3`<br>(`6f59bf5ff3`) | `2026-12-22T23:48:38Z`<br>archive.handoffs | `SUCCESS`<br>`2026-12-22T23:48:44Z` | CI `#51194842047`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51194842227`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51194842084`: PASS (2ok/0skip/2) | `7bace1c222`<br>git:`2026-12-22T23:50:05Z`<br>gh:`2026-12-23T00:22:21Z` | `archive` / `done` |
| 25 | #2055 | `DEV-FIX-CA4D8A172A95E354` | owner:`Claude` | `Antigravity2` / `Antigravity2`<br>(`antigravity_secondary`, indep=`True`) | `aab489d9ac`<br>(`aab489d9ac`) | `2026-12-22T22:35:11Z`<br>archive.handoffs | `SUCCESS`<br>`2026-12-22T22:35:13Z` | CI `#51181533863`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51181533879`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51181533948`: PASS (2ok/0skip/2) | `cc87276511`<br>git:`2026-12-22T22:35:43Z`<br>gh:`2026-12-22T23:04:39Z` | `archive` / `done` |
| 26 | #2051 | `ODP-SUPERVISOR-LOG-ARCHIVE-HANDOVER-261222-DEV` | owner:`Claude` | `Claude2` / `Claude2`<br>(`claude_lupin`, indep=`True`) | `6c5c030872`<br>(`6c5c030872`) | `2026-12-22T19:58:33Z`<br>archive.handoffs | `SUCCESS`<br>`2026-12-22T19:58:37Z` | CI `#51149507821`: PASS (14ok/8skip/22)<br>EMGI consumer repository boundary `#51149498702`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51149498656`: PASS (2ok/0skip/2) | `7700b749fe`<br>git:`2026-12-22T20:00:07Z`<br>gh:`2026-12-22T20:32:36Z` | `archive` / `done` |
| 27 | #2048 | `ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-5` | owner:`Claude2` | `Claude` / `Claude`<br>(`claude_main`, indep=`True`) | `1eab6aac2d`<br>(`1eab6aac2d`) | `2026-12-22T18:37:15Z`<br>archive.handoffs | `SUCCESS`<br>`2026-12-22T18:37:19Z` | CI `#51134176039`: PASS (14ok/8skip/22)<br>EMGI consumer repository boundary `#51134176018`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51134175955`: PASS (2ok/0skip/2) | `3fd26158f0`<br>git:`2026-12-22T18:38:46Z`<br>gh:`2026-12-22T19:04:25Z` | `archive` / `done` |
| 28 | #2041 | `ODP-FORECAST-TURNING-POINT-SEMANTICS-261221` | owner:`Claude2` | `Claude` / `Claude`<br>(`claude_main`, indep=`True`) | `1620aac8ee`<br>(`1620aac8ee`) | `2026-12-22T18:29:38Z`<br>archive.handoffs | `SUCCESS`<br>`2026-12-22T18:29:44Z` | CI `#51126198467`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51126198502`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51126198415`: PASS (2ok/0skip/2) | `41049830f9`<br>git:`2026-12-22T18:31:55Z`<br>gh:`2026-12-22T19:04:25Z` | `archive` / `done` |
| 29 | #2040 | `ODP-SERVICEOPS-EVENT-OUTCOME-BACKFILL-261221` | owner:`Claude` | `Claude2` / `Claude2`<br>(`claude_lupin`, indep=`True`) | `9e0e93661e`<br>(`9e0e93661e`) | `2026-12-22T17:53:43Z`<br>archive.handoffs | `SUCCESS`<br>`2026-12-22T17:53:47Z` | CI `#51121023544`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51121023596`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51121023541`: PASS (2ok/0skip/2) | `713d84b345`<br>git:`2026-12-22T17:54:33Z`<br>gh:`2026-12-22T18:26:45Z` | `archive` / `done` |
| 30 | #2031 | `ODP-NETWORK-FIND-AREAS-GEOCODER-WIRING-261221` | owner:`Claude`<br>src:`Antigravity`,`Claude2`,`Claude`<br>git:`Claude`,`Claude2`,`Antigravity` | `Antigravity2` / `Antigravity2`<br>(`antigravity_secondary`, indep=`True`) | `92a2ecf3d3`<br>(`92a2ecf3d3`) | `2026-12-22T17:16:40Z`<br>archive.handoffs | `SUCCESS`<br>`2026-12-22T17:16:48Z` | CI `#51111374969`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51111375088`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51111374793`: PASS (2ok/0skip/2) | `e30ea10f93`<br>git:`2026-12-22T17:18:31Z`<br>gh:`2026-12-22T17:59:13Z` | `archive` / `done` |
| 31 | #2039 | `ODP-FORECAST-ROOT-CAUSE-STAGE-C-261221` | owner:`Claude` | `Claude2` / `Claude2`<br>(`claude_lupin`, indep=`True`) | `ae925dff1e`<br>(`ae925dff1e`) | `2026-12-22T15:32:13Z`<br>archive.handoffs | `SUCCESS`<br>`2026-12-22T15:32:24Z` | CI `#51085535731`: PASS (26ok/1skip/27)<br>EMGI consumer repository boundary `#51085535541`: PASS (2ok/0skip/2)<br>Tooling scope review gate `#51085535613`: PASS (2ok/0skip/2) | `53ef0045db`<br>git:`2026-12-22T15:42:39Z`<br>gh:`2026-12-22T16:43:12Z` | `archive` / `done` |

### Full SHA Cross-Reference (Merge SHA / Parent 1 / Parent 2 / Approved Head)

| # | PR | Merge SHA | Parent 1 (`p1`) | Parent 2 / Approved Head (`p2`) | `actual_tree` | `merge_tree` | `mt_ok` / `cc_empty` / `files_match` |
| -: | -: | --- | --- | --- | --- | --- | --- |
| 1 | #2085 | `53021cfcafdf62d0d44e900fda140d84277643de` | `388f859a795a01aca6e30eaf1f62a17f1006c753` | `5e6a9b35cc8efe968047b1514f8e89abae4bddb1` | `ada1ac5c831c` | `ada1ac5c831c` | `True` / `True` / `True` |
| 2 | #2086 | `388f859a795a01aca6e30eaf1f62a17f1006c753` | `31c689082b46e0c7672c12d6680fb8fc0ae9ccbd` | `0c5b42eb1bfedd3f139b0222eb2a06ab4ae1523a` | `871e1064f24a` | `871e1064f24a` | `True` / `True` / `True` |
| 3 | #2077 | `31c689082b46e0c7672c12d6680fb8fc0ae9ccbd` | `53c45e941124edd366728e4136d8b7e8dbb67a6f` | `b8b38ffe669842828da5a7f85735c48268dcc1ec` | `618ad639e5e7` | `618ad639e5e7` | `True` / `True` / `True` |
| 4 | #2082 | `53c45e941124edd366728e4136d8b7e8dbb67a6f` | `9454f8e713e89e41642052d11625731658a9c3f0` | `7f35f2692424ef4fe6cc8c56040b768176419670` | `bdb5b0aacc82` | `bdb5b0aacc82` | `True` / `True` / `True` |
| 5 | #2079 | `9454f8e713e89e41642052d11625731658a9c3f0` | `a7d4814135cc71cc30d0009a6cad216f3eecfa3f` | `510ded034da5bfe8a9420167e904606d0eddca75` | `2b57cb551804` | `2b57cb551804` | `True` / `True` / `True` |
| 6 | #2069 | `a7d4814135cc71cc30d0009a6cad216f3eecfa3f` | `d54d45eb6e53d379c16b44dbe1a72396aac1314d` | `6fd8f625327e4eb92dc79d9deb7f4512d3dc7c1b` | `e16e104367fe` | `e16e104367fe` | `True` / `True` / `True` |
| 7 | #2080 | `d54d45eb6e53d379c16b44dbe1a72396aac1314d` | `372051b4a64353e24e3e5c3433594221f32affbc` | `c588eeccd316e932ea4af992874ff6fe4990b739` | `1f72301d78c6` | `1f72301d78c6` | `True` / `True` / `True` |
| 8 | #2072 | `372051b4a64353e24e3e5c3433594221f32affbc` | `84d5b7f90b8d42307dab7d987b24944d7ebd17b0` | `59b059d3dc44398869a185602a7ef8889f592aaf` | `cc6efc2efdf8` | `cc6efc2efdf8` | `True` / `True` / `True` |
| 9 | #2074 | `84d5b7f90b8d42307dab7d987b24944d7ebd17b0` | `a09826ad58b4afe3a8358c75fd2e1afcb35c3de6` | `9273e9a34dc331439be1b736a4da03f7fb16c72a` | `6418d0f6d278` | `6418d0f6d278` | `True` / `True` / `True` |
| 10 | #2078 | `a09826ad58b4afe3a8358c75fd2e1afcb35c3de6` | `595fca32f82133648e3527ec9ddd71f240e94c74` | `0ed687c9d67a3ca67927bb7533ca999a22c37601` | `837006deb27d` | `837006deb27d` | `True` / `True` / `True` |
| 11 | #2075 | `595fca32f82133648e3527ec9ddd71f240e94c74` | `f0c16f82413e626abea113ad37f8c611408bed0c` | `20fd955e1e2876b22fc6ea99694cc53d107ce3f9` | `60177788c363` | `60177788c363` | `True` / `True` / `True` |
| 12 | #2068 | `f0c16f82413e626abea113ad37f8c611408bed0c` | `b8e822e14944427bf0057ceb578d791955666f97` | `669586e2b222f63c887ee4ffe8e3e19b3dbbb9f9` | `0ffc95168215` | `0ffc95168215` | `True` / `True` / `True` |
| 13 | #2066 | `b8e822e14944427bf0057ceb578d791955666f97` | `bb90617e3f4cd98067b14c9b46a52ec55815af61` | `76486eb3fbdc917ef3256b37bbd68fbf968c2b43` | `f733952c4dc3` | `f733952c4dc3` | `True` / `True` / `True` |
| 14 | #2065 | `bb90617e3f4cd98067b14c9b46a52ec55815af61` | `a2eec582427701939110c5594342033979011fef` | `2152f29beb6e3caa4a691ac4218bd5b26dcc3fa6` | `1cb28d7e794a` | `1cb28d7e794a` | `True` / `True` / `True` |
| 15 | #2063 | `a2eec582427701939110c5594342033979011fef` | `7606ea9ed5f9b3ea9bd13e55069bbd8b1868a6bb` | `7f15ad7e4e7e7f151e937095080d44c6130ef314` | `018527bfa66c` | `018527bfa66c` | `True` / `True` / `True` |
| 16 | #2064 | `7606ea9ed5f9b3ea9bd13e55069bbd8b1868a6bb` | `7271e8974b8dfca76788befa58480614e5749f39` | `557883b66fdd855b2ba86d3d0a7223c0af067483` | `93372b42fa8f` | `93372b42fa8f` | `True` / `True` / `True` |
| 17 | #2061 | `7271e8974b8dfca76788befa58480614e5749f39` | `329e9c15589494fff828f7ee97cfaceb680352f5` | `8cc9d3b46429806bc8f90303087b5e220c0e06b8` | `cd1da5a2af0d` | `cd1da5a2af0d` | `True` / `True` / `True` |
| 18 | #2058 | `329e9c15589494fff828f7ee97cfaceb680352f5` | `6faf46c71a83cd8a8002eb402ff7bc5fd7a85fce` | `c83be0a02e1a724abadee77ffabaf3a54809a6ef` | `4d83629b77a7` | `4d83629b77a7` | `True` / `True` / `True` |
| 19 | #2052 | `6faf46c71a83cd8a8002eb402ff7bc5fd7a85fce` | `a163a0799db2a010ac45a8aae7a9ee35614d6564` | `72074d3befc55cb27c1c293f8956836288f1191e` | `a0b6613dc3d9` | `a0b6613dc3d9` | `True` / `True` / `True` |
| 20 | #2017 | `a163a0799db2a010ac45a8aae7a9ee35614d6564` | `0eaf3681ef0667ba4aab43e6c109b111ec31100d` | `c72775b15132facdcc639d6b2177fd957c9d19f4` | `a263848ec7b1` | `a263848ec7b1` | `True` / `True` / `True` |
| 21 | #2025 | `0eaf3681ef0667ba4aab43e6c109b111ec31100d` | `37bedcbe4249a3ee13c953fdbe4b748e9d31c22a` | `e72f8e9c1883715db848247284e8c0b2d6a96f2c` | `60a373f6bb15` | `60a373f6bb15` | `True` / `True` / `True` |
| 22 | #2053 | `37bedcbe4249a3ee13c953fdbe4b748e9d31c22a` | `d8c16438720378dd7f809d58ea50050aac6aada4` | `833e2af7333ad208c99a29a595d55eb1524448b5` | `d994384e3db2` | `d994384e3db2` | `True` / `True` / `True` |
| 23 | #2027 | `d8c16438720378dd7f809d58ea50050aac6aada4` | `7bace1c2220705f5f2f762710b543ed7348b4f54` | `8c98932df8ea562f1dd5a833343f80af0d3aa53f` | `19a64cb80faa` | `19a64cb80faa` | `True` / `True` / `True` |
| 24 | #2050 | `7bace1c2220705f5f2f762710b543ed7348b4f54` | `cc87276511c9203d29ac47a0029a8ea414ad80f3` | `6f59bf5ff36852de658378d4ff6be9940ff1c05e` | `2623f0ceb78e` | `2623f0ceb78e` | `True` / `True` / `True` |
| 25 | #2055 | `cc87276511c9203d29ac47a0029a8ea414ad80f3` | `7700b749fe22a8c6dd9d4b3664b5e7d139767b81` | `aab489d9ac831df3b65d88ab2143f926fc362580` | `a800344a2361` | `a800344a2361` | `True` / `True` / `True` |
| 26 | #2051 | `7700b749fe22a8c6dd9d4b3664b5e7d139767b81` | `3fd26158f0ce283a8df35ce363ad19abe352c884` | `6c5c030872f5180edbfdd9e138a696ca9f8babdf` | `48a719d99b0d` | `48a719d99b0d` | `True` / `True` / `True` |
| 27 | #2048 | `3fd26158f0ce283a8df35ce363ad19abe352c884` | `41049830f99bb60f3371663db4283f34385604f4` | `1eab6aac2d786b831c445c5f679805afef1354d8` | `7c2d80b3cce3` | `7c2d80b3cce3` | `True` / `True` / `True` |
| 28 | #2041 | `41049830f99bb60f3371663db4283f34385604f4` | `713d84b345c6f46566f9808a3c02f87669613413` | `1620aac8ee813f8dab483db5e3f9af1617296f2c` | `804ac280120c` | `804ac280120c` | `True` / `True` / `True` |
| 29 | #2040 | `713d84b345c6f46566f9808a3c02f87669613413` | `e30ea10f93945970a16be7a159a0516b503de292` | `9e0e93661e66bf9246e5952c9dcae62d6b67e828` | `b3a9060ef091` | `b3a9060ef091` | `True` / `True` / `True` |
| 30 | #2031 | `e30ea10f93945970a16be7a159a0516b503de292` | `53ef0045dbdfb86ecb64b0acfe8b597d6b892ccc` | `92a2ecf3d3a21890f4e1c8ae3bb3fa91c09f6df9` | `88ca21e5a38a` | `88ca21e5a38a` | `True` / `True` / `True` |
| 31 | #2039 | `53ef0045dbdfb86ecb64b0acfe8b597d6b892ccc` | `e4d8c52d165eab13688e57c76ccfda57d2b9dd8e` | `ae925dff1e9dce6c71fb53afa0be1f1c999dd30c` | `e42bfb4bf0f6` | `e42bfb4bf0f6` | `True` / `True` / `True` |

---

## 2. Supervisor-Runtime Impacting Merges & Merge-Tree Recomputation

Of the 31 first-parent merges, **5** touch `.orchestrator/`, **0** touch `scripts/ai_status.py`, **0** touch `scripts/orchestrator/*`, and **0** touch any other file under `scripts/`.

| # | PR | Task ID | Merge SHA | `p1` | `p2` (PR head) | `merge^{tree}` | `git merge-tree --write-tree p1 p2` | `diff-tree --cc` | Files (`p1..merge` == `merge-base..p2`) |
| -: | -: | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | #2085 | `DEV-FIX-F97E8BA18323B48C` | `53021cfcafdf62d0d44e900fda140d84277643de` | `388f859a79` | `5e6a9b35cc` | `ada1ac5c831c47a7e7263cc546af4f0a71d1d291` | `ada1ac5c831c47a7e7263cc546af4f0a71d1d291` (MATCH) | empty | `.orchestrator/test_worker_settlement_paths.py`<br>`.orchestrator/worker_lifecycle.py` |
| 2 | #2086 | `DEV-FIX-D26F5858E574F5A7` | `388f859a795a01aca6e30eaf1f62a17f1006c753` | `31c689082b` | `0c5b42eb1b` | `871e1064f24a48fc2a77b3fc39b57e678084021e` | `871e1064f24a48fc2a77b3fc39b57e678084021e` (MATCH) | empty | `.orchestrator/permission_broker.py`<br>`.orchestrator/test_provider_permissions.py` |
| 5 | #2079 | `DEV-FIX-9B12E42411A13C48` | `9454f8e713e89e41642052d11625731658a9c3f0` | `a7d4814135` | `510ded034d` | `2b57cb551804f1f259adb42a5787260d00b18684` | `2b57cb551804f1f259adb42a5787260d00b18684` (MATCH) | empty | `.orchestrator/test_adapter_fallback_policy.py`<br>`.orchestrator/test_worker_settlement_paths.py`<br>`.orchestrator/worker_lifecycle.py` |
| 7 | #2080 | `DEV-FIX-C3EE627E5E9D0A0C` | `d54d45eb6e53d379c16b44dbe1a72396aac1314d` | `372051b4a6` | `c588eeccd3` | `1f72301d78c6e422071b5c2d26b49a745c4d33b7` | `1f72301d78c6e422071b5c2d26b49a745c4d33b7` (MATCH) | empty | `.orchestrator/claude_permission_prompt_mcp.py`<br>`.orchestrator/test_permission_broker_status_root.py` |
| 10 | #2078 | `DEV-FIX-B6BADE7D67247963` | `a09826ad58b4afe3a8358c75fd2e1afcb35c3de6` | `595fca32f8` | `0ed687c9d6` | `837006deb27d92bc1e125f6f989c04d82e42d923` | `837006deb27d92bc1e125f6f989c04d82e42d923` (MATCH) | empty | `.orchestrator/adapters/claude_cli.py`<br>`.orchestrator/claude_permission_prompt_mcp.py`<br>`.orchestrator/test_adapter_fallback_policy.py`<br>`.orchestrator/test_permission_broker_status_root.py` |

### Non-Supervisor-Runtime Tooling / Workflow Changes (Informational)

These merges touch `delivery_toolchain/` or `.github/workflows/` rather than supervisor runtime code (`.orchestrator/`, `scripts/ai_status.py`, `scripts/orchestrator/`), and all passed merge-tree recomputation identically:

| PR | Task ID | Files | Merge-Tree Match |
| -: | --- | --- | --- |
| #2077 | `ODP-LEGACY-EXTERNAL-CUTOVER-RETIRE-261221` | `delivery_toolchain/e2e/check_live_e2e_gate.py`, `delivery_toolchain/e2e/seed_product_e2e_data.py` | `True` (cc empty: `True`, files match: `True`) |
| #2069 | `DEV-FIX-6D87A6B140C433A0` | `.github/workflows/deploy-dev.yml` | `True` (cc empty: `True`, files match: `True`) |
| #2065 | `ODP-LEGACY-EXTERNAL-CUTOVER-RETIRE-261221-DEV` | `delivery_toolchain/e2e/check_live_e2e_gate.py` | `True` (cc empty: `True`, files match: `True`) |
| #2025 | `ODP-EMGI-DATA-PLATFORM-TRANSPORT-261221` | `.github/workflows/deploy-dev.yml` | `True` (cc empty: `True`, files match: `True`) |
| #2048 | `ODP-P10-REMOTE-VISUAL-APPROVAL-001-DEV-5` | `delivery_toolchain/e2e/build_visual_approval_receipt.py` | `True` (cc empty: `True`, files match: `True`) |
| #2041 | `ODP-FORECAST-TURNING-POINT-SEMANTICS-261221` | `delivery_toolchain/governance/set_valued_requirements.json` | `True` (cc empty: `True`, files match: `True`) |
| #2039 | `ODP-FORECAST-ROOT-CAUSE-STAGE-C-261221` | `delivery_toolchain/governance/set_valued_requirements.json` | `True` (cc empty: `True`, files match: `True`) |

---

## 3. Root-Cause Breakdown of `independent approval outstanding`

### Category A: 真的沒有獨審（Truly Lacking Independent Approval） — **0 筆**

- None. All 31 merges carry a canonical approval by an independent account pool on the exact merged head SHA strictly before both merge commit timestamp and GitHub `mergedAt`.

### Category B: 有核准但卡片尚未結案，或紀錄已封存／格式差異而讀不到 — **31 筆受格式／狀態影響**

1. **3 筆仍停留在 active `review_approved`（尚未由 owner `Claude` 結案為 `done`）**
   - PR #2069 (`DEV-FIX-6D87A6B140C433A0`, owner `Claude`, approver `Antigravity2`, approved `6fd8f62532` @ `2026-12-24T05:21:35Z`)
   - PR #2078 (`DEV-FIX-B6BADE7D67247963`, **touches `.orchestrator/`**, owner `Claude`, approver `Claude2`, approved `0ed687c9d6` @ `2026-12-24T03:51:48Z`)
   - PR #2075 (`DEV-FIX-E41027A52C336538`, owner `Claude`, approver `Antigravity2`, approved `20fd955e1e` @ `2026-12-24T03:42:37Z`)
   - Note from active activity log: `Claude` provider dispatch pause expired at `2026-12-24T08:13:23Z` (log entry `2026-12-24T08:17:15Z`), so finalize workers had not yet closed these three merged cards to `done`.
2. **28 筆已結案封存至 `ai-task-archive/tasks/<TASK_ID>.json`（不再位於 active `ai-status.json`）**
   - Any check inspecting only active `ai-status.json` will not find these 28 tasks.
   - Among them, the **12 oldest** (PR #2017, #2025, #2053, #2027, #2050, #2055, #2051, #2048, #2041, #2040, #2031, #2039) have also rotated out of active `ai-activity-log.jsonl`, so no `review_approved` event appears in the active log; their approval timestamps are preserved in `ai-task-archive/tasks/<TASK_ID>.json` (`handoffs`) and corroborated by GitHub `task-review-gate`.
3. **31 筆 GitHub PR `reviews` 陣列皆為空 (`[]`)**
   - Pantheon uses a shared GitHub login (`ajoe734`) and records independent reviews on the canonical board plus the `task-review-gate` commit status context. Any rollout check querying GitHub PR `reviews` will report all 31 PRs as lacking independent approval.
4. **跨帳號池但同名系前綴（13 筆 `Claude`↔`Claude2` 含 PR #2078；2 筆含 `Antigravity`/`Antigravity6` 歷史提交由 `Antigravity2` 審查）**
   - Confirmed independent via `dispatch_policy.agent_account_pool_id`:
     - `Claude` (`claude_main`) ↔ `Claude2` (`claude_lupin`): PR #2078, #2068, #2066, #2065, #2063, #2061, #2052, #2053, #2051, #2048, #2041, #2040, #2039
     - `Antigravity`/`Antigravity6` (`antigravity_main`) vs `Antigravity2` (`antigravity_secondary`): PR #2027, #2031
   - A naive string-prefix check (e.g., stripping trailing digits) would falsely flag these 15 PRs as non-independent.

### Category C: 沒有任務紀錄的合併（Merges Without Task Records） — **0 筆**

- None. All 31 merge commits map 1:1 to a canonical task ID present in either `ai-status.json` (3) or `ai-task-archive/tasks/` (28).

---

## 4. Risk A Verification (`permission_broker.py classify` at `53021cfc`)

- **Isolation method:** Exported `.orchestrator` from `53021cfcafdf62d0d44e900fda140d84277643de` via `git archive` into a temporary directory and invoked `python3 <tmp>/.orchestrator/permission_broker.py classify <cmd>`. **Classify only; none of the tested commands were executed.**

### Verbatim Classify Output

```text
defer    | git push
defer    | git push origin
defer    | git push origin HEAD
defer    | git push origin dev
defer    | git push origin main
defer    | git push origin master
defer    | git push origin seed-dev-data-backfill
defer    | git push origin HEAD:seed-dev-data-backfill
allow    | git push origin task/EXAMPLE-1
allow    | git push origin fix/seed-dev-orders-reread-tooling-261224
allow    | git push origin 68185e665500f73c285f94aa2be16678f0302359:refs/heads/fix/seed-dev-orders-reread-tooling-261224
deny     | git push --force origin task/EXAMPLE-1
deny     | git push origin +HEAD:dev
defer    | gh pr merge 1
defer    | gh pr merge 12 --squash
defer    | gh pr merge 12 --auto --merge
deny     | gh pr merge 12 --delete-branch
deny     | gh pr merge 12 -d
defer    | echo ok && gh pr merge 12
defer    | rm -rf x
defer    | rm -rf build
defer    | rm -rf /tmp/some-dir
defer    | rm -fr ./dist
defer    | rm --recursive --force some_dir
deny     | rm -rf /
deny     | cd x && rm -rf /
defer    | gcloud run deploy api
allow    | gcloud run services list
```

### Verdict & Exact References

| Sub-case | Verdict | Evidence / Lines (`53021cfc`) |
| --- | --- | --- |
| `gh pr merge` (incl. chained `&&`), `-d`/`--delete-branch` | **FIXED** (`defer` / `deny`) | PR #2086 (`388f859a79`), `.orchestrator/permission_broker.py:612-646` |
| `rm -rf` on normal paths, `rm -rf /` (incl. chained `&&`) | **FIXED** (`defer` / `deny`) | PR #2086 (`388f859a79`), `.orchestrator/permission_broker.py:615-617` |
| Bare `git push`, `git push origin`, `HEAD`, protected branches (`dev`, `main`, `master`, `seed-dev-data-backfill`), `--force`/`+` | **FIXED** (`defer` / `deny`) | PR #2086 (`388f859a79`), `.orchestrator/permission_broker.py:170, 649-667` |
| `gcloud` mutating verbs vs read verbs | **FIXED** (`defer` / `allow`) | PR #2086 (`388f859a79`), `.orchestrator/permission_broker.py:625-635` |
| Any Bash request escalated to MCP approval tool | **FIXED** (never auto-allows) | PR #2080 (`d54d45eb6e`), `.orchestrator/claude_permission_prompt_mcp.py:119` (`if decision["decision"] == "allow" and tool_name != "Bash":`) |
| Explicit push to non-protected named branch (e.g. `fix/seed-dev-orders-reread-tooling-261224`) | **RESIDUAL CAVEAT (`allow`)** | `.orchestrator/permission_broker.py:72` (`^git push(\s\|$)`), `:170` (`PROTECTED_PUSH_BRANCHES`), `:649-667` (`_git_push_decision`), `:1252` (`_is_safe_git_push_command`) |

### Residual Risk A Minimal Reproduction & Suggested Scope

- **Minimal reproduction (classify only):**
  ```bash
  python3 .orchestrator/permission_broker.py classify 'git push origin 68185e665500f73c285f94aa2be16678f0302359:refs/heads/fix/seed-dev-orders-reread-tooling-261224'
  # Output: allow
  ```
- **Impact:** When Claude CLI escalates a Bash call to the MCP approval prompt, `claude_permission_prompt_mcp.py:119` still creates a pending approval regardless of `classify` returning `allow`. However, any caller relying directly on `permission_broker.py` or a local `Bash(*)` allow rule without MCP escalation would allow pushing `fix/seed-dev-orders-reread-tooling-261224` without deferral.
- **Suggested narrow follow-up scope (for Supervisor decision, not modified here):** In `.orchestrator/permission_broker.py` (`_git_push_decision`, lines 649-667), if broker-level approval gating is desired for `fix/*` or non-`task/*` branches, defer targets outside `task/` (while keeping `task/*` and `./delivery_toolchain/git/task_finalize.sh` unchanged).

---

## 5. Risk B Verification (`worker_lifecycle.py` at `53021cfc`)

- **Isolation method:** Exported `.orchestrator`, `scripts`, and `delivery_toolchain` from `53021cfcafdf62d0d44e900fda140d84277643de` via `git archive` into a temporary directory with an isolated board (`ai-status.json`, `approval-state.json`, `event-queue.jsonl`, `ai-activity-log.jsonl`) using `config.example.json` keys and real fake subprocesses (`subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])`, terminated and waited on in `finally`). No live services or queues were touched.

### Verbatim Output

```text
S1 (live MCP wait + allow): proc_alive=True status=running pid==orig(True) queue=started resume_calls=0 term_calls=0 last_approval_id=None
S2a (live deferred_tool_use + allow, BEFORE exit): proc_alive=True status=waiting_approval pid==orig(True) queue=manual_pending resume_calls=0 term_calls=0 last_approval_id=None
S2b (deferred_tool_use + allow, AFTER exit): proc_alive=False status=running pid=777777 queue=manual_pending resume_calls=1 term_calls=0 last_approval_id=appr-audit-1
S3a (live wrapper w/ failed runner + allow, BEFORE exit): proc_alive=True status=waiting_approval pid==orig(True) resume_calls=0 term_calls=1 last_approval_id=None
S3b (failed runner + allow, AFTER exit): proc_alive=False status=running pid=777777 resume_calls=1 term_calls=0 last_approval_id=appr-audit-1
S4 (live MCP wait + deny): proc_alive=True status=running pid==orig(True) queue=started resume_calls=0 term_calls=0 last_approval_id=appr-audit-1
S5a (live deferred_tool_use + deny, BEFORE exit): proc_alive=True status=waiting_approval pid==orig(True) queue=manual_pending resume_calls=0 term_calls=0
S5b (deferred_tool_use + deny, AFTER exit): proc_alive=False status=failed pid==orig(True) queue=failed resume_calls=0 term_calls=0
```

### Verdict & Exact References

- **Status: FIXED** by **PR #2079** (`9454f8e713`) and **PR #2085** (`53021cfcaf`).
- Verified code paths in `.orchestrator/worker_lifecycle.py`:
  - `_approval_is_unused` (`lines 92-99`): keeps an unused `allow` open while the live worker continues.
  - Live worker re-parking when runner fails with an unused approval (`lines 1189-1197` context inside `decided and not alive`).
  - `poll_workers` approval resolution (`lines 1610-1699`):
    - `lines 1613-1619`: waits while `process_alive and (not alive or worker.get("deferred_tool_use"))` — neither resumes nor marks `failed` before the original process exits (confirmed by **S2a**, **S3a**, **S5a**).
    - `lines 1620-1636`: when `alive` (MCP wait, `deferred_tool_use=None`), returns worker to `running` without calling `resume_claude_worker()` and without marking `failed` on `deny` (confirmed by **S1**, **S4**).
    - `lines 1661-1682`: calls `resume_claude_worker()` exactly once only after exit (confirmed by **S2b**, **S3b**).
    - `lines 1683-1699`: marks worker `failed` on `deny` only when `not alive` (confirmed by **S5b**).
  - Park exit transition (`lines 1726-1748`): returns live parked worker to `running` when no pending approval remains.
- **Out-of-scope follow-up (not modified):** `.orchestrator/worker_failure_policy.py:4361-4363` (`resume_claude_worker` omits `--permission-prompt-tool`) belongs to PR #1950 and was **not** touched.

---

## 6. Rollout Recommendation & Reviewer (`Claude2`) Verification Checklist

### Recommendation to Supervisor

1. **Approval completeness:** `e4d8c52d..53021cfc` has **0** unapproved commits and **0** merge-tree anomalies (all 31/31 match, including all 5 `.orchestrator/` PRs #2078, #2079, #2080, #2085, #2086). Optionally wait for/trigger owner `Claude` finalize closeout on the 3 active `review_approved` cards (#2069, #2078, #2075) so active-board checks are clean.
2. **Risk B:** **FIXED** — safe to roll out.
3. **Risk A:** **FIXED** for `gh pr merge`, `rm -rf`, bare/HEAD/protected `git push`, `gcloud` mutations, and MCP-escalated Bash. Before resuming `ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224` to push `68185e665500f73c285f94aa2be16678f0302359` to `fix/seed-dev-orders-reread-tooling-261224`, Supervisor should confirm whether relying on MCP escalation (`claude_permission_prompt_mcp.py:119`) is sufficient or request a narrow follow-up PR deferring non-`task/*` push targets in `permission_broker.py:_git_push_decision`.
4. **PR #1950 tracking:** Keep tracking `.orchestrator/worker_failure_policy.py:4361-4363` for resumed sessions carrying `--permission-prompt-tool`.
5. **Original card unchanged:** `ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224` retains its existing push, test, and dev-write approval conditions. This audit did **not** push `68185e665500f73c285f94aa2be16678f0302359` or alter any live service/queue/config.

### Quick Spot-Check Commands for Reviewer (`Claude2`)

```bash
# 1. Verify exact first-parent commit count (expect 31)
git log --first-parent --oneline e4d8c52d165eab13688e57c76ccfda57d2b9dd8e..53021cfcafdf62d0d44e900fda140d84277643de | wc -l

# 2. Spot-check canonical records & merge trees
"$PANTHEON_STATUS_ROOT/scripts/ai-status.sh" show DEV-FIX-B6BADE7D67247963
"$PANTHEON_STATUS_ROOT/scripts/ai-status.sh" show DEV-FIX-F97E8BA18323B48C
git merge-tree --write-tree 388f859a795a01aca6e30eaf1f62a17f1006c753 5e6a9b35cc8efe968047b1514f8e89abae4bddb1
git rev-parse 53021cfcafdf62d0d44e900fda140d84277643de^{tree}

# 3. Spot-check Risk A classify on isolated 53021cfc copy (no command executed)
TMP=$(mktemp -d) && git archive 53021cfcafdf62d0d44e900fda140d84277643de .orchestrator | tar -x -C "$TMP"
for cmd in "git push" "git push origin dev" "git push origin fix/seed-dev-orders-reread-tooling-261224" "gh pr merge 1" "rm -rf build"; do
  printf "%-8s | %s\n" "$(python3 "$TMP/.orchestrator/permission_broker.py" classify "$cmd")" "$cmd"
done && rm -rf "$TMP"
```

---

## 7. 補充稽核：`53021cfc` 之後的合併（2026-12-24）

> 由 `ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224-DEV-2`（`Claude2`）補充，第 1 至 6 節未改動。本節只列事實，不是核准，也不是換版決定。
>
> **利害揭露：** 本節兩筆合併的核准者都是 `Claude2`，與本節作者相同。請本節的獨立審查者直接對照來源紀錄。

| 項目 | 值 |
|---|---|
| 起點（不含） | `53021cfcafdf62d0d44e900fda140d84277643de` |
| **稽核終點（含）** | `f3e01ded11dd3e1b417887702b25703c83fa9fb4`（開工時的 `origin/dev`） |
| first-parent 提交數 | 2，全部是 PR 合併，沒有直接提交 |

### 合併清單

| 項目 | PR #2088 | PR #2090 |
|---|---|---|
| 任務 | `ODP-INTAKE-SOURCE-FRESHNESS-POLICY-261224` | `ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224-DEV` |
| 候選 SHA（送審、核准與 PR head 相同） | `8defca4ac1c4a9f0422c2408d8f3fc461b4ffa2b` | `838191b06383737a1a5c7e4a0d2092b18d6154d4` |
| 合併 SHA | `38fabf44c96e6f8f27d14b5bf8d8eb919d0c76b9` | `f3e01ded11dd3e1b417887702b25703c83fa9fb4` |
| 第一父提交 | `53021cfcafdf62d0d44e900fda140d84277643de` | `38fabf44c96e6f8f27d14b5bf8d8eb919d0c76b9` |
| 作者（提交的 `LLM-Agent`） | `Claude`（`82e9b62799`）、`Antigravity2`（`8defca4ac1`） | `Antigravity2` |
| 核准者 | `Claude2` | `Claude2` |
| 核准時間（看板 `review_approved`） | 2026-12-24T08:44:28Z | 2026-12-24T08:57:54Z |
| 合併時間（git／GitHub `mergedAt`） | 08:47:03Z／09:22:13Z | 09:02:33Z／10:01:48Z |
| 同 SHA 的 CI | `51543149551`：26 成功、1 略過 | `51548202546`：14 成功、8 略過 |
| 其他檢查 | `51543149523`、`51543149507` 成功 | `51548202479`、`51548202642` 成功 |
| 重算合併樹 | 與實際相同（`4f402d6875ef`） | 與實際相同（`38151259bf89`） |
| 變更範圍 | 11 個檔案，含資料庫 migration `000042`／`0036`；未動 `.orchestrator/`、`scripts/` | 只新增本報告 |
| 看板狀態 | 已封存，`done` | 已封存，`done` |

- 帳號池依現行設定為 `Claude`=`claude_main`、`Claude2`=`claude_lupin`、`Antigravity2`=`antigravity_secondary`，兩筆的核准者都與作者不同池。
- 兩筆的核准都早於合併。`task-review-gate` 都有「Approved by assigned reviewer Claude2」紀錄；較早的自動檢查 success 不算獨審。

### 查不到或尚未結案

- 兩筆 PR 的 GitHub `reviews` 都是空的，且作者與合併者都是共用帳號 `ajoe734`。GitHub 本身無法證明誰審查，核准者身分只能依看板紀錄。
- 第 3 節列出的 3 筆 `review_approved` 在本次查核時仍未結案：`DEV-FIX-6D87A6B140C433A0`（#2069）、`DEV-FIX-B6BADE7D67247963`（#2078）、`DEV-FIX-E41027A52C336538`（#2075）。
- 稽核終點之後的合併不在本節範圍。

### 重查指令

```bash
git log --first-parent --format='%H %P %s' 53021cfcafdf62d0d44e900fda140d84277643de..f3e01ded11dd3e1b417887702b25703c83fa9fb4
git merge-tree --write-tree 53021cfcafdf62d0d44e900fda140d84277643de 8defca4ac1c4a9f0422c2408d8f3fc461b4ffa2b
git rev-parse '38fabf44c96e6f8f27d14b5bf8d8eb919d0c76b9^{tree}'
git merge-tree --write-tree 38fabf44c96e6f8f27d14b5bf8d8eb919d0c76b9 838191b06383737a1a5c7e4a0d2092b18d6154d4
git rev-parse 'f3e01ded11dd3e1b417887702b25703c83fa9fb4^{tree}'
gh pr view 2088 --json headRefOid,mergeCommit,mergedAt,reviews
gh pr view 2090 --json headRefOid,mergeCommit,mergedAt,reviews
```

---

## 8. 換版目標 `878025ee` 的核准稽核（2026-12-24）

> 由 `ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224-DEV-3`（`Claude2`）補充，第 1 至 7 節未改動。原卡與接回位置是 `ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224`。本節只列查證結果，不是核准，也不是換版決定。
>
> **利害揭露：** 6 筆合併全都有 `Claude2`（本節作者）與 `Antigravity2`（本節審查者）參與，不是作者就是核准者。兩者帳號池不同，但都不是局外人，請直接對照來源紀錄。

### 8.1 結論

| 分類 | `53021cfc..878025ee`（6 筆） | 連同第 1 節，自現役 runtime `e4d8c52d` 起（37 筆） |
|---|---|---|
| 確實缺審 | 0 | 0 |
| 有核准，但原生查詢 `show` 讀不到 | 0 | 0 |
| 核准齊全（核准 head 等於合併的第二父提交，且核准者與作者不同帳號池） | 6 | 37 |

- **沒有需要補審的 PR**，所以不列補審候選與審查者。
- **`independent approval outstanding` 的來源仍未知。** 能確認的是，同一個 `show` 指令對未結案卡與已封存卡回傳不同結構（8.4）。只讀固定欄位的程式會漏掉其中一類，但沒有證據顯示換版服務就是這樣讀。
- #2069、#2078、#2075 的核准都讀得到。未結案是因為作者 `Claude` 收尾時用量額度已滿，不是缺審（8.5）。

### 8.2 合併清單

起點（不含）`53021cfcafdf62d0d44e900fda140d84277643de`，終點（含）`878025eebf0b3a44658dc5268f4a1dd66bdbf976`。first-parent 提交 6 筆，其中合併 6 筆，**直接提交 0 筆**。派工時已知 4 筆，git 另外列出 #2088 與 #2090。這兩筆已見於第 7 節，本節重新查證。

依合併先後排列，時間皆為 2026-12-24 UTC：

| PR | 任務 | 作者 | 核准者 | 核准時間 | 合併時間（git／GitHub） | 看板 |
|---|---|---|---|---|---|---|
| #2088 | `ODP-INTAKE-SOURCE-FRESHNESS-POLICY-261224` | `Claude`、`Antigravity2` | `Claude2` | 08:44:28 | 08:47:03／09:22:13 | 封存 `done` |
| #2090 | `ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224-DEV` | `Antigravity2` | `Claude2` | 08:57:54 | 09:02:33／10:01:48 | 封存 `done` |
| #2083 | `ODP-INTAKE-MIGRATION-CUTOVER-RETIRE-261221-DEV-2` | `Claude2` | `Antigravity2` | 09:22:30 | 09:27:02／10:35:07 | 封存 `done` |
| #2093 | `DEV-FIX-0644FCCCEBEFDAFD` | `Claude2` | `Antigravity2` | 09:29:21 | 09:30:32／10:35:07 | 封存 `done` |
| #2089 | `DEV-FIX-D9F306936C7DEBE8` | `Claude2` | `Antigravity2` | 09:01:17 | 09:34:57／10:35:07 | 封存 `done` |
| #2096 | `ODP-DEV-ORDER-RUN-REREAD-TOOLING-261224-DEV-2` | `Claude2` | `Antigravity2` | 10:40:14 | 10:40:38／10:53:56 | 封存 `done` |

- 核准者就是看板指派的審查者。6 筆都是先核准後合併。
- 帳號池：`Claude`=`claude_main`、`Claude2`=`claude_lupin`、`Antigravity2`=`antigravity_secondary`。以現行設定執行 `dispatch_policy.review_is_independent`，每位作者對核准者的結果都是 `True`。
- 作者取自 `review_submission.source_authors`，並與提交的 `LLM-Agent` 相符。
- #2083 曾在 08:18:13 退回舊 head `095042c970`。核准的是修正後重新送審的 `94f7f46bc3`。
- GitHub `reviews` 全為空，作者與合併者都是共用帳號 `ajoe734`，所以 GitHub 帳號無法證明審查者身分。

來源：`ai-status.sh show <任務>`、活動紀錄的 `review_approved` 事件（與封存 `handoffs` 時間一致）、`gh pr view`、GitHub Actions 與 commit status API。

### 8.3 核准 head、CI 與合併樹

核准 head、送審 head、PR head 與合併的第二父提交，6 筆都是同一個 SHA。

| PR | 核准 head | 同 SHA 的 CI（成功／略過） | 審查者的 `task-review-gate` |
|---|---|---|---|
| #2088 | `8defca4ac1c4a9f0422c2408d8f3fc461b4ffa2b` | `51543149551`（26／1） | 08:44:38 |
| #2090 | `838191b06383737a1a5c7e4a0d2092b18d6154d4` | `51548202546`（14／8） | 08:57:59 |
| #2083 | `94f7f46bc32ecd61a636061c82ce378b2997f862` | `51546177345`（26／1） | 09:22:39 |
| #2093 | `7627a8d0e1dae0d0e25a6c68ca7e5f6bb16b894c` | `51551677835`（14／8） | 09:29:23 |
| #2089 | `bb98250d2d107882e7809dd611dbc7112f8c84ae` | `51544894030`（26／1） | 09:01:21 |
| #2096 | `e200d25a9606e493e5b5fda812808a4382fef566` | `51564084443`（14／8） | 10:40:18 |

- 6 筆 CI 都在核准前完成，沒有失敗的工作。略過 8 項的 3 筆沒有執行 product 測試；略過 1 項的是自動發版請求。
- 同一 head 的 `EMGI consumer repository boundary` 與 `Tooling scope review gate` 也都成功，#2083 另有 `Assisted Listing Intake Design Contract Gate` 成功。這些都不算獨審。
- 自動檢查也會把 `task-review-gate` 設為 success。上表只採計說明為「Approved by assigned reviewer …」的紀錄。

| PR | 合併 SHA | 第一父提交 | 實際 tree（與重算結果相同） | 檔案數 |
|---|---|---|---|---|
| #2088 | `38fabf44c96e6f8f27d14b5bf8d8eb919d0c76b9` | `53021cfcafdf62d0d44e900fda140d84277643de` | `4f402d6875ef09c3baeb07acc192db8bd4375242` | 11 |
| #2090 | `f3e01ded11dd3e1b417887702b25703c83fa9fb4` | `38fabf44c96e6f8f27d14b5bf8d8eb919d0c76b9` | `38151259bf894197bb483a4b9eb88f8c4dee2c22` | 1 |
| #2083 | `479f5658a351c302e2bc84b465647c1d9e6d2bcc` | `f3e01ded11dd3e1b417887702b25703c83fa9fb4` | `fb54a31b4936b399886d492d694379b6f9da7f84` | 3 |
| #2093 | `30aa0a00d967ccc3b51d041ea2f6d0c31e231088` | `479f5658a351c302e2bc84b465647c1d9e6d2bcc` | `da93f2354a1daeae58f90bddcdf6e24b1910985d` | 1 |
| #2089 | `d7cb88007378984af93bbe26c6bf5c22ff940340` | `30aa0a00d967ccc3b51d041ea2f6d0c31e231088` | `bd2268d18dbdf3afab30b831cc2ce33a4ba92d92` | 2 |
| #2096 | `878025eebf0b3a44658dc5268f4a1dd66bdbf976` | `d7cb88007378984af93bbe26c6bf5c22ff940340` | `2b7717cffb9e1232d52dd747cfe70b8b7e949d91` | 4 |

- `git merge-tree --write-tree <第一父提交> <核准 head>` 的結果 6 筆都與實際 tree 相同，**沒有差異檔案**。`git diff-tree --cc` 皆為空，合併帶入的檔案清單也與 PR 自身差異相同。
- 6 筆中只有 #2093 動到 `.orchestrator/`，且只改測試檔 `test_worker_settlement_paths.py`。`scripts/` 沒有變更。

### 8.4 原生查詢讀得到什麼

對 37 筆逐一執行 `ai-status.sh show <任務>`，全部 exit 0，也都讀得到核准者及與合併相符的核准 head。但欄位位置有兩種：

| 卡片狀態 | 筆數 | 核准 head 的位置 | 核准時間 |
|---|---|---|---|
| 已封存 | 34（含本節 6 筆） | `.snapshot.task.approved_head` | `.snapshot.handoffs` |
| 未結案 | 3 | `.task.approved_head` | `show` 不輸出，要看 `ai-status.json` 的 `handoffs` 或活動紀錄 |

第一個差異在頂層欄位：已封存卡沒有 `task`，只有 `snapshot`。

```text
$ ai-status.sh show ODP-INTAKE-SOURCE-FRESHNESS-POLICY-261224 | jq -c '{source, a: .task.approved_head, b: .snapshot.task.approved_head}'
{"source":"archive","a":null,"b":"8defca4ac1c4a9f0422c2408d8f3fc461b4ffa2b"}
$ ai-status.sh show DEV-FIX-6D87A6B140C433A0 | jq -c '{source, a: .task.approved_head, b: .snapshot.task.approved_head}'
{"source":"active","a":"6fd8f625327e4eb92dc79d9deb7f4512d3dc7c1b","b":null}
```

依讀取方式推得的漏讀範圍（37 筆）：

| 讀取方式 | 會漏掉 |
|---|---|
| 只讀 `.task.approved_head`，或只看 `ai-status.json` 的現有任務 | 34 筆已封存，含本節全部 6 筆 |
| 只讀 `.snapshot.task`，或只接受 `done`／已封存 | 3 筆未結案 |
| 只看 GitHub PR `reviews` | 37 筆 |

### 8.5 三筆未結案卡

| PR | 任務 | 核准者與時間 | 核准 head（等於合併的第二父提交） | 合併 SHA | 同 SHA 的 CI |
|---|---|---|---|---|---|
| #2069 | `DEV-FIX-6D87A6B140C433A0` | `Antigravity2` 05:21:35 | `6fd8f625327e4eb92dc79d9deb7f4512d3dc7c1b` | `a7d4814135cc71cc30d0009a6cad216f3eecfa3f` | `51488800683`（26／1） |
| #2078 | `DEV-FIX-B6BADE7D67247963` | `Claude2` 03:51:48 | `0ed687c9d67a3ca67927bb7533ca999a22c37601` | `a09826ad58b4afe3a8358c75fd2e1afcb35c3de6` | `51501966260`（14／8） |
| #2075 | `DEV-FIX-E41027A52C336538` | `Antigravity2` 03:42:37 | `20fd955e1e2876b22fc6ea99694cc53d107ce3f9` | `595fca32f82133648e3527ec9ddd71f240e94c74` | `51495842035`（26／1） |

- **核准讀得到。** 三筆的 `.task.approved_head`、`.task.last_approved_by` 都有值，作者都是 `Claude`，與核准者不同池。重算合併樹也都與實際相同。
- **未結案原因。** 三筆合併後都派過收尾，但 worker 都失敗，原文為 `You've hit your weekly limit · resets Dec 28, 12pm (UTC)`：#2075 於 05:01:26、#2069 於 06:08:19、#2078 於 07:13:23。暫停到期後派工雖恢復，查詢時三筆仍是 `review_approved`。
- **會不會讓讀取方漏掉核准。** 讀 `.task.approved_head` 不會。只接受 `done` 或封存紀錄才會。
- **#2069 另有外部驗收。** 看板 10:39 的備註寫明，尚無成功的自動 Dev 發版可作為該卡的驗收，所以額度恢復後也未必能立即結案。

### 8.6 查證限制

- `independent approval outstanding` 不在 `878025ee` 的程式中，只出現在本報告。版本庫內的 `scripts/orchestrator/rollout_supervisor_runtime.py` 也沒有核准檢查。
- 找不到發出這句訊息的程式或原始輸出，因此**無法確認它檢查哪個範圍、讀哪個欄位、指哪一筆**。
- 要定位來源，需要換版服務提供被判定缺審的 PR 或 commit，以及它的查詢指令與回應。
- 第 1 節的 31 筆，本次只重跑原生查詢，核對核准 head、核准者與負責人。除 8.5 的三筆外，其 CI、合併樹與歷史作者沿用第 1 節的結果。
- 本節沒有重審各 PR 的程式內容，只查核准紀錄、CI 與合併內容。
- 看板與活動紀錄會繼續變動，以上是 2026-12-24 11:11 至 11:18 UTC 之間的讀數。稽核終點固定為 `878025ee`，之後的合併不在範圍內。
- 全程唯讀，沒有補簽、改封存或請求換版。`68185e665500f73c285f94aa2be16678f0302359` 未推送也未修改，遠端查無 `fix/seed-dev-orders-reread-tooling-261224`。

### 8.7 重查指令

```bash
A=53021cfcafdf62d0d44e900fda140d84277643de; B=878025eebf0b3a44658dc5268f4a1dd66bdbf976
git rev-list --first-parent --count $A..$B            # 6
git rev-list --first-parent --merges --count $A..$B   # 6
git log --first-parent --merges --format='%H %P %s' $A..$B

# 逐筆重算合併樹，兩欄應相同
for m in $(git rev-list --first-parent $A..$B); do
  echo "$m $(git merge-tree --write-tree $m^1 $m^2) $(git rev-parse $m^{tree})"
done

# 核准紀錄：同時支援未結案與已封存
"$PANTHEON_STATUS_ROOT/scripts/ai-status.sh" show DEV-FIX-0644FCCCEBEFDAFD \
  | jq '(.task // .snapshot.task) | {id, status, owner, reviewer, approved_head, last_approved_by}'

gh api "repos/alfloop-dev/odayplus/commits/7627a8d0e1dae0d0e25a6c68ca7e5f6bb16b894c/statuses" \
  -q '.[] | [.context, .state, .created_at, .description] | @tsv'
```
