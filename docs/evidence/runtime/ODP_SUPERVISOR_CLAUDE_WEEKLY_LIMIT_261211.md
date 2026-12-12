# ODP-SUPERVISOR-CLAUDE-WEEKLY-LIMIT-261211 — native delivery evidence

Owner: Pi. Independent reviewer: Antigravity. Target: `dev`.

## Provenance and scope

- Fetched `origin/dev`: `81759f802a75d794a93b19c7e5065328fb187c54`.
- Adopted shared patch from `/home/lupin/odayplus/.odp_data/release/full-uat-current-dev-20261203/dec11-81759f8-supervisor-claude-weekly-limit.patch`.
  SHA256: `6893a0c5f90f2ef937a9566c5cf7bf520ba345acf218c6af28a77799b7f2910c`.
- Anchor `f865bcb20ecd`: its tree is exactly the shared candidate tree
  `cfd8c141b85c35b46621ebac3b6ea20f3794e029` (not the unpatched base tree).
- Tested code head: `94ed8b5fd6aebbba484afd622c53f5eb40034d39`.
  Subsequent delivery changes are this evidence only; implementation/tests unchanged.

Existing entrypoints remain `poll_workers` / boot reconciliation →
`detect_worker_failure` → `classify_worker_failure` → existing pause, pool cooldown,
environmental failure accounting and reassignment. No alternate pool state machine,
registry, retry route or live configuration was introduced.

Claude terminal results are unwrapped only for an eligible Claude CLI log with
`type=result`, `is_error=true`, `api_error_origin=first_party`, HTTP 429 and
`api_error=usage_limit_reached`. The weekly banner includes its reset continuation.
Existing successful/signal-terminated runs, captured orchestration records,
user/tool output, non-Claude providers and ordinary capacity failures retain their
existing authority boundaries. Month/day reset parsing preserves explicit dates,
session time hints, Codex dates, UTC/local time, and December/January boundaries.

Added regressions exercise actual polling for both account pools, capped probes,
exact reset retention, no retry, forced reassignment eligibility, zero product-task
failure count, independent account admission, quotations, normal 429s and dates.

## Verification receipts

Receipt/log root (outside the task checkout):
`/home/lupin/odayplus/.orchestrator/worker-runtime/scratch/pi-20261212T040617Z-ebcf5299/`.
Each command below ran synchronously, with its actual child exit status propagated
by `verify_receipt.py`; no summary-based wait or success-masking pipeline was used.

All four successful receipts bind the tested code head above:

| Receipt | Exact command | Exit | Duration (s) |
| --- | --- | ---: | ---: |
| `regression-path-retry.json` | `env UV_PYTHON=3.12 uv run --frozen pytest -q -p no:cacheprovider .orchestrator/test_worker_failure_policy.py .orchestrator/test_account_pool_queue_recovery.py .orchestrator/test_account_pool_admission.py` | 0 | 200.022 |
| `diff-check.json` | `git diff --check origin/dev...HEAD` | 0 | 0.028 |
| `ruff.json` | `env UV_PYTHON=3.12 uv run --frozen ruff check .orchestrator/supervisor.py .orchestrator/worker_failure_policy.py .orchestrator/test_worker_failure_policy.py` | 0 | 0.367 |
| `replay-command.json` | `env UV_PYTHON=3.12 uv run --frozen python /home/lupin/odayplus/.orchestrator/worker-runtime/scratch/pi-20261212T040617Z-ebcf5299/replay_weekly_limit.py /home/lupin/odayplus/.orchestrator/worker-runtime/scratch/pi-20261212T040617Z-ebcf5299/replay.json` | 0 | 1.281 |

The first pytest launch (`regression.json`, same head/selection) exited **127**
after 0.003s: the worker PATH omitted the installed `~/.local/bin/uv`.
Explicit retry reason: add `~/.local/bin` to PATH, then rerun the same selection.
The successful retry created a task-local `.venv` using Python 3.12.14 and the
frozen lockfile. No test was rerun merely to obtain a count; project configuration
adds `-q`, so the completed log has progress dots but no count summary.
Regression log SHA256: `1b4a71e9b97a040319a571ad1977081903f2ad286b99d737aadcbced3d8453f8`.

## Two original-log replays

Read original full logs and runner markers from the canonical worker records.
Both original markers report exit 1; canonical records still show `retried` and
`Worker failure (transient)`. Each raw log contains rejected `seven_day` allowance,
assistant 429, then the first-party `usage_limit_reached` terminal result:

> You've hit your weekly limit · resets Dec 14, 12pm (UTC)

Replayed **the same tested code head** through actual `poll_workers`, followed by
`process_queue`. State was in memory; all writable paths were temporary. Process
liveness, preservation, evidence I/O and actor reassignment were mocked; detection,
classification, streaks, pause/cooldown writes, retry decision and queue pause gate
were real. Original logs and live runtime/state/config were not modified.

| Run | Account pool | Raw log SHA256 |
| --- | --- | --- |
| `claude-20261211T233709Z-342b1c48` | `claude_main` | `f9b9589c10eab527cea739e36c6f80ab9f83c1c248a185b5310d2d0d859a2a21` |
| `claude2-20261211T233710Z-e8be09cf` | `claude_lupin` | `aded71c020b83e3fa803cde219c7cf28e338a848b4c08122ca302de235999d43` |

Raw logs reside under
`/home/lupin/oday-plus-supervisor-runtime-995e41fb0ee9/.orchestrator/logs/`:

- `20261211T233709392485Z-claude-claude_slot_1-ceb877.log`
- `20261211T233710901350Z-claude2-claude_lupin_slot_1-7bb1c8.log`

Both replay results:

- Classification `quota_terminal`, retryable **false**; retry calls **0**.
- Exact reset `2026-12-14T12:00:00Z`, matching `resetsAt=1797249600`.
- Clock fixed to the shared receipt's `2026-12-11T23:45:23Z`; the existing live
  configuration's 3600-second hint cap produces next probe
  `2026-12-12T00:45:23Z`, while retaining the true reset separately.
- Corresponding pool `cooldown`, effective concurrency **0**.
- Product-task failure count **0**; existing forced reassignment path reached.
- Subsequent queued dispatch rejected by the existing provider pause gate;
  worker launch calls **0**.

Replay receipt SHA256: `64b4e9b975e02eb7d5414d8410b16cec8f7d6f0aa774aa58393853e2b524605d`.
Scratch replay script SHA256: `6189ed4111057c2563fd22dea108205bf96e32dc6b3a6b1ad1f7c392575046da`.

## Remaining gates

This is implementation/local verification, **not runtime rollout or incident
closure**. Require task PR publication, Antigravity independent review, hosted CI,
and the existing authorized rollout. Only a formal runtime readback proving the
loaded candidate and actual Claude/Claude2 pause/reset/queue behavior can close the
现场 repeated-dispatch issue. No live supervisor restart or deployment was performed.
