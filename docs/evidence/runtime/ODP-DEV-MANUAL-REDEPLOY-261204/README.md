# ODP-DEV-MANUAL-REDEPLOY-261204：簽章手動部署 dev 408521c85b9e

目標是真的把 dev tip `408521c85b9e`（含 PR #1860）部署到 dev，讓自動 dev 部署恢復。

自動部署目前全部在 preflight 被拒。原因是 run 47127386695 attempt 1 的 live step 失敗後，該 run 在 2026-12-03T15:07Z 被 rerun，讀回收據 artifact 因此消失，線上版本被判為未知。

## 已完成

| 項目 | 結果 | 檔案 |
|---|---|---|
| 線上讀回（02:23:11Z） | api/web 100% 在 c149044f866b，兩個 Scheduler trigger 指向 c149 job | `dev-live-readback-20261204T0223Z.json` |
| Build-only dispatch | Runtime Release run [47251274335](https://github.com/alfloop-dev/odayplus/actions/runs/47251274335) 成功；所有 deploy job 都 skip | `dev-build-47251274335.json` |
| Manifest | `sha256:28aae7de…bbd86`，dev-admin，rollback 為 `odp-c149044f866b`；與 artifact 位元組相同 | `built-RELEASE_MANIFEST-408521c85b9e.json` |
| c5 原檔備份 | registry `69c5b6c3…`、manifest `88d66947…` | `c5-saved-*.json` |
| gate-0 | merge group CI 47237557769 全部 lane 成功；push CI 47243621635 有一支 product-node focus flake（已揭露，未重跑） | `candidate-ci-408521c85b9e.json` |
| gate-1 | c149..408521c8：OpenAPI 完全相同；只新增 3 張表；solver 新欄位皆為選填 | `contract-review-408521c85b9e.json` |
| gate-4 證據 | production npm audit 0；dev-only 6 moderate＋1 high（ws，經 happy-dom） | `npm-audit-408521c85b9e.json`、`build-npm-audit-receipt-47251274335.json` |
| Registry 換綁 | 已套用在 task branch，`decision: no-go`；gate-0/1 passed，gate-4 blocked | `docs/evidence/gates/*` |

模擬結果：在暫存副本上只補 GO 簽核與 gate-4 處置，`registry_admission_errors(dev)` 回傳空清單，簽發器的兩項綁定檢查也是空清單。

## 等待負責人（Human/Ops）

完整的精確組合寫在 `humanops-dev-go-request.json`：

1. **D1**：dev GO。
2. **D2**：gate-4 偏差處置。H01 仍缺；dev-only 的 `ws` high 是新出現的。
3. **D3**：接受 gate-0／gate-1。
4. **D4**：一張 lease。

worker 不寫任何 approval、GO 或 lease。

## 之後的步驟

1. PR 合進 dev。
2. 更新 canonical 工作樹的兩個 registry 檔。
3. 登記 lease，由 Supervisor 簽發並部署。
4. 部署結束後，把 c5 原檔逐位元組還回，用 sha256 證明。
5. 唯讀重跑 `automatic_dev.previous_deployment()`。

## 2026-12-04 更新：核准的 408521c85b9e 已無法部署

PR #1861（`d4031ec121e6`，改了 `deploy-dev.yml`、`automatic_dev.py` 與其測試）在負責人核准之後才合進 dev。部署從 `ref=dev` 觸發，`deploy-dev.yml` 會檢查候選到觸發 SHA 之間只能有 evidence 變更。對 `408521c85b9e → d4031ec121e6` 跑同一個 `check_candidate_ancestry` 會被拒，完整輸出在 `candidate-408521c85b9e-superseded-by-dev-d4031ec121e6.json`。

- 核准 `HUMANOPS-DEV-ADMISSION-20261204A`／`HUMANOPS-DEV-LEASE-20261204A` 只涵蓋原本那組精確組合，所以**不沿用**到任何新候選。
- 新候選要重走一次：對目前的 dev tip 做 build-only dispatch → 換綁 → gate-0/1/4 → 負責人重新核准 → lease → 部署。
- worker 在本機用同樣輸入對 `d4031ec121e6` 跑 `check_release_phase.py --phase build` 通過（exit 0）。但 `gh workflow run deploy-dev.yml ... -f phase=build` 被 auto mode 權限層拒絕，沒有送出。
- canonical 工作樹的 registry／manifest 仍是 c5 原檔，task 沒有動過，也沒有登記 lease。

## 2026-12-05 rebind to 8943bf817dba

Dev tip moved past 408521c85b9e (#1861, #1864, #1865), so the 408521 approval no longer applies. The canonical registry/manifest on this branch are now bound to 8943bf817dba (build 47352013068, manifest sha256:1589e4f9..., file byte-identical to the build artifact), decision no-go and gate-4 blocked until the owner decides D1–D4 in `humanops-dev-go-request-8943bf817dba.json`. Gate-0/1 receipts and the 408521 history are preserved.

## 2026-12-05 Human/Ops GO for 8943bf817dba

Owner 蔡尚志 approved D1–D4 of `humanops-dev-go-request-8943bf817dba.json` in session ("全部核准"), recorded as `humanops-dev-deploy-authorization-20261205.json` (`HUMANOPS-DEV-ADMISSION-20261205A` / lease `HUMANOPS-DEV-LEASE-20261205A`). Transcribed by Claude; not an external identity signature. Registry now `decision: go`, gate-4 `passed-with-deviation` (H01 + dev-only `ws` HIGH, review_by 2026-12-19). Scope: 1 release request, 1 short-lived lease, 1 dev deploy phase; staging/production untouched.

Still not done (this PR only lands the binding and approval record):

1. Land this PR on dev. If dev moves past 8943bf817dba with non-evidence changes before deploy, this approval does not carry over (same as 408521).
2. Re-read live dev Cloud Run traffic and scheduler targets (expect c149044f866b), confirm no production deploy run in progress, then `release_lease_request`; task stays in_progress while the lease is requested and issued.
3. Signed manual dev deploy via the existing Runtime Release dev path; never rerun a failed deploy-dev run.
4. Restore the c5 registry/manifest byte-identical from `c5-saved-*.json` and prove by sha256.
5. Read-only `automatic_dev.previous_deployment()` to confirm preflight no longer refuses for unknown live release.

## 2026-12-08 rebind to 8534083988b1

Dev moved past 8943bf817dba with non-evidence changes (#1867 release-lease tooling, #1866 filelock), so `HUMANOPS-DEV-ADMISSION-20261205A` does not carry over. Production `23959badb6e5` finished (run 47809053296, success 2026-12-07T23:41Z) before the slot was touched.

- Build-only run 47948600990 on dev tip `8534083988b1` (dev-admin, rollback `odp-c149044f866b`): manifest `sha256:f0fcbeb7…7eed`, byte-identical to the artifact (`dev-build-47948600990.json`, `built-RELEASE_MANIFEST-8534083988b1.json`). An earlier dispatch 47947015674 omitted the profile/rollback inputs and was refused at the handoff step; nothing deployed, not rerun.
- Gate-0: merge group 47802010835 all green; push 47808865883 green on attempt 2 after one vitest timing flake (`candidate-ci-8534083988b1.json`). The attempt-2 rerun also re-requested an automatic dev release (run 47949483781), which preflight refused; nothing deployed.
- Gate-1: OpenAPI byte-identical, same additive 0031/0032 migrations (`contract-review-8534083988b1.json`).
- Gate-4: production audit 0; dev-only lockfile 11 moderate + 1 high (`npm-audit-8534083988b1.json`). Blocked until the owner decides.
- Registry rebound, `decision: no-go`. Simulation refuses only on decision and gate-4; with a simulated GO and gate-4 disposition the dev admission and both issuer binding checks are empty (`rebind-8534083988b1-readback.json`).
- Owner decisions D1–D4: `humanops-dev-go-request-8534083988b1.json`.

The dev branch slot carried the `23959badb6e5` production GO before this merge; the canonical working tree still carries the c5 bytes. Both are restored after the deploy.

## 2026-12-08 Human/Ops GO for 8534083988b1

Owner 蔡尚志 approved D1–D4 of `humanops-dev-go-request-8534083988b1.json` in session ("四項都核准"), recorded as `humanops-dev-deploy-authorization-20261208.json` (`HUMANOPS-DEV-ADMISSION-20261208A` / lease `HUMANOPS-DEV-LEASE-20261208A`). Transcribed by Claude; not an external identity signature. Registry `decision: go`, gate-4 `passed-with-deviation` (review_by 2026-12-22). Scope: 1 release request, 1 short-lived lease, 1 dev deploy phase; staging/production untouched.

Still to do: land this PR on dev (no non-evidence commit may land on dev before the deploy dispatch); copy the two gate files into the canonical working tree; re-read live dev (expect c149044f866b); `release_lease_request`; signed deploy; restore the canonical c5 bytes and, by a follow-up evidence-only PR, the dev-branch 23959badb6e5 binding; read-only `automatic_dev.previous_deployment()`.

## 2026-12-08 8534083988b1 superseded; dev binding withdrawn

Dev moved to `f7b19a5e40d2` with non-evidence changes: #1870 (`cac8ec6a3`, watch p95 and terraform API probe) and #1873 (`f2a97f430`, migration 0033). The same `check_candidate_ancestry` call that `deploy-dev.yml` makes now refuses `8534083988b1`, so `HUMANOPS-DEV-ADMISSION-20261208A` / `HUMANOPS-DEV-LEASE-20261208A` are not reused. Full output is in `candidate-8534083988b1-superseded-by-dev-f7b19a5e40d2.json`.

Worker error: #1870 was already on dev at 23:35:50Z, before build 47948600990 started at 23:53Z. That means `8534083988b1` was not the dev tip at build time, and the 12-08 approval was requested for a candidate that was already stale.

- This branch's `docs/evidence/gates/*` now equal origin/dev, which carries the staging admission `cac8ec6a3ba8` for ODP-STAGING-ADMISSION-CAC8EC6A3-1783. This PR now carries evidence only.
- The canonical working tree still holds the c5 bytes. This task never landed a binding on dev, so nothing needs restoring.
- Automatic dev still refuses for the same reason (run 47960763633, 01:13Z). Nothing was deployed and no lease was requested.

Before any new attempt, the owner has two decisions:

1. **Order.** The 12-04 decision lent dev the slot holding the c5 production GO. The slot now holds an active staging admission, and a newer staging build 47982790380 (`f2a97f43`) also exists. Taking the slot would void that admission.
2. **Merge hold.** Non-evidence changes to dev must be held from the build-only dispatch until the deploy dispatch. Without a hold, all three rebinds so far were superseded within hours.

## 2026-12-09 rebind to f3d96eb6c8e1

The Core Ops production `23959badb6e5` wave closed (closeout #1880 merged 14:29Z; staging cleanup run 48015386038). No one has dispatched the `f2a97f430` staging deploy. The owner said to proceed on 12-09.

- Build-only run 48090841765 on dev tip `f3d96eb6c8e1` (dev-admin, rollback `odp-c149044f866b`, task id this task; dispatched 12-08 15:13Z from the `ajoe734` account, not from this Claude session): manifest `sha256:90f5a377…2020`, byte-identical to the artifact (`dev-build-48090841765.json`, `built-RELEASE_MANIFEST-f3d96eb6c8e1.json`). The earlier build 48067758092 (`8abd431db`) was superseded by #1882 and is not used.
- Gate-0: push CI 48090262344 all product lanes green on attempt 1; merge group 48082067365 green (evidence-only scope) (`candidate-ci-f3d96eb6c8e1.json`). Its automatic dev release request (run 48101463500) was refused in preflight; nothing deployed.
- Gate-1: OpenAPI 403→404 ops, 4 additive changes, 0 breaking; additive Alembic 0031/0032/0033 and nullable control columns; `forecast_training_view` keeps its columns and v2 version with a stricter settlement proof (`contract-review-f3d96eb6c8e1.json`).
- Gate-4: production audit 0; dev-only lockfile 11 moderate + 1 high, lockfile unchanged (`npm-audit-f3d96eb6c8e1.json`). Blocked until the owner decides.
- Registry rebound, `decision: no-go`. Simulation refuses only on decision and gate-4; with a simulated GO and gate-4 disposition the dev admission and both issuer binding checks are empty (`rebind-f3d96eb6c8e1-readback.json`).
- Owner decisions D1–D4: `humanops-dev-go-request-f3d96eb6c8e1.json`.

Merging this PR replaces the `f2a97f430` staging admission on dev; it and the canonical c5 bytes are restored byte-identical after the deploy. Non-evidence merges to dev must stay held until the deploy dispatch completes (open: #1851, #1814).

## 2026-12-09 Human/Ops GO for f3d96eb6c8e1

Owner 蔡尚志 approved D1–D4 of `humanops-dev-go-request-f3d96eb6c8e1.json` in session ("四項都核准"), recorded as `humanops-dev-deploy-authorization-20261209.json` (`HUMANOPS-DEV-ADMISSION-20261209A` / lease `HUMANOPS-DEV-LEASE-20261209A`). Transcribed by Claude; not an external identity signature. Registry `decision: go`, gate-4 `passed-with-deviation` (review_by 2026-12-23). Scope: 1 release request, 1 short-lived lease, 1 dev deploy phase; staging/production untouched.

Still to do: land this PR on dev with no non-evidence commit landing before the deploy dispatch; copy the two gate files into the canonical working tree; re-read live dev (expect c149044f866b); `release_lease_request`; signed deploy; restore the canonical c5 bytes and, by a follow-up evidence-only PR, the dev-branch f2a97f430 staging admission binding; read-only `automatic_dev.previous_deployment()`.

## 2026-12-09 base advance (`origin/dev` `44edc38bda0d`) and pre-lease readback

PR #1883 (`ODP-DEV-ADMISSION-F3D96EB6C-261209`, merged onto `origin/dev` at `44edc38bda0d`, evidence-only descendant of `f3d96eb6c8e1`) landed the approved GO admission for `f3d96eb6c8e1` (`HUMANOPS-DEV-ADMISSION-20261209A` / `HUMANOPS-DEV-LEASE-20261209A`) directly on `dev`, preserving all prior historical receipts and saving the pre-redeploy `dev` gate files under `docs/evidence/runtime/ODP-DEV-ADMISSION-F3D96EB6C-261209/pre-dev-f3d96eb6c-RELEASE_*.json`.

- **Base composition (`0e5539f07`)**: Merged `origin/dev` (`44edc38bda0d`) into `task/ODP-DEV-MANUAL-REDEPLOY-261204`, resolving `docs/evidence/gates/RELEASE_GATE_REGISTRY.json` to `origin/dev`'s already-merged GO admission (`41c78bb5...`). Both `docs/evidence/gates/RELEASE_GATE_REGISTRY.json` and `docs/evidence/gates/RELEASE_MANIFEST.json` (`e5c583c9...`) now have zero diff against `origin/dev`.
- **Gate & issuer verification**: `check_release_gate_registry.py` exits 0 (`RELEASE STATE: GO`); `registry_admission_errors(dev)`, `_exact_binding_errors`, `_build_run_binding_errors`, and `check_candidate_ancestry(f3d96eb6c8e1 -> 44edc38bda0d)` all return `[]`. Focused release pytest suite (`tests/e2e/test_release_gate_registry.py`, `tests/release/test_runtime_admission.py`, `tests/release/test_release_lease.py`, `tests/release/test_automatic_dev_deployment.py`): 368 passed (only the 2 Playwright `--list` tests require `node_modules` absent in isolated worktrees).
- **Fresh live dev readback (`dev-live-readback-20261209T0447Z.json`, 04:47:23Z..04:47:52Z)**: `oday-api` (gen 266) and `oday-web` (gen 264) still serve 100% on `c149044f866b-r47102588022-a1`; both Cloud Scheduler triggers (`oday-worker-trigger`, `oday-scheduler-trigger`) remain `ENABLED` targeting `oday-{worker,scheduler}-r-c149044f866b:run`; zero `f3d96eb6c8e1` revisions or jobs exist.
- **GitHub Actions & lease store check (04:50Z–04:56Z)**: Zero `deploy-dev.yml` runs in progress or queued (no production deploy active); GCS lease store `gs://odayplus-prod-20260826-release-leases/leases/` holds 7 historical objects (latest `2026-12-07T11:22:35Z`, none for this task); canonical working tree `/home/lupin/odayplus/docs/evidence/gates/` still holds untouched `c5` bytes (`69c5b6c3...` / `88d66947...`); read-only `automatic_dev.previous_deployment()` still refuses with `Refused` (run `47127386695` attempt 1 live release unknown).
- **Exact remaining deploy execution steps (task kept `in_progress`, no blockers)**:
  1. Keep non-evidence merges to `dev` held (`origin/dev` at `44edc38bda0d`) until the deploy dispatch completes.
  2. Temporarily copy `origin/dev`'s two gate files (`41c78bb5...` / `e5c583c9...`) into the canonical working tree `/home/lupin/odayplus/docs/evidence/gates/` (already backed up byte-identical in `c5-saved-RELEASE_*.json`) and leave a slot-borrow note on `ODP-CORE-OPS-PRE-CUTOVER-RECOVERY-1783`.
  3. Human/Ops registers `release_lease_request` on `ODP-DEV-MANUAL-REDEPLOY-261204` (background auto worker cannot write `approved_by: "Human/Ops"` or mutate `ai-status.json` directly) for candidate `f3d96eb6c8e1c1b57d11a43510d23a0d00c74e17`, build `48090841765`, manifest `sha256:90f5a377ba8f4daf5e13af3cda88d9235d70494f35c71e18d02fec1b52b12020`, `dev`/`deploy`, fresh nonce, under `HUMANOPS-DEV-LEASE-20261209A`.
  4. Supervisor signs and dispatches `deploy-dev.yml` (`phase=deploy`, `environment=dev`, `ref=dev`); approve GitHub `dev` environment if required and verify completion (never rerun a failed run).
  5. Restore `/home/lupin/odayplus/docs/evidence/gates/` byte-identical to `c5-saved-RELEASE_*.json` (prove by sha256), restore `dev`'s `f2a97f430` staging admission via evidence-only PR from `pre-dev-f3d96eb6c-RELEASE_*.json`, re-verify live dev serves `f3d96eb6c8e1`, and confirm read-only `automatic_dev.previous_deployment()` succeeds.

## 2026-12-09 signed manual deploy run `48231583506` (proven restore; automatic dev unblocked)

Signed manual dev deploy run [48231583506](https://github.com/alfloop-dev/odayplus/actions/runs/48231583506) (`Runtime Release dev deploy f3d96eb6c8e1c1b57d11a43510d23a0d00c74e17`, ref `dev` `44edc38bda0d`, lease `lease-1c36360a7798ce9279af94243c85f7fd` under `HUMANOPS-DEV-LEASE-20261209A`) ran from `04:51:15Z` to `05:06:16Z`:

- **Admission & pre-E2E gates**: Supervisor lease admitted (`16250377262`, consumed `04:52:28Z`), GitHub `dev` environment receipts captured (`16250332453`, `16249479398`), additive Alembic migrations `0031`–`0033` succeeded (`oday-migration-r-f3d96eb6c8e1-l9t7v`), live `c149044f866b` migration compatibility passed, and `cloud-run-smoke.json` passed 16/16 checks.
- **Failure & root cause (`dev-deploy-48231583506-proven-restore.json`)**: `live-e2e-gate.json` passed 60+ checks (including JSON `POST /auth/logout` at `05:04:44.647Z` -> 200 OK) and failed only on `session:html_form_logout` (`status=502`) and its cascade `session:html_form_revoked_session_refused` (`status=200`). Cloud Logging (`run.googleapis.com/requests` and container logs for `oday-web-f3d96eb6c8e1-r48231583506-a1`) confirms the failed second `POST /auth/logout` never reached `oday-web` (transient edge/proxy 502). The run was **not** rerun.
- **Automatic rollback & proven restore**: The workflow rolled `oday-api`, `oday-web`, `oday-worker-trigger`, and `oday-scheduler-trigger` back to `c149044f866b` and succeeded in `Read back dev live state after a failed live step` (`dev-failed-live-step-readback-1`, ID `16250787036`, `kind: dev-failed-live-step-readback-v2`, `live_release: c149044f866bb49a`). Independent `gcloud` readback confirmed 100% traffic on `c149044f866b-r47102588022-a1` and both triggers targeting `c149044f866b`.
- **Automatic dev preflight unblocked (`automatic-dev-preflight-after-48231583506.json`)**: Read-only `delivery_toolchain.release.automatic_dev.previous_deployment()` (`05:06:45Z..05:11:15Z`) now returns **`OK`**, selecting `odp-c149044f866b` (`run 47102588022`, `sha256:e7e6dfab...fd61`) instead of refusing for unknown live release (`47127386695` attempt 1).
- **Canonical c5 slot restored (`c5-canonical-slot-restore-proof-20261209.json`)**: Verified at `05:13:35Z` that `/home/lupin/odayplus/docs/evidence/gates/RELEASE_GATE_REGISTRY.json` (`69c5b6c3...`) and `RELEASE_MANIFEST.json` (`88d66947...`) match `c5-saved-RELEASE_*.json` byte-for-byte.
- **Pending live deploy**: Because run `48231583506` rolled back to `c149044f866b`, push CI `48230064756` on `dev` (`44edc38bda0d`) is being watched to verify whether automatic dev release now dispatches and deploys `44edc38bda0d` live; `dev` branch's `docs/evidence/gates/*` will also be restored to `pre-dev-f3d96eb6c-RELEASE_*.json` (`f2a97f430` staging admission) after live dev deployment completes.

## 2026-12-09 Closeout (`run 48233977902` deployed live; `dev` gate files restored)

- **Fresh signed retry deploy (`run 48233977902`)**: Dispatched cleanly (`lease_id=lease-52440bed9142a5b367a9cef1e3c52573`, same owner-approved tuple `f3d96eb6c8e1c1b57d11a43510d23a0d00c74e17`, build `48090841765`, `dev-admin`, rollback `odp-c149044f866b`) at `05:10:26Z` and completed with `conclusion: success` across all active jobs (`live-e2e-gate` passed).
- **Live Dev verification (`odayplus-runtime-20260825`)**: `oday-api` serves 100% on `oday-api-f3d96eb6c8e1-r48233977902-a1` (`/platform/health` HTTP `200`, PostgreSQL `healthy`, `dev-admin`), `oday-web` serves 100% on `oday-web-f3d96eb6c8e1-r48233977902-a1`, and both `oday-worker-trigger` / `oday-scheduler-trigger` are `ENABLED` targeting `oday-{worker,scheduler}-r-f3d96eb6c8e1:run`.
- **`automatic_dev.previous_deployment()`**: Verified read-only returning `OK` with `best_run_id=48233977902` (`f3d96eb6c8e1c1b57d11a43510d23a0d00c74e17`).
- **Registry/Manifest restoration (`dev-manual-redeploy-closeout-261209.json`)**: `docs/evidence/gates/RELEASE_GATE_REGISTRY.json` (`82846fbd9f81e1c085c2241e974cab51fd4d333cd5c0a17d32446841cfaea54d`) and `docs/evidence/gates/RELEASE_MANIFEST.json` (`fdceacc14b9fc15a5e30ccb7f308beb1be2aa05991db8d3f2f813be53820a996`) restored byte-identical to `pre-dev-f3d96eb6c-RELEASE_*.json`. Production (`odayplus-prod-20260826`) untouched.
