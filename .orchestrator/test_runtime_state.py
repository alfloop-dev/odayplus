#!/usr/bin/env python3
from __future__ import annotations

import ast
import contextlib
import itertools
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

import pytest
import runtime_state
import supervisor
import supervisor_watchdog
import test_worker_settlement_paths as settlement_paths
import worktree_cleanliness


class LoadRuntimeStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.config = {
            "paths": {
                "state_file": str(self.root / "state.json"),
                "event_queue": str(self.root / "event-queue.jsonl"),
            }
        }

    def _write_json(self, path: Path, payload: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def _queue_event(self, task_id: str) -> dict:
        return {
            "task_id": task_id,
            "target_agent": "codex",
            "provider": "codex",
            "reason": "test",
            "message": f"Work on {task_id}",
        }

    def test_enqueue_event_owns_envelope_defaults_and_storage(self) -> None:
        event = self._queue_event("QUEUE-001")

        payload = runtime_state.enqueue_event(self.config, event)

        self.assertNotIn("event_id", event)
        self.assertTrue(payload["event_id"].startswith("evt-"))
        self.assertTrue(payload["created_at"])
        self.assertEqual(payload["context_files"], [])
        self.assertEqual(payload["target_files"], [])
        self.assertEqual(payload["metadata"], {})
        self.assertEqual(
            runtime_state.load_event_queue(self.config),
            [payload],
        )

    def test_enqueue_event_rejects_invalid_envelope_before_writing(self) -> None:
        event = self._queue_event("QUEUE-002")
        event.pop("target_agent")

        with self.assertRaisesRegex(ValueError, "target_agent"):
            runtime_state.enqueue_event(self.config, event)

        self.assertEqual(runtime_state.load_event_queue(self.config), [])

    def test_replace_event_queue_preserves_events_appended_after_snapshot(self) -> None:
        first = runtime_state.enqueue_event(self.config, self._queue_event("QUEUE-OLD"))
        original = runtime_state.load_event_queue(self.config)
        second = runtime_state.enqueue_event(self.config, self._queue_event("QUEUE-NEW"))

        runtime_state.replace_event_queue(
            self.config,
            original_events=original,
            retained_events=[],
        )

        self.assertEqual(runtime_state.load_event_queue(self.config), [second])
        self.assertNotEqual(first["event_id"], second["event_id"])

    def test_load_runtime_state_drops_suspended_worker_without_queue_event(self) -> None:
        self._write_json(
            self.root / "state.json",
            {
                "workers": {
                    "claude-stale": {
                        "run_id": "claude-stale",
                        "task_id": "EXEC-FRONT-TW03-001",
                        "status": "suspended_approval",
                        "queue_event_id": "evt-missing",
                    }
                },
                "queue": {"events": {}},
            },
        )
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")

        state = runtime_state.load_runtime_state(self.config)

        self.assertEqual(state["workers"], {})

    def test_load_runtime_state_keeps_suspended_worker_with_live_queue_event(self) -> None:
        self._write_json(
            self.root / "state.json",
            {
                "workers": {
                    "claude-live": {
                        "run_id": "claude-live",
                        "task_id": "EXEC-FRONT-TW03-001",
                        "status": "suspended_approval",
                        "queue_event_id": "evt-live",
                    }
                },
                "queue": {"events": {}},
            },
        )
        (self.root / "event-queue.jsonl").write_text(
            json.dumps({"event_id": "evt-live", "task_id": "EXEC-FRONT-TW03-001"}) + "\n",
            encoding="utf-8",
        )

        state = runtime_state.load_runtime_state(self.config)

        self.assertIn("claude-live", state["workers"])

    def test_save_does_not_resurrect_reaped_manual_pending_worker(self) -> None:
        """A stale disk snapshot must not revive a worker trimmed in memory."""
        self._write_json(
            self.root / "state.json",
            {
                "workers": {
                    "claude-stale": {
                        "run_id": "claude-stale",
                        "task_id": "EXEC-FRONT-TW03-001",
                        "status": "manual_pending",
                        "queue_event_id": "evt-missing",
                    }
                },
                "queue": {"events": {}},
            },
        )
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")

        state = runtime_state.default_state()
        runtime_state.save_runtime_state(self.config, state)

        self.assertNotIn("claude-stale", state["workers"])
        self.assertNotIn(
            "claude-stale", runtime_state.load_runtime_state(self.config)["workers"]
        )

    def test_load_runtime_state_drops_retired_chair_scheduler_state(self) -> None:
        self._write_json(self.root / "state.json", {"workers": {}, "queue": {"events": {}}})
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")

        state = runtime_state.load_runtime_state(self.config)

        self.assertNotIn("chair_rotation", state)
        self.assertNotIn("chair_review", state["supervisor"]["mode_occupancy"])

    def test_load_event_queue_honors_deadline_on_corrupt_jsonl(self) -> None:
        queue_path = self.root / "event-queue.jsonl"
        queue_path.write_text("{corrupt json\n", encoding="utf-8")
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            runtime_state.load_event_queue(self.config, deadline=started + 0.25)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.8)

        # Already-expired deadline raises immediately without touching the file loop.
        started_expired = time.monotonic()
        with self.assertRaises(TimeoutError):
            runtime_state.load_event_queue(self.config, deadline=started_expired - 0.01)
        self.assertLess(time.monotonic() - started_expired, 0.2)

    def test_task_reality_pr_cursor_revision_prevents_stale_writer_rollback(self) -> None:
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")
        # Equal revision prefers durable disk snapshot; malformed revision cannot pin cursor.
        disk_state = runtime_state.default_state()
        disk_state["task_reality"] = {
            "pr_cursor": "T-DISK",
            "pr_cursor_revision": 4,
            "pr_cursor_updated_at": "2026-12-30T10:00:00Z",
        }
        stale_mem = runtime_state.default_state()
        stale_mem["task_reality"] = {
            "pr_cursor": "T-STALE",
            "pr_cursor_revision": 4,
            "pr_cursor_updated_at": "2099-12-31T23:59:59Z",
        }
        merged_eq = runtime_state.merge_runtime_states(disk_state, stale_mem)
        self.assertEqual(merged_eq["task_reality"]["pr_cursor"], "T-DISK")
        self.assertEqual(merged_eq["task_reality"]["pr_cursor_revision"], 4)

        bad_disk = runtime_state.default_state()
        bad_disk["task_reality"] = {
            "pr_cursor": "T-BAD",
            "pr_cursor_revision": "oops",
            "pr_cursor_updated_at": "2099-12-31T23:59:59Z",
        }
        valid_mem = runtime_state.default_state()
        valid_mem["task_reality"] = {
            "pr_cursor": "T-GOOD",
            "pr_cursor_revision": 1,
            "pr_cursor_updated_at": "2026-12-30T10:00:01Z",
        }
        merged_bad = runtime_state.merge_runtime_states(bad_disk, valid_mem)
        self.assertEqual(merged_bad["task_reality"]["pr_cursor"], "T-GOOD")
        self.assertEqual(merged_bad["task_reality"]["pr_cursor_revision"], 1)

        # Cross-writer save_runtime_state: stale writer loaded before cursor advance
        # cannot roll back disk state when saving afterwards.
        initial = runtime_state.default_state()
        initial["task_reality"] = {
            "pr_cursor": "T-SLOW-1",
            "pr_cursor_revision": 1,
            "pr_cursor_updated_at": "2026-12-30T10:00:00Z",
        }
        runtime_state.save_runtime_state(self.config, initial)
        stale_writer = runtime_state.load_runtime_state(self.config)
        advancer = runtime_state.load_runtime_state(self.config)
        advancer["task_reality"] = {
            "pr_cursor": "T-HEALTHY-2",
            "pr_cursor_revision": 2,
            "pr_cursor_updated_at": "2026-12-30T10:00:05Z",
        }
        runtime_state.save_runtime_state(self.config, advancer)
        runtime_state.save_runtime_state(self.config, stale_writer)
        reloaded = runtime_state.load_runtime_state(self.config)
        self.assertEqual(reloaded["task_reality"]["pr_cursor"], "T-HEALTHY-2")
        self.assertEqual(reloaded["task_reality"]["pr_cursor_revision"], 2)

    def test_load_runtime_state_preserves_watchdog_safe_mode(self) -> None:
        self._write_json(
            self.root / "state.json",
            {
                "workers": {},
                "queue": {"events": {}},
                "watchdog": {
                    "safe_mode_until": "2026-05-18T14:30:00Z",
                    "safe_mode_reason": "stale_heartbeat",
                },
            },
        )
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")

        state = runtime_state.load_runtime_state(self.config)

        self.assertEqual(state["watchdog"]["safe_mode_until"], "2026-05-18T14:30:00Z")
        self.assertEqual(state["watchdog"]["safe_mode_reason"], "stale_heartbeat")
        self.assertIn("last_safe_mode_observed_until", state["watchdog"])

    def test_stale_save_neither_restores_nor_drops_a_safe_mode(self) -> None:
        """Only the watchdog enters safe mode or takes it back; everyone else saves what they read before."""
        now = datetime.now(UTC).replace(microsecond=0)
        self.config["watchdog"] = {"state_file": str(self.root / "watchdog-state.json")}
        settings = supervisor_watchdog.watchdog_settings(self.config)
        attempt = {"at": supervisor_watchdog.isoformat_utc(now), "start_id": supervisor_watchdog.new_start_id(now)}

        def enter() -> None:
            supervisor_watchdog.enter_watchdog_safe_mode(
                self.config, runtime_state.load_runtime_state(self.config), now, settings, "missing_pid",
                attempt["start_id"],
            )

        def withdraw() -> None:
            supervisor_watchdog.refund_restart(self.config, settings, attempt)

        runtime_state.save_runtime_state(self.config, runtime_state.default_state())
        for change, active in ((enter, True), (withdraw, False)):
            with self.subTest(change.__name__):
                stale = runtime_state.load_runtime_state(self.config)
                change()
                stale["supervisor"]["lifecycle"] = change.__name__
                stale["watchdog"]["last_safe_mode_observed_until"] = change.__name__
                runtime_state.save_runtime_state(self.config, stale)
                saved = runtime_state.load_runtime_state(self.config)
                for state in (saved, stale):
                    self.assertEqual(supervisor.watchdog_safe_mode_active(state, now), active)
                self.assertEqual(saved["watchdog"]["safe_mode_start_id"], attempt["start_id"] if active else None)
                # What the supervisor itself records is still its own to write.
                self.assertEqual(saved["supervisor"]["lifecycle"], change.__name__)
                self.assertEqual(saved["watchdog"]["last_safe_mode_observed_until"], change.__name__)

    def test_ready_dispatch_cursor_survives_save_and_reload(self) -> None:
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")
        state = runtime_state.default_state()
        state["ready_dispatcher"]["dispatch_cursor"] = 73
        state["ready_dispatcher"]["dispatch_cursor_revision"] = 19
        state["ready_dispatcher"]["dispatch_cursor_updated_at"] = "2026-07-31T12:00:00Z"

        runtime_state.save_runtime_state(self.config, state)
        reloaded = runtime_state.load_runtime_state(self.config)

        self.assertEqual(reloaded["ready_dispatcher"]["dispatch_cursor"], 73)
        self.assertEqual(reloaded["ready_dispatcher"]["dispatch_cursor_revision"], 19)
        self.assertEqual(
            reloaded["ready_dispatcher"]["dispatch_cursor_updated_at"],
            "2026-07-31T12:00:00Z",
        )

    def test_ready_dispatch_cursor_migrates_legacy_state_and_fails_safe(self) -> None:
        malformed_values = (
            None,
            [],
            "front",
            {"weighted_cursor": "invalid"},
            {"weighted_cursor": -9},
        )
        for malformed in malformed_values:
            with self.subTest(malformed=malformed):
                migrated = runtime_state.migrate_state({"ready_dispatcher": malformed})
                self.assertEqual(migrated["ready_dispatcher"]["dispatch_cursor"], 0)

        for malformed_revision in (None, True, [], "invalid", -9):
            with self.subTest(malformed_revision=malformed_revision):
                migrated = runtime_state.migrate_state(
                    {
                        "ready_dispatcher": {
                            "weighted_cursor": 7,
                            "weighted_cursor_revision": malformed_revision,
                        }
                    }
                )
                self.assertEqual(
                    migrated["ready_dispatcher"]["dispatch_cursor_revision"],
                    0,
                )

        migrated = runtime_state.migrate_state(
            {
                "ready_dispatcher": {
                    "weighted_cursor": 7,
                    "weighted_cursor_revision": 4,
                    "weighted_cursor_updated_at": "not-a-timestamp",
                }
            }
        )
        self.assertIsNone(
            migrated["ready_dispatcher"]["dispatch_cursor_updated_at"]
        )

    def test_newer_cursor_revision_wins_with_equal_wall_clock_timestamp(self) -> None:
        disk_state = runtime_state.default_state()
        disk_state["ready_dispatcher"] = {
            "dispatch_cursor": 17,
            "dispatch_cursor_revision": 41,
            "dispatch_cursor_updated_at": "2026-07-31T12:00:00Z",
        }
        newer_state = runtime_state.default_state()
        newer_state["ready_dispatcher"] = {
            "dispatch_cursor": 18,
            "dispatch_cursor_revision": 42,
            "dispatch_cursor_updated_at": "2026-07-31T12:00:00Z",
        }

        merged = runtime_state.merge_runtime_states(disk_state, newer_state)

        self.assertEqual(merged["ready_dispatcher"]["dispatch_cursor"], 18)
        self.assertEqual(
            merged["ready_dispatcher"]["dispatch_cursor_revision"],
            42,
        )

    def test_concurrent_auxiliary_save_cannot_roll_back_weighted_cursor(self) -> None:
        disk_state = runtime_state.default_state()
        disk_state["ready_dispatcher"] = {
            "dispatch_cursor": 17,
            "dispatch_cursor_revision": 42,
            "dispatch_cursor_updated_at": "2026-07-31T11:59:00Z",
        }
        stale_claim_state = runtime_state.default_state()
        stale_claim_state["ready_dispatcher"] = {
            "dispatch_cursor": 3,
            "dispatch_cursor_revision": 41,
            "dispatch_cursor_updated_at": "2099-12-31T23:59:59Z",
        }
        stale_claim_state["workers"]["antigravity7-live"] = {
            "run_id": "antigravity7-live",
            "status": "running",
        }
        stale_claim_state["queue"]["events"]["evt-live"] = {
            "event_id": "evt-live",
            "status": "started",
            "run_id": "antigravity7-live",
        }

        merged = runtime_state.merge_runtime_states(disk_state, stale_claim_state)

        self.assertEqual(merged["ready_dispatcher"]["dispatch_cursor"], 17)
        self.assertEqual(
            merged["ready_dispatcher"]["dispatch_cursor_revision"],
            42,
        )
        self.assertIn("antigravity7-live", merged["workers"])
        self.assertIn("evt-live", merged["queue"]["events"])

    def test_stale_auxiliary_save_composes_worker_and_queue_with_disk_cursor(self) -> None:
        (self.root / "event-queue.jsonl").write_text(
            json.dumps({"event_id": "evt-live", "task_id": "TASK-LIVE"}) + "\n",
            encoding="utf-8",
        )
        disk_state = runtime_state.default_state()
        disk_state["ready_dispatcher"] = {
            "dispatch_cursor": 17,
            "dispatch_cursor_revision": 42,
            "dispatch_cursor_updated_at": "2026-07-31T12:00:00Z",
        }
        runtime_state.save_runtime_state(self.config, disk_state)

        stale_claim_state = runtime_state.default_state()
        stale_claim_state["ready_dispatcher"] = {
            "dispatch_cursor": 3,
            "dispatch_cursor_revision": 41,
            "dispatch_cursor_updated_at": "2099-12-31T23:59:59Z",
        }
        stale_claim_state["workers"]["antigravity7-live"] = {
            "run_id": "antigravity7-live",
            "status": "running",
        }
        stale_claim_state["queue"]["events"]["evt-live"] = {
            "event_id": "evt-live",
            "status": "started",
            "run_id": "antigravity7-live",
        }

        runtime_state.save_runtime_state(self.config, stale_claim_state)
        reloaded = runtime_state.load_runtime_state(self.config)

        self.assertEqual(reloaded["ready_dispatcher"]["dispatch_cursor"], 17)
        self.assertEqual(
            reloaded["ready_dispatcher"]["dispatch_cursor_revision"],
            42,
        )
        self.assertIn("antigravity7-live", reloaded["workers"])
        self.assertIn("evt-live", reloaded["queue"]["events"])

    def test_save_does_not_resurrect_queue_record_pruned_from_canonical_queue(self) -> None:
        (self.root / "event-queue.jsonl").write_text(
            json.dumps({"event_id": "evt-live", "task_id": "TASK-LIVE"}) + "\n",
            encoding="utf-8",
        )
        disk_state = runtime_state.default_state()
        disk_state["queue"]["events"] = {
            "evt-live": {"status": "queued", "attempt_count": 0},
            "evt-pruned": {
                "status": "started",
                "attempt_count": 1,
                "lease_owner": "run-pruned",
            },
        }
        self._write_json(self.root / "state.json", disk_state)

        stale_writer = runtime_state.default_state()
        stale_writer["queue"]["events"]["evt-live"] = {
            "status": "queued",
            "attempt_count": 0,
        }
        runtime_state.save_runtime_state(self.config, stale_writer)

        persisted = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(set(persisted["queue"]["events"]), {"evt-live"})
        self.assertNotIn("evt-pruned", stale_writer["queue"]["events"])

    def test_save_preserves_concurrently_added_canonical_queue_record(self) -> None:
        (self.root / "event-queue.jsonl").write_text(
            "".join(
                [
                    json.dumps({"event_id": "evt-original", "task_id": "TASK-ORIGINAL"}) + "\n",
                    json.dumps({"event_id": "evt-concurrent", "task_id": "TASK-CONCURRENT"}) + "\n",
                ]
            ),
            encoding="utf-8",
        )
        disk_state = runtime_state.default_state()
        disk_state["queue"]["events"]["evt-concurrent"] = {
            "status": "started",
            "attempt_count": 1,
            "lease_owner": "run-concurrent",
        }
        self._write_json(self.root / "state.json", disk_state)

        stale_writer = runtime_state.default_state()
        stale_writer["queue"]["events"]["evt-original"] = {
            "status": "queued",
            "attempt_count": 0,
        }
        runtime_state.save_runtime_state(self.config, stale_writer)

        persisted = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(
            set(persisted["queue"]["events"]),
            {"evt-original", "evt-concurrent"},
        )
        self.assertEqual(
            persisted["queue"]["events"]["evt-concurrent"]["status"],
            "started",
        )

    def test_save_does_not_resurrect_trimmed_terminal_worker_history(self) -> None:
        self.config["supervisor"] = {"max_worker_history": 2}
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")
        disk_state = runtime_state.default_state()
        for index in range(5):
            disk_state["workers"][f"run-{index}"] = {
                "run_id": f"run-{index}",
                "status": "completed",
                "last_event_at": f"2026-08-08T10:0{index}:00Z",
            }
        self._write_json(self.root / "state.json", disk_state)

        singleton_state = runtime_state.default_state()
        singleton_state["workers"] = {
            "run-3": disk_state["workers"]["run-3"],
            "run-4": disk_state["workers"]["run-4"],
        }

        runtime_state.save_runtime_state(self.config, singleton_state)
        persisted = json.loads((self.root / "state.json").read_text(encoding="utf-8"))

        self.assertEqual(set(persisted["workers"]), {"run-3", "run-4"})
        self.assertEqual(set(singleton_state["workers"]), {"run-3", "run-4"})

    def test_save_retains_concurrent_active_worker_while_compacting_history(self) -> None:
        self.config["supervisor"] = {"max_worker_history": 2}
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")
        disk_state = runtime_state.default_state()
        disk_state["workers"] = {
            "run-old": {
                "run_id": "run-old",
                "status": "completed",
                "last_event_at": "2026-08-08T10:00:00Z",
            },
            "run-concurrent": {
                "run_id": "run-concurrent",
                "status": "running",
                "last_event_at": "2026-08-08T10:01:00Z",
            },
        }
        self._write_json(self.root / "state.json", disk_state)

        stale_writer = runtime_state.default_state()
        stale_writer["workers"]["run-new"] = {
            "run_id": "run-new",
            "status": "completed",
            "last_event_at": "2026-08-08T10:02:00Z",
        }

        runtime_state.save_runtime_state(self.config, stale_writer)
        persisted = json.loads((self.root / "state.json").read_text(encoding="utf-8"))

        self.assertEqual(set(persisted["workers"]), {"run-concurrent", "run-new"})
        self.assertEqual(persisted["workers"]["run-concurrent"]["status"], "running")

    def test_equal_cursor_revision_prefers_durable_disk_snapshot(self) -> None:
        disk_state = runtime_state.default_state()
        disk_state["ready_dispatcher"] = {
            "dispatch_cursor": 17,
            "dispatch_cursor_revision": 42,
            "dispatch_cursor_updated_at": "2026-07-31T12:00:00Z",
        }
        auxiliary_state = runtime_state.default_state()
        auxiliary_state["ready_dispatcher"] = {
            "dispatch_cursor": 3,
            "dispatch_cursor_revision": 42,
            "dispatch_cursor_updated_at": "2099-12-31T23:59:59Z",
        }

        merged = runtime_state.merge_runtime_states(disk_state, auxiliary_state)

        self.assertEqual(merged["ready_dispatcher"]["dispatch_cursor"], 17)
        self.assertEqual(
            merged["ready_dispatcher"]["dispatch_cursor_revision"],
            42,
        )

    def test_malformed_revision_and_future_timestamp_cannot_pin_cursor(self) -> None:
        disk_state = runtime_state.default_state()
        disk_state["ready_dispatcher"] = {
            "dispatch_cursor": 17,
            "dispatch_cursor_revision": "not-a-revision",
            "dispatch_cursor_updated_at": "2099-12-31T23:59:59Z",
        }
        valid_state = runtime_state.default_state()
        valid_state["ready_dispatcher"] = {
            "dispatch_cursor": 18,
            "dispatch_cursor_revision": 1,
            "dispatch_cursor_updated_at": "2026-07-31T12:00:00Z",
        }

        merged = runtime_state.merge_runtime_states(disk_state, valid_state)

        self.assertEqual(merged["ready_dispatcher"]["dispatch_cursor"], 18)
        self.assertEqual(
            merged["ready_dispatcher"]["dispatch_cursor_revision"],
            1,
        )


class QueueCustodyRuleTests(unittest.TestCase):
    """The one queue custody rule, over what the real writers leave on a record."""

    OLD = {"run_id": "run-old", "queue_event_id": "evt-1", "status": "running", "attempt_count": 1}
    FRESH = {"run_id": "run-new", "queue_event_id": "evt-1", "status": "running", "attempt_count": 2}

    def _moved(self, record: dict, worker: dict, *others: dict) -> bool:
        workers = {run["run_id"]: run for run in (worker, *others)}
        state = {"workers": workers, "queue": {"events": {"evt-1": record}}}
        return runtime_state.queue_event_moved_from_worker(state, worker)

    def _bound(self, run_id: str = "run-old") -> dict:
        return {
            "status": "started",
            "attempt_count": 1,
            "last_attempt_at": "2026-11-05T00:00:00Z",
            "run_id": run_id,
            "lease_owner": run_id,
            "processed_at": "2026-11-05T00:00:00Z",
        }

    def _reset(self, record: dict) -> dict:
        runtime_state._reset_queue_record_for_redispatch(record, reason="redispatch")
        return record

    def test_bound_run_holds_and_every_other_run_does_not(self) -> None:
        self.assertFalse(self._moved(self._bound(), self.OLD))
        self.assertTrue(self._moved(self._bound("run-9"), self.OLD))
        self.assertTrue(self._moved({**self._bound(), "lease_owner": "run-9"}, self.OLD))
        self.assertTrue(self._moved({**self._bound(), "run_id": "run-9"}, self.OLD))

    def test_event_without_a_record_or_a_run_that_names_none_is_not_moved(self) -> None:
        self.assertFalse(self._moved(self._bound(), {"run_id": "x"}))
        state = {"workers": {}, "queue": {"events": {}}}
        self.assertFalse(runtime_state.queue_event_moved_from_worker(state, self.OLD))

    def test_reset_takes_the_event_from_every_run_that_names_it(self) -> None:
        record = self._reset(self._bound())
        self.assertEqual(record["status"], "queued")
        for dropped in ("run_id", "lease_owner", "processed_at", "last_attempt_at"):
            self.assertNotIn(dropped, record)
        self.assertTrue(self._moved(record, self.OLD))
        self.assertTrue(self._moved(record, self.FRESH))

    def test_reset_persisted_by_an_older_supervisor_still_holds(self) -> None:
        record = {
            "status": "queued",
            "attempt_count": 1,
            "run_id": "run-old",
            "last_attempt_at": "2026-11-05T00:00:00Z",
            "requeued_at": "2026-11-05T00:00:01Z",
        }
        self.assertTrue(self._moved(record, self.OLD))

    def _attempted_after_reset(self) -> dict:
        record = self._reset(self._bound())
        record.update(attempt_count=2, last_attempt_at=record["requeued_at"])
        return record

    def test_launch_between_its_save_and_its_binding_holds_and_the_old_run_does_not(self) -> None:
        never_reset = {"status": "started", "attempt_count": 1, "last_attempt_at": "2026-11-05T00:00:00Z"}
        self.assertFalse(self._moved(never_reset, self.OLD))
        record = self._attempted_after_reset()
        self.assertFalse(self._moved(record, self.FRESH))
        self.assertTrue(self._moved(record, self.OLD))

    def test_retry_child_is_not_mistaken_for_the_new_attempt(self) -> None:
        # A child counts its own attempts, so it can land on the new attempt's number.
        child = {**self.FRESH, "run_id": "run-child", "parent_run_id": "run-old"}
        self.assertTrue(self._moved(self._attempted_after_reset(), child, self.OLD))

    def test_lineage_holds_across_generations_in_both_directions(self) -> None:
        parent = {**self.OLD, "status": "retried", "superseded_by_run_id": "run-child"}
        child = {**self.FRESH, "run_id": "run-child", "parent_run_id": "run-old"}
        record = self._bound()
        self.assertFalse(self._moved(record, child, parent))
        record["lease_owner"] = "run-child"
        self.assertFalse(self._moved(record, child, parent))
        self.assertFalse(self._moved(record, parent, child))
        # The first run may be gone from history; its child still names it.
        self.assertFalse(self._moved(record, child))
        self.assertTrue(self._moved(self._reset(record), child, parent))

    def test_run_on_another_event_does_not_extend_the_lineage(self) -> None:
        other = {"run_id": "other", "queue_event_id": "evt-2", "parent_run_id": "run-old"}
        child = {**self.FRESH, "run_id": "run-child", "parent_run_id": "other"}
        self.assertTrue(self._moved(self._bound(), child, other, self.OLD))

    def test_cycle_in_run_links_terminates(self) -> None:
        one = {"run_id": "one", "queue_event_id": "evt-1", "parent_run_id": "two"}
        two = {"run_id": "two", "queue_event_id": "evt-1", "parent_run_id": "one"}
        self.assertTrue(self._moved(self._bound("run-9"), one, two))


class QueueCustodyPersistenceTests(unittest.TestCase):
    """Reset and moved events through the real load, rebuild, merge and save."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        root = Path(self.tmpdir.name)
        self.config = {"paths": {"state_file": str(root / "state.json"), "event_queue": str(root / "queue.jsonl")}}
        runtime_state.enqueue_event(
            self.config,
            {"event_id": "evt-1", "target_agent": "claude", "provider": "claude", "reason": "test", "message": "go"},
        )

    def _worker(self, status: str, run_id: str = "run-old", **fields: object) -> dict:
        return {"run_id": run_id, "queue_event_id": "evt-1", "status": status, "attempt_count": 1, **fields}

    def _bound_state(self, status: str = "running") -> dict:
        return {
            "workers": {"run-old": self._worker(status)},
            "queue": {
                "events": {
                    "evt-1": {
                        "status": "started",
                        "attempt_count": 1,
                        "last_attempt_at": "2026-11-05T00:00:00Z",
                        "run_id": "run-old",
                        "lease_owner": "run-old",
                        "processed_at": "2026-11-05T00:00:00Z",
                    }
                }
            },
        }

    def _record(self) -> dict:
        return runtime_state.load_runtime_state(self.config)["queue"]["events"]["evt-1"]

    def test_reset_survives_reload_whatever_the_old_run_became(self) -> None:
        for status in ("running", "retry_backoff", "waiting_approval", "manual_pending", "failed", "completed", "retried"):
            with self.subTest(status):
                state = self._bound_state(status)
                runtime_state.save_runtime_state(self.config, state)
                runtime_state._reset_queue_record_for_redispatch(state["queue"]["events"]["evt-1"], reason="redispatch")
                runtime_state.save_runtime_state(self.config, state)
                self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "queued")
                record = self._record()
                self.assertEqual(record["status"], "queued")
                self.assertNotIn("lease_owner", record)
                self.assertNotIn("run_id", record)
                self.assertEqual(self._record(), record, "reload must be stable")
                Path(self.config["paths"]["state_file"]).unlink()

    def test_stale_writer_cannot_undo_a_reset_on_disk(self) -> None:
        stale = self._bound_state()
        runtime_state.save_runtime_state(self.config, deepcopy(stale))
        fresh = runtime_state.load_runtime_state(self.config)
        runtime_state._reset_queue_record_for_redispatch(fresh["queue"]["events"]["evt-1"], reason="redispatch")
        runtime_state.save_runtime_state(self.config, fresh)
        runtime_state.save_runtime_state(self.config, stale)
        self.assertEqual(stale["queue"]["events"]["evt-1"]["status"], "queued")
        record = self._record()
        self.assertEqual(record["status"], "queued")
        self.assertNotIn("lease_owner", record)

    def test_merge_takes_the_newer_reset_whole_from_either_side(self) -> None:
        bound = self._bound_state()["queue"]["events"]["evt-1"]
        reset = deepcopy(bound)
        runtime_state._reset_queue_record_for_redispatch(reset, reason="redispatch")
        self.assertEqual(runtime_state._merge_queue_record(bound, reset), reset)
        self.assertEqual(runtime_state._merge_queue_record(reset, bound), reset)

    def _save_both_orders(self, current: dict, stale: dict, workers: dict | None = None) -> dict:
        """Both records through the real locked save, each writing last from a clean file."""
        outcomes = {}
        for name, writers in (("stale writes last", (current, stale)), ("current writes last", (stale, current))):
            state_file = Path(self.config["paths"]["state_file"])
            state_file.unlink(missing_ok=True)
            for record in writers:
                state = {"workers": deepcopy(workers or {}), "queue": {"events": {"evt-1": deepcopy(record)}}}
                runtime_state.save_runtime_state(self.config, state)
            outcomes[name] = self._record()
        return outcomes

    def test_late_completion_from_a_pre_reset_snapshot_does_not_undo_the_reset(self) -> None:
        reset = {"status": "queued", "attempt_count": 4, "requeued_at": "2026-11-05T00:00:05Z", "requeue_reason": "redispatch"}
        stale_shapes = {
            "older reset": {"requeued_at": "2026-11-05T00:00:01Z", "last_attempt_at": "2026-11-05T00:00:02Z"},
            "no reset": {"last_attempt_at": "2026-11-05T00:00:02Z"},
        }
        for name, facts in stale_shapes.items():
            completed = {
                **facts,
                "status": "completed",
                "attempt_count": 4,
                "run_id": "old-run",
                "lease_owner": "old-run",
                "processed_at": "2026-11-05T00:00:09Z",
            }
            for order, record in self._save_both_orders(reset, completed).items():
                with self.subTest(name, order=order):
                    self.assertEqual(record, reset)

    def test_second_reset_in_the_same_second_is_not_lost_to_rank(self) -> None:
        second = {"status": "queued", "attempt_count": 5, "requeued_at": "2026-11-05T00:00:05Z", "requeue_reason": "second"}
        attempted = {
            "status": "started",
            "attempt_count": 5,
            "requeued_at": "2026-11-05T00:00:05Z",
            "last_attempt_at": "2026-11-05T00:00:05Z",
            "run_id": "previous-attempt",
            "lease_owner": "previous-attempt",
            "processed_at": "2026-11-05T00:00:05Z",
        }
        for order, record in self._save_both_orders(second, attempted).items():
            with self.subTest(order=order):
                self.assertEqual(record, second)

    def test_stale_completed_attempt_does_not_replace_a_newer_attempt_on_the_same_marker(self) -> None:
        marker = "2026-11-05T00:00:05Z"
        newer = {
            "status": "started",
            "attempt_count": 6,
            "requeued_at": marker,
            "last_attempt_at": "2026-11-05T00:00:06Z",
            "run_id": "fresh-run-6",
            "lease_owner": "fresh-run-6",
            "processed_at": "2026-11-05T00:00:06Z",
        }
        stale = {
            "status": "completed",
            "attempt_count": 5,
            "requeued_at": marker,
            "last_attempt_at": marker,
            "run_id": "old-run-5",
            "lease_owner": "old-run-5",
            "processed_at": "2026-11-05T00:00:09Z",
        }
        workers = {
            "old-run-5": self._worker("completed", "old-run-5", attempt_count=5),
            "fresh-run-6": self._worker("running", "fresh-run-6", attempt_count=6),
        }
        for order, record in self._save_both_orders(newer, stale, workers).items():
            with self.subTest(order=order):
                self.assertEqual(record, newer)

    def test_stale_pending_reset_does_not_roll_back_a_later_pending_reset(self) -> None:
        marker = "2026-11-05T00:00:05Z"
        later = {"status": "queued", "attempt_count": 5, "requeued_at": marker, "requeue_reason": "second"}
        stale = {"status": "queued", "attempt_count": 4, "requeued_at": marker, "requeue_reason": "first"}
        for order, record in self._save_both_orders(later, stale).items():
            with self.subTest(order=order):
                self.assertEqual(record, later)

    def test_newer_reset_beats_a_snapshot_saved_mid_attempt_with_a_higher_count(self) -> None:
        """A cooldown rolls its tentative attempt back, so a later reset can hold a lower count."""
        reset = {"status": "queued", "attempt_count": 4, "requeued_at": "2026-11-05T00:00:05Z", "requeue_reason": "later"}
        for name, facts in (("older marker", {"requeued_at": "2026-11-05T00:00:01Z"}), ("no marker", {})):
            mid_attempt = {**facts, "status": "started", "attempt_count": 5, "last_attempt_at": "2026-11-05T00:00:02Z"}
            for order, record in self._save_both_orders(reset, mid_attempt).items():
                with self.subTest(name, order=order):
                    self.assertEqual(record, reset)

    def test_same_attempt_on_the_same_marker_still_keeps_its_furthest_transition(self) -> None:
        marker = "2026-11-05T00:00:05Z"
        started = {
            "status": "started",
            "attempt_count": 5,
            "requeued_at": marker,
            "last_attempt_at": marker,
            "run_id": "run-5",
            "lease_owner": "run-5",
        }
        completed = {**started, "status": "completed", "processed_at": "2026-11-05T00:00:09Z"}
        for order, record in self._save_both_orders(completed, started).items():
            with self.subTest(order=order):
                self.assertEqual(record["status"], "completed")

    def test_attempt_answering_the_same_reset_is_kept(self) -> None:
        """The attempt's own increment is what tells it from a record the reset cleared."""
        reset = {"status": "queued", "attempt_count": 4, "requeued_at": "2026-11-05T00:00:05Z"}
        attempt = {
            **reset,
            "status": "started",
            "attempt_count": 5,
            "last_attempt_at": "2026-11-05T00:00:05Z",
            "run_id": "run-new",
            "lease_owner": "run-new",
            "processed_at": "2026-11-05T00:00:06Z",
        }
        for order, record in self._save_both_orders(reset, attempt).items():
            with self.subTest(order=order):
                self.assertEqual((record["status"], record["lease_owner"], record["attempt_count"]), ("started", "run-new", 5))

    def test_merge_without_a_reset_keeps_the_furthest_transition(self) -> None:
        started = {"status": "started", "lease_owner": "run-new"}
        self.assertEqual(runtime_state._merge_queue_record(started, {"status": "queued"})["status"], "started")
        self.assertEqual(runtime_state._merge_queue_record({"status": "completed"}, started)["status"], "completed")
        self.assertEqual(runtime_state._merge_queue_record(started, {"status": "failed"})["status"], "failed")

    def test_event_moved_to_another_run_is_decided_by_that_run_alone(self) -> None:
        state = self._bound_state("failed")
        state["workers"]["run-new"] = self._worker("running", "run-new", attempt_count=2)
        state["queue"]["events"]["evt-1"].update(run_id="run-new", lease_owner="run-new")
        runtime_state.save_runtime_state(self.config, state)
        record = self._record()
        self.assertEqual((record["status"], record["lease_owner"]), ("started", "run-new"))
        self.assertNotIn("error", record)

        state["workers"]["run-new"]["status"] = "completed"
        runtime_state.save_runtime_state(self.config, state)
        self.assertEqual(self._record()["status"], "completed")

    def test_ordinary_rebuild_outcomes_are_preserved(self) -> None:
        for status, expected in (
            ("running", "started"),
            ("waiting_approval", "manual_pending"),
            ("failed", "failed"),
            ("completed", "completed"),
        ):
            with self.subTest(status):
                state = self._bound_state(status)
                state["workers"]["run-old"]["last_error"] = "boom"
                runtime_state.save_runtime_state(self.config, state)
                self.assertEqual(self._record()["status"], expected)
                Path(self.config["paths"]["state_file"]).unlink()

    def test_launch_saved_before_its_binding_is_rebuilt_as_started(self) -> None:
        state = {
            "workers": {"run-new": self._worker("running", "run-new")},
            "queue": {"events": {"evt-1": {"status": "queued", "attempt_count": 1, "last_attempt_at": "2026-11-05T00:00:00Z"}}},
        }
        runtime_state.save_runtime_state(self.config, state)
        self.assertEqual(self._record()["status"], "started")


class HandoffEvidenceRetentionTests(settlement_paths.OwnerReviewHandoffReturnTests):
    """An unsettled handoff survives reloads, history pressure and other writers.

    The scenario (real checkout, board, seal and lease gate) is the settlement
    suite's own; its cases are not repeated here. These drive whole supervisor
    cycles from the state file back to the state file.
    """

    locals().update(dict.fromkeys(filter(lambda name: name.startswith("test_"), dir(settlement_paths.OwnerReviewHandoffReturnTests))))

    def setUp(self) -> None:
        super().setUp()
        self.config["supervisor"] = {"max_worker_history": 200}
        self.config["schema"].update(
            status_field="status", artifacts_field="artifacts", next_field="next", last_update_field="last_update"
        )
        self.others: list[dict] = []
        if not hasattr(self, "_live_processes"):
            self._live_processes: dict[int, subprocess.Popen] = {}

    # -- fixture ---------------------------------------------------------

    def _write_board(self, **changes) -> None:
        super()._write_board(**changes)
        board = json.loads(self.board.read_text(encoding="utf-8"))
        board["tasks"].extend(getattr(self, "others", []))
        self.board.write_text(json.dumps(board), encoding="utf-8")

    def _persist(self, state: dict) -> None:
        """What an earlier process left on disk, events included."""
        events = [
            {"event_id": event_id, "task_id": self.TASK_ID, "target_agent": "claude", "provider": "claude",
             "reason": "owned_in_progress_dispatch", "message": "go", "metadata": {}}
            for event_id in state["queue"]["events"]
        ]
        self.seeded = {event["event_id"] for event in events}
        (self.root / "event-queue.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
        (self.root / "runtime-state.json").write_text(json.dumps(state), encoding="utf-8")

    def _saved(self) -> dict:
        return json.loads((self.root / "runtime-state.json").read_text(encoding="utf-8"))

    def _tick(self, *, watch: bool = False, boot: bool = False, after_load=None) -> dict:
        """One real cycle; only provider launches and unrelated stages are stubbed."""
        self.config["events"] = {"enqueue_runtime_events": watch}
        stubs = {
            "write_supervisor_pid": None,
            "continue_or_skip_empty": None,
            "sync_coordination_files": False,
            "auto_materialize_discussion_planning": False,
            "discussion_planning_is_active": False,
            "reconcile_capacity_controller": False,
            "check_control_plane": False,
            "consume_human_continuation_approvals": False,
            "process_queue": False,
            "sync_github_bus": False,
            "check_branch_drift": False,
            "prune_orphan_worktrees": False,
            "maintain_worker_scratch": False,
            "maybe_auto_commit_archive": False,
            "refresh_dashboard_runtime_artifacts": None,
            "log_runtime_summary": None,
            "runtime_provenance": {"code_sha": "fixture", "config_digest": "fixture"},
            "loaded_runtime_provenance": {"code_sha": "fixture", "config_digest": "fixture"},
            "resolve_task_progress_head": self.head,
            "scan_live_worker_pids_by_agent": {},
            "agent_auto_dispatch_block_reason": None,
        }
        hooks = [after_load] if after_load else []

        def planning_state():
            # run_once asks for this between its first load and its first save.
            if hooks:
                hooks.pop()()

        with contextlib.ExitStack() as stack:
            for name, value in stubs.items():
                stack.enter_context(mock.patch.object(supervisor, name, return_value=value))
            stack.enter_context(mock.patch.object(supervisor, "load_discussion_planning_state", side_effect=planning_state))
            stack.enter_context(mock.patch.object(supervisor, "_BOOT_RECONCILED", not boot))
            stack.enter_context(
                mock.patch.object(supervisor.release_lease_integration, "process_release_lease_issuance", return_value=False)
            )
            # Asks this repository, not the fixture's, about a commit it never had.
            stack.enter_context(mock.patch.object(supervisor.runtime_ai_status, "is_approved_head_satisfied", return_value=True))
            supervisor.run_once(self.config, watch=watch, once=True)
        self.assertEqual(hooks, [])
        saved = self._saved()
        self.assertNotIn("_read_base", saved)
        return saved

    def _dispatched(self) -> list[tuple[str, str]]:
        """Owner dispatches these cycles queued themselves, without the events the fixture seeded."""
        events = runtime_state.load_event_queue(self.config)
        return [
            (event["target_agent"], event["reason"])
            for event in events
            if event["reason"] == "owned_in_progress_dispatch" and event["event_id"] not in self.seeded
        ]

    def _cleanup_process(self, process: subprocess.Popen) -> int | None:
        self._live_processes.pop(process.pid, None)
        try:
            if process.stdin is not None:
                process.stdin.close()
        except OSError:
            pass
        if process.poll() is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            try:
                return process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                return process.wait(timeout=10)
        return process.returncode

    def _live_process(self, *, cwd: Path | None = None) -> int:
        process = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            cwd=cwd or self.root,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._live_processes[process.pid] = process
        self.addCleanup(self._cleanup_process, process)
        return process.pid

    def _terminate_live_process(self, pid: int) -> int | None:
        process = self._live_processes.get(pid)
        self.assertIsNotNone(process, f"expected tracked live process for pid={pid}")
        return self._cleanup_process(process)

    def _live_runs(self, state: dict, count: int) -> set[str]:
        """Really running workers of other cards, which alone exceed the history budget."""
        for index in range(count):
            run_id, event_id, task_id = f"live-{index}", f"evt-live-{index}", f"T-LIVE-{index}"
            self.others.append({"id": task_id, "title": task_id, "status": "in_progress", "owner": "Codex", "reviewer": "Claude"})
            state["workers"][run_id] = {
                "run_id": run_id, "status": "running", "task_id": task_id, "provider": "codex",
                "agent_id": "codex", "logical_agent_id": "codex", "queue_event_id": event_id, "pid": self._live_process(),
                "started_at": self._ago(60), "last_event_at": self._ago(30), "last_heartbeat_at": self._ago(0),
                "request_snapshot": {"reason": "owned_in_progress_dispatch", "metadata": {"task": self.others[-1]}},
            }
            state["queue"]["events"][event_id] = {"status": "started", "run_id": run_id, "lease_owner": run_id}
        self._write_board()
        return {f"live-{index}" for index in range(count)}

    def _responsibility(self) -> dict:
        """The card without what an ordinary dispatch pass may annotate."""
        return {key: value for key, value in self._card().items() if key not in {"next", "last_update", "priority"}}

    def _assert_never_returned(self, before: dict) -> None:
        self.assertEqual(self._responsibility(), before)
        self.assertEqual(self._activity("worker_handoff_seal_rejected"), [])
        self.assertEqual(self._dispatched(), [])

    # -- returned once ---------------------------------------------------

    def test_sealed_review_comes_back_once_however_the_state_is_reloaded(self) -> None:
        for name, watch, event_pruned, boot in (
            ("ordinary", False, False, False),
            ("event watch", True, False, False),
            ("event cleared", False, True, False),
            ("event watch, event cleared, restarted", True, True, True),
        ):
            with self.subTest(name):
                self.setUp()
                state, _run = self._superseded_by_an_older_poll()
                if event_pruned:
                    del state["queue"]["events"]["evt-1"]
                self._persist(state)
                saved = self._tick(watch=watch, boot=boot)
                self._assert_returned_once(saved)
                self.assertEqual(self._card()["handoff_seal"]["reason"], "owner_dirty")
                self.assertEqual(self._card()["handoff_seal"]["status"], "rejected")
                self.assertEqual(
                    saved["worker_worktrees"]["handoff_blocks"][self.TASK_ID]["head_sha"],
                    self.head,
                )
                returned = self._responsibility()
                for later_boot in (False, True):
                    saved = self._tick(watch=watch, boot=later_boot)
                self._assert_returned_once(saved)
                self.assertEqual(self._responsibility(), returned)
                self.assertFalse(self._reviewer_lease(saved)[0])

                # Coming back is not a dispatch: the Supervisor still has to answer the receipt.
                self.assertEqual(self._dispatched(), [])
                answered = json.loads(self.board.read_text(encoding="utf-8"))
                answered["tasks"][0]["supervisor_retry"] = "run-1"
                self.board.write_text(json.dumps(answered), encoding="utf-8")
                self._tick(watch=watch)
                self.assertEqual(self._dispatched(), [("claude", "owned_in_progress_dispatch")])
                self.assertTrue(self._owner_lease(self._saved())[0])

    def test_owner_found_dead_after_its_event_was_cleared_is_reaped_and_returned_once(self) -> None:
        self._leave_unsubmitted_work()
        state = self._state(self._run())
        del state["queue"]["events"]["evt-1"]
        self._persist(state)
        for _ in range(3):
            saved = self._tick()
        self._assert_returned_once(saved)
        self.assertEqual(len(self._activity("worker_reaped")), 1)

    def test_live_runs_filling_the_history_cost_neither_the_author_nor_its_outcome(self) -> None:
        for name, watch in itertools.product(("already superseded", "found dead in this cycle"), (False, True)):
            with self.subTest(name, watch=watch):
                self.setUp()
                if name == "already superseded":
                    state, _run = self._superseded_by_an_older_poll()
                else:
                    self._leave_unsubmitted_work()
                    state = self._state(self._run())
                live = self._live_runs(state, 3)
                self.config["supervisor"]["max_worker_history"] = 2
                self._persist(state)
                for _ in range(2):
                    saved = self._tick(watch=watch)
                self.assertEqual(self._card()["status"], "in_progress")
                self.assertEqual(len(self._activity("worker_handoff_seal_rejected")), 1)
                self.assertEqual(len(self._activity("worker_handoff_rejected")), 1)
                streak = saved["provider_guardrails"]["task_failure_streaks"][f"{self.TASK_ID}:claude"]
                self.assertEqual((streak["failure_id"], streak["count"]), ("run-1", 1))
                self.assertEqual(self._dispatched(), [])
                # Every live run stays; the judged author is ordinary history again.
                self.assertEqual(set(saved["workers"]), live)
                self.assertEqual({run["status"] for run in saved["workers"].values()}, {"running"})

    # -- kept in review --------------------------------------------------

    def test_an_outdated_author_is_not_taken_for_the_newest_one(self) -> None:
        """The newer run carries no ``last_event_at``, so history dropped it and kept the author."""
        later = {"queue_event_id": "evt-2", "exit_code": 1}
        cases = {
            "newer": {**later, "status": "failed", "started_at": self._ago(5)},
            "start not recorded": {**later, "status": "failed", "started_at": None},
            "parked with neither event nor approval": {**later, "status": "waiting_approval", "started_at": self._ago(5)},
        }
        for name, fields in cases.items():
            with self.subTest(name):
                self.setUp()
                state, run = self._superseded_by_an_older_poll()
                run["last_event_at"] = self._ago(1)
                state["workers"]["run-2"] = self._run(run_id="run-2", **fields)
                state["workers"].update(
                    {f"old-{n}": {"run_id": f"old-{n}", "task_id": "T-OLD", "status": "completed", "last_event_at": self._ago(900)} for n in range(4)}
                )
                self.config["supervisor"]["max_worker_history"] = 1
                self._persist(state)
                before = self._responsibility()
                for watch in (False, True, True):
                    saved = self._tick(watch=watch)
                    self._assert_never_returned(before)
                self.assertEqual(saved["workers"]["run-1"]["handoff_return_refusal"], "newer_owner_run")
                self.assertEqual(set(saved["workers"]), {"run-1", "run-2"})
                self.assertNotIn(saved["workers"]["run-2"]["status"], runtime_state.ACTIVE_WORKER_STATUSES)
                self.assertFalse(self._reviewer_lease(saved)[0])

    def test_a_parked_run_without_event_or_approval_keeps_its_slot_until_its_process_exits(self) -> None:
        """Losing both anchors does not stop a process, so it must not free the slot either."""
        owner = {}
        reviewer = {
            "agent_id": "codex", "logical_agent_id": "codex", "provider": "codex",
            "request_snapshot": {"reason": "review_ready_dispatch", "metadata": {"task": self._card()}},
        }
        process_variants = {
            "waiting_approval": ("pid", "child_pid", "tracked_writer_pids"),
            "suspended_approval": ("pid", "child_pid", "tracked_writer_pids", "metadata_tracked_writer_pids"),
            "manual_pending": ("pid", "child_pid", "tracked_writer_pids"),
        }
        for (lane, fields), (status, variants) in itertools.product(
            (("owner", owner), ("reviewer", reviewer)),
            process_variants.items(),
        ):
            for process_kind in variants:
                with self.subTest(lane, status=status, process=process_kind):
                    self.setUp()
                    state, _run = self._superseded_by_an_older_poll()
                    pid = self._live_process()
                    process_fields: dict = {"pid": None}
                    if process_kind == "pid":
                        process_fields["pid"] = pid
                    elif process_kind == "child_pid":
                        process_fields["child_pid"] = pid
                    elif process_kind == "tracked_writer_pids":
                        process_fields["tracked_writer_pids"] = [pid]
                    elif process_kind == "metadata_tracked_writer_pids":
                        process_fields["metadata"] = {"tracked_writer_pids": [pid]}
                    state["workers"]["run-2"] = self._run(**{
                        "run_id": "run-2", "status": status, "queue_event_id": "evt-gone",
                        "started_at": self._ago(5), "last_heartbeat_at": self._ago(0),
                        "runner_status": "running", "exit_code": None, "runner_signal": None,
                        **fields,
                        **process_fields,
                    })
                    self._persist(state)
                    before = self._responsibility()
                    for watch, boot in ((False, False), (True, False), (False, True), (True, True)):
                        saved = self._tick(watch=watch, boot=boot)
                        self.assertIsNone(self._live_processes[pid].poll())
                        self.assertTrue(supervisor.pid_is_alive(pid))
                        self.assertIn(saved["workers"]["run-2"]["status"], runtime_state.ACTIVE_WORKER_STATUSES)
                        if process_kind != "pid":
                            self.assertEqual(saved["workers"]["run-2"]["status"], status)
                            self.assertEqual(self._activity("worker_failed"), [])
                            self.assertEqual(self._activity("worker_reaped"), [])
                        self.assertTrue(supervisor.worker_counts_as_active_capacity(self.config, saved["workers"]["run-2"]))
                        self.assertEqual(
                            saved["worker_worktrees"]["handoff_blocks"][self.TASK_ID]["source_run_id"],
                            "run-1",
                        )
                        self._assert_never_returned(before)

                    self.assertIsNone(self._live_processes[pid].poll())
                    exit_code = self._terminate_live_process(pid)
                    self.assertIsNotNone(exit_code)
                    self.assertFalse(supervisor.pid_is_alive(pid))
                    for _ in range(2):
                        saved = self._tick()
                    self.assertFalse(
                        supervisor.worker_counts_as_active_capacity(self.config, saved["workers"].get("run-2", {}))
                    )
                    if lane == "reviewer":
                        self._assert_returned_once(saved, "run-1")
                    else:
                        # It still proves that the sealed author was not the last one.
                        self.assertIn("run-2", saved["workers"])
                        self._assert_never_returned(before)
                    self.assertEqual(self._dispatched(), [])

    def test_parked_runs_with_live_writers_and_queue_event_settle_once_after_exit(self) -> None:
        """Owner and reviewer parked runs keep their slot until writers exit, then settle once."""
        owner = {}
        reviewer = {
            "agent_id": "codex", "logical_agent_id": "codex", "provider": "codex",
            "request_snapshot": {"reason": "review_ready_dispatch", "metadata": {"task": self._card()}},
        }
        process_variants = {
            "waiting_approval": ("child_pid", "tracked_writer_pids"),
            "suspended_approval": ("child_pid", "tracked_writer_pids", "metadata_tracked_writer_pids"),
            "manual_pending": ("child_pid", "tracked_writer_pids"),
        }
        for (lane, fields), (status, variants) in itertools.product(
            (("owner", owner), ("reviewer", reviewer)),
            process_variants.items(),
        ):
            for process_kind in variants:
                with self.subTest(lane=lane, status=status, process=process_kind):
                    self.setUp()
                    state, _run = self._superseded_by_an_older_poll()
                    pid = self._live_process()
                    process_fields: dict = {"pid": None}
                    if process_kind == "child_pid":
                        process_fields["child_pid"] = pid
                    elif process_kind == "tracked_writer_pids":
                        process_fields["tracked_writer_pids"] = [pid]
                    elif process_kind == "metadata_tracked_writer_pids":
                        process_fields["metadata"] = {"tracked_writer_pids": [pid]}
                    state["workers"]["run-2"] = self._run(**{
                        "run_id": "run-2", "status": status, "queue_event_id": "evt-2",
                        "started_at": self._ago(5), "last_heartbeat_at": self._ago(0),
                        "runner_status": "running", "exit_code": None, "runner_signal": None,
                        **fields,
                        **process_fields,
                    })
                    state["queue"]["events"]["evt-2"] = {
                        "status": "manual_pending", "run_id": "run-2", "lease_owner": "run-2",
                    }
                    self._persist(state)
                    before = self._responsibility()
                    for watch, boot in ((False, False), (True, False), (False, True)):
                        saved = self._tick(watch=watch, boot=boot)
                        self.assertIsNone(self._live_processes[pid].poll())
                        self.assertTrue(supervisor.pid_is_alive(pid))
                        self.assertEqual(saved["workers"]["run-2"]["status"], status)
                        self.assertTrue(supervisor.worker_counts_as_active_capacity(self.config, saved["workers"]["run-2"]))
                        self.assertEqual(self._activity("worker_failed"), [])
                        self.assertEqual(self._activity("worker_reaped"), [])
                        self._assert_never_returned(before)

                    self.assertIsNone(self._live_processes[pid].poll())
                    exit_code = self._terminate_live_process(pid)
                    self.assertIsNotNone(exit_code)
                    self.assertFalse(supervisor.pid_is_alive(pid))
                    if lane == "reviewer" and status == "manual_pending":
                        # An active queue event keeps a dead manual_pending reviewer parked.
                        for _ in range(2):
                            saved = self._tick()
                        self.assertEqual(saved["workers"]["run-2"]["status"], "manual_pending")
                        self.assertTrue(supervisor.worker_counts_as_active_capacity(self.config, saved["workers"]["run-2"]))
                        self._assert_never_returned(before)
                        # Removing the queue event releases capacity and lets run-1 return once.
                        queue_path = self.root / "event-queue.jsonl"
                        kept_events = [
                            line for line in queue_path.read_text(encoding="utf-8").splitlines()
                            if json.loads(line)["event_id"] != "evt-2"
                        ]
                        queue_path.write_text("".join(line + "\n" for line in kept_events), encoding="utf-8")
                        for _ in range(2):
                            saved = self._tick()
                        self.assertFalse(
                            supervisor.worker_counts_as_active_capacity(self.config, saved["workers"].get("run-2", {}))
                        )
                        self._assert_returned_once(saved, "run-1")
                    elif lane == "reviewer":
                        for _ in range(3 if process_kind == "child_pid" else 2):
                            saved = self._tick()
                        self.assertEqual(saved["workers"]["run-2"]["status"], "failed")
                        expected_error = (
                            "Approval state disappeared before the worker could resume."
                            if status == "waiting_approval"
                            else "Approval state disappeared before the suspended worker could resume."
                        )
                        self.assertEqual(saved["workers"]["run-2"]["last_error"], expected_error)
                        self.assertEqual(len(self._activity("worker_failed")), 1)
                        self.assertFalse(
                            supervisor.worker_counts_as_active_capacity(self.config, saved["workers"]["run-2"])
                        )
                        self._assert_returned_once(saved, "run-1")
                    else:
                        for _ in range(2):
                            saved = self._tick()
                        self.assertFalse(
                            supervisor.worker_counts_as_active_capacity(self.config, saved["workers"]["run-2"])
                        )
                        self.assertIn("run-2", saved["workers"])
                        # The newer owner run returns the card once instead of resurrecting run-1.
                        self._assert_returned_once(saved, "run-2")
                    self.assertEqual(self._dispatched(), [])

    def test_marker_file_writer_pid_keeps_parked_run_active_across_reload_and_merge(self) -> None:
        """Shared worker_writers_are_alive sees a live writer referenced only in the runner marker."""
        state, _run = self._superseded_by_an_older_poll()
        pid = self._live_process()
        marker_path = self.root / "runner-status-run-2.json"
        marker_path.write_text(json.dumps({"status": "running", "child_pid": pid}), encoding="utf-8")
        state["workers"]["run-2"] = self._run(
            run_id="run-2", status="suspended_approval", queue_event_id="evt-gone",
            pid=None, started_at=self._ago(5), last_heartbeat_at=self._ago(0),
            runner_status="running", exit_code=None, runner_signal=None,
            runner_status_path=str(marker_path),
            agent_id="codex", logical_agent_id="codex", provider="codex",
            request_snapshot={"reason": "review_ready_dispatch", "metadata": {"task": self._card()}},
        )
        self._persist(state)
        # merge_runtime_states must preserve disk_worker when its marker child is alive
        # and must not mutate disk_worker while checking liveness.
        disk_state = self._saved()
        in_mem_state = runtime_state.load_runtime_state(self.config)
        self.assertIn("run-2", in_mem_state[runtime_state.READ_BASE_KEY]["open_workers"])
        in_mem_state["workers"].pop("run-2")
        merged = runtime_state.merge_runtime_states(disk_state, in_mem_state)
        self.assertEqual(merged["workers"]["run-2"]["status"], "suspended_approval")
        self.assertNotIn("tracked_writer_pids", disk_state["workers"]["run-2"])

        before = self._responsibility()
        for watch, boot in ((False, False), (True, False), (False, True)):
            saved = self._tick(watch=watch, boot=boot)
            self.assertIsNone(self._live_processes[pid].poll())
            self.assertTrue(supervisor.pid_is_alive(pid))
            self.assertEqual(saved["workers"]["run-2"]["status"], "suspended_approval")
            self.assertTrue(supervisor.worker_counts_as_active_capacity(self.config, saved["workers"]["run-2"]))
            self.assertEqual(self._activity("worker_failed"), [])
            self.assertEqual(self._activity("worker_reaped"), [])
            self._assert_never_returned(before)

        self.assertIsNone(self._live_processes[pid].poll())
        exit_code = self._terminate_live_process(pid)
        self.assertIsNotNone(exit_code)
        self.assertFalse(supervisor.pid_is_alive(pid))
        for _ in range(2):
            saved = self._tick()
        self.assertFalse(
            supervisor.worker_counts_as_active_capacity(self.config, saved["workers"].get("run-2", {}))
        )
        self._assert_returned_once(saved, "run-1")
        self.assertEqual(self._dispatched(), [])

    def test_terminal_reviewer_with_live_marker_or_workspace_writer_holds_return_until_exit(self) -> None:
        """Terminal same-card reviewers still use canonical writer liveness across reloads."""
        for variant in ("runner_status_path", "heartbeat_path", "workspace_writer"):
            with self.subTest(variant=variant):
                self.setUp()
                state, _run = self._superseded_by_an_older_poll()
                extra: dict = {}
                if variant == "runner_status_path":
                    pid = self._live_process()
                    marker_path = self.root / "runner-status-term-run-2.json"
                    marker_path.write_text(json.dumps({"status": "running", "child_pid": pid}), encoding="utf-8")
                    extra["runner_status_path"] = str(marker_path)
                elif variant == "heartbeat_path":
                    pid = self._live_process()
                    heartbeat_path = self.root / "heartbeat-term-run-2.json"
                    heartbeat_path.write_text(json.dumps({"child_pid": pid}), encoding="utf-8")
                    extra["heartbeat_path"] = str(heartbeat_path)
                else:
                    reviewer_ws = self.root / "reviewer-ws"
                    reviewer_ws.mkdir(exist_ok=True)
                    pid = self._live_process(cwd=reviewer_ws)
                    extra["workspace_path"] = str(reviewer_ws)
                state["workers"]["run-2"] = self._run(
                    run_id="run-2",
                    status="failed",
                    queue_event_id="evt-gone",
                    pid=None,
                    exit_code=1,
                    started_at=self._ago(5),
                    last_event_at=self._ago(1),
                    agent_id="codex",
                    logical_agent_id="codex",
                    provider="codex",
                    request_snapshot={"reason": "review_ready_dispatch", "metadata": {"task": self._card()}},
                    **extra,
                )
                state["workers"].update(
                    {
                        f"old-{n}": {
                            "run_id": f"old-{n}",
                            "task_id": "T-OLD",
                            "status": "completed",
                            "last_event_at": self._ago(900),
                        }
                        for n in range(2)
                    }
                )
                self.config["supervisor"]["max_worker_history"] = 2
                self._persist(state)
                loaded = runtime_state.load_runtime_state(self.config)
                self.assertIn("run-1", loaded["workers"])
                self.assertIn("run-2", loaded["workers"])
                self.assertNotIn("tracked_writer_pids", loaded["workers"]["run-2"])
                before = self._responsibility()
                for watch, boot in ((False, False), (True, False), (False, True), (True, True)):
                    saved = self._tick(watch=watch, boot=boot)
                    self.assertIsNone(self._live_processes[pid].poll())
                    self.assertTrue(supervisor.pid_is_alive(pid))
                    self.assertIn("run-2", saved["workers"])
                    self.assertEqual(saved["workers"]["run-2"]["status"], "failed")
                    self.assertEqual(
                        saved["workers"]["run-1"]["handoff_return_refusal"],
                        "another_run_in_flight",
                    )
                    self._assert_never_returned(before)

                self.assertIsNone(self._live_processes[pid].poll())
                exit_code = self._terminate_live_process(pid)
                self.assertIsNotNone(exit_code)
                self.assertFalse(supervisor.pid_is_alive(pid))
                saved = self._tick(watch=True)
                saved = self._tick(watch=False)
                self._assert_returned_once(saved, "run-1")
                self.assertEqual(self._dispatched(), [])

    def test_handoff_evidence_checks_liveness_only_for_handoff_card_runs(self) -> None:
        """Canonical liveness checks stay scoped to unsettled handoff cards."""
        state, _run = self._superseded_by_an_older_poll()
        state["workers"]["run-2"] = self._run(
            run_id="run-2",
            status="failed",
            queue_event_id="evt-gone",
            pid=None,
            exit_code=1,
            started_at=self._ago(5),
            last_event_at=self._ago(1),
            agent_id="codex",
            logical_agent_id="codex",
            provider="codex",
            request_snapshot={"reason": "review_ready_dispatch", "metadata": {"task": self._card()}},
        )
        state["workers"]["other-1"] = {
            "run_id": "other-1",
            "task_id": "T-OTHER-1",
            "status": "completed",
            "last_event_at": self._ago(900),
        }
        state["workers"]["other-2"] = {
            "run_id": "other-2",
            "task_id": "T-OTHER-2",
            "status": "failed",
            "last_event_at": self._ago(900),
        }
        self._persist(state)
        checked: list[str | None] = []
        real_checker = supervisor.worker_writers_are_alive

        def spy(worker):
            checked.append(worker.get("run_id") if isinstance(worker, dict) else None)
            return real_checker(worker)

        with mock.patch.object(supervisor, "worker_writers_are_alive", side_effect=spy):
            loaded = runtime_state.load_runtime_state(self.config)
            runtime_state.save_runtime_state(self.config, loaded)
        self.assertIn("run-2", checked)
        self.assertNotIn("other-1", checked)
        self.assertNotIn("other-2", checked)

        state["workers"]["run-1"]["progress_outcome"] = "handoff_seal_rejected"
        self._persist(state)
        checked.clear()
        with mock.patch.object(supervisor, "worker_writers_are_alive", side_effect=spy):
            loaded = runtime_state.load_runtime_state(self.config)
            runtime_state.save_runtime_state(self.config, loaded)
        self.assertEqual(checked, [])

    def test_an_unrelated_parked_run_is_dropped_only_after_its_process_exits(self) -> None:
        pid = self._live_process()
        for status in ("waiting_approval", "suspended_approval", "manual_pending"):
            for process_kind in ("pid", "child_pid", "tracked_writer_pids"):
                with self.subTest(status=status, process=process_kind):
                    state = runtime_state.default_state()
                    live_fields: dict = {"pid": None}
                    if process_kind == "pid":
                        live_fields["pid"] = pid
                    elif process_kind == "child_pid":
                        live_fields["child_pid"] = pid
                    elif process_kind == "tracked_writer_pids":
                        live_fields["tracked_writer_pids"] = [pid]
                    for run_id, extra in (("live", live_fields), ("dead", {"pid": None})):
                        state["workers"][run_id] = {
                            "run_id": run_id, "task_id": "T-OTHER", "status": status,
                            "queue_event_id": "evt-gone", **extra,
                        }
                    self._persist(state)
                    loaded = runtime_state.load_runtime_state(self.config)
                    self.assertEqual({k: v["status"] for k, v in loaded["workers"].items()}, {"live": status})
                    runtime_state.save_runtime_state(self.config, loaded)
                    saved = self._saved()["workers"]
                    self.assertEqual(saved["live"]["status"], status)
                    self.assertNotIn(saved.get("dead", {}).get("status"), runtime_state.ACTIVE_WORKER_STATUSES)

    def _assert_none_returns_the_card(self, cases: dict) -> None:
        sealed, _run = self._superseded_by_an_older_poll()
        for name, change in cases.items():
            with self.subTest(name):
                self.setUp()
                self._leave_unsubmitted_work()
                state = deepcopy(sealed)
                change(state)
                self._persist(state)
                before = self._responsibility()
                for watch in (False, True):
                    self._tick(watch=watch)
                    self._assert_never_returned(before)

    def test_a_card_that_moved_on_is_not_returned(self) -> None:
        self._assert_none_returns_the_card({
            "reassigned": lambda state: self._write_board(owner="Codex", reviewer="Claude"),
            "held for a human": lambda state: self._write_board(waiting_for="Human/Ops"),
            "not dispatchable": lambda state: self._write_board(non_dispatchable=True),
            "approved": lambda state: self._write_board(status="review_approved", approved_head=self.head),
            "submitted again since": lambda state: self._write_board(
                review_submission={**self.task["review_submission"], "verified_at": self._ago(-60)}
            ),
        })

    def test_missing_or_contradicted_evidence_does_not_return_the_card(self) -> None:
        def review_waiting(state: dict) -> None:
            state["workers"]["run-2"] = {
                "run_id": "run-2", "task_id": self.TASK_ID, "agent_id": "codex", "provider": "codex",
                "queue_event_id": "evt-2", "last_heartbeat_at": self._ago(0),
                "status": "waiting_approval", "pid": self._live_process(),
            }
            self._approvals([{"approval_id": "ap-1", "worker_run_id": "run-2"}])

        self._assert_none_returns_the_card({
            "file changed": lambda state: (self.tree / "new_case.py").write_text("someone else\n", encoding="utf-8"),
            "review in flight": review_waiting,
            "author missing": lambda state: state["workers"].clear(),
            "block missing": lambda state: state["worker_worktrees"]["handoff_blocks"].clear(),
            "block of another run": lambda state: self._block(state).update(source_run_id="run-0"),
        })

    # -- other writers ---------------------------------------------------

    def _other_writer(self, change):
        def write() -> None:
            state = runtime_state.load_runtime_state(self.config)
            change(state["worker_worktrees"]["handoff_blocks"])
            runtime_state.save_runtime_state(self.config, state)

        return write

    def test_a_block_replaced_or_cleared_after_the_load_is_not_written_back(self) -> None:
        state, _run = self._superseded_by_an_older_poll()
        replaced = {**self._block(state), "source_run_id": "run-9", "sealed_at": self._ago(0), "dirt_fingerprint": "9" * 64}
        for (name, change, expected), watch in itertools.product(
            (
                ("replaced", lambda blocks: blocks.update({self.TASK_ID: replaced}), {self.TASK_ID: replaced}),
                ("cleared", lambda blocks: blocks.clear(), {}),
            ),
            (False, True),
        ):
            with self.subTest(name, watch=watch):
                self.setUp()
                self._leave_unsubmitted_work()
                self._persist(state)
                before = self._responsibility()
                self._tick(watch=watch, after_load=self._other_writer(change))
                saved = self._tick(watch=watch)
                self.assertEqual(saved["worker_worktrees"]["handoff_blocks"], expected)
                self._assert_never_returned(before)
                self.assertFalse(self._reviewer_lease(saved)[0])

    def test_watchdog_enters_safe_mode_without_restoring_a_block(self) -> None:
        state, _run = self._superseded_by_an_older_poll()
        self._persist(state)
        snapshot, error = supervisor_watchdog.load_runtime_state_file(self.config)
        self.assertIsNone(error)
        self._other_writer(lambda blocks: blocks.clear())()
        ordinary = runtime_state.load_runtime_state(self.config)
        supervisor_watchdog.enter_watchdog_safe_mode(
            self.config, snapshot, datetime.now(UTC), {"safe_mode_seconds": 600}, "fixture"
        )
        entered = self._saved()
        self.assertEqual(entered["worker_worktrees"]["handoff_blocks"], {})
        self.assertGreater(entered["watchdog"]["safe_mode_until"], self._ago(0))
        # And an ordinary writer still has no say in the safe mode.
        runtime_state.save_runtime_state(self.config, ordinary)
        for name in runtime_state.SAFE_MODE_FIELDS:
            self.assertEqual(self._saved()["watchdog"][name], entered["watchdog"][name])

    def test_safe_mode_returns_the_card_but_dispatches_nothing(self) -> None:
        state, _run = self._superseded_by_an_older_poll()
        until = (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        state["watchdog"] = {"safe_mode_until": until, "safe_mode_reason": "fixture"}
        self._write_board(supervisor_retry="run-1")
        self._persist(state)
        for _ in range(2):
            saved = self._tick()
        self._assert_returned_once(saved)
        self.assertEqual((saved["watchdog"]["safe_mode_until"], self._dispatched()), (until, []))

    def test_block_merge_counts_only_what_each_writer_changed(self) -> None:
        old, new, newer = ({"source_run_id": str(n), "sealed_at": f"2026-12-27T0{n}:00:00Z"} for n in (1, 2, 3))
        undated = {"source_run_id": "x"}
        for name, base, disk, mem, expected in (
            ("untouched", old, old, old, old),
            ("replaced elsewhere", old, new, old, new),
            ("cleared elsewhere", old, None, old, None),
            ("sealed elsewhere", None, new, None, new),
            ("replaced here", old, old, new, new),
            ("cleared here", old, old, None, None),
            ("sealed here", None, None, new, new),
            ("both sealed, here later", old, new, newer, newer),
            ("both sealed, elsewhere later", old, newer, new, newer),
            ("both sealed, order unproven", old, new, undated, new),
            ("cleared here, sealed elsewhere", old, new, None, new),
            ("sealed here, cleared elsewhere", old, None, new, new),
        ):
            with self.subTest(name):
                blocks = [{"T": block} if block else {} for block in (base, disk, mem)]
                self.assertEqual(runtime_state._merge_by_read_base(*blocks).get("T"), expected)

    # -- bounded ---------------------------------------------------------

    def test_retention_is_bounded_and_ends_with_the_handoff(self) -> None:
        state, run = self._superseded_by_an_older_poll()
        for n in range(40):
            state["workers"][f"later-{n:02}"] = self._run(
                run_id=f"later-{n:02}", status="failed", queue_event_id=f"evt-l{n}", started_at=self._ago(500 - n)
            )
            state["workers"][f"older-{n:02}"] = self._run(
                run_id=f"older-{n:02}", status="failed", queue_event_id=f"evt-o{n}", started_at=self._ago(9000 + n),
                last_event_at=self._ago(1),
            )
        self.config["supervisor"]["max_worker_history"] = 1

        def kept(**changes) -> set[str]:
            self._persist(state)
            self._write_board(**changes)
            loaded = runtime_state.load_runtime_state(self.config)
            runtime_state.save_runtime_state(self.config, loaded)
            return set(self._saved()["workers"])

        self.assertEqual(kept(), {"run-1", "later-39"})
        for name, settle in (
            ("returned", lambda: run.update(progress_outcome="handoff_seal_rejected")),
            ("left behind", lambda: run.update(handoff_return_refusal="seal_mismatch:dirt_changed")),
        ):
            with self.subTest(name):
                settle()
                self.assertEqual(len(kept()), 1)
                self.assertNotIn("run-1", self._saved()["workers"])
                run.pop("progress_outcome", None)
                run.pop("handoff_return_refusal", None)
        with self.subTest("card done"):
            self.assertNotIn("run-1", kept(status="done"))
        with self.subTest("card archived"):
            self.assertNotIn("run-1", kept(id="T-OTHER"))
        with self.subTest("board unreadable"):
            self._persist(state)
            self.board.unlink()
            loaded = runtime_state.load_runtime_state(self.config)
            runtime_state.save_runtime_state(self.config, loaded)
            self.assertEqual(set(self._saved()["workers"]), {"run-1", "later-39"})


class WorktreeLeasePublicationMergeTests(unittest.TestCase):
    """What one writer saw published under a lease outlives every older snapshot."""

    SEEN = "2026-12-29T01:00:00Z"
    LATER = "2026-12-29T02:00:00Z"
    OTHER_ALLOCATION = {
        "base_sha": "b" * 40, "workspace_launch_head": "b" * 40, "repository_id": "odayplus", "base_ref": "origin/main",
    }

    def setUp(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        root = Path(tmpdir.name)
        self.state_path = root / "state.json"
        self.config = {"paths": {"state_file": str(self.state_path), "event_queue": str(root / "events.jsonl")}}
        (root / "events.jsonl").write_text("", encoding="utf-8")

    @staticmethod
    def _lease(task_id: str = "T-1", **fields) -> dict:
        return {
            "task_id": task_id, "workspace_task_id": task_id,
            "branch": f"task/{task_id}", "path": f"/worktrees/{task_id}",
            "last_queue_event_id": f"evt-{task_id}", "last_used_at": "2026-12-29T00:00:00Z",
            runtime_state.LEASE_ALLOCATION_ID_FIELD: f"wlease-{task_id}",
            "repository_id": "pantheon", "base_ref": "origin/dev", "base_sha": "a" * 40,
            "workspace_launch_head": "a" * 40, **fields,
        }

    def _seen(self, lease: dict, at: str = SEEN) -> dict:
        return {**lease, runtime_state.REMOTE_BRANCH_OBSERVED_FIELD: at}

    def _saved(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))["worker_worktrees"]["leases"]

    def _write(self, change) -> None:
        state = runtime_state.load_runtime_state(self.config)
        change(state["worker_worktrees"]["leases"])
        runtime_state.save_runtime_state(self.config, state)

    def test_older_snapshots_neither_erase_nor_revive_nor_pass_on_an_observation(self) -> None:
        old, other = self._lease(), self._lease("T-2")
        new = self._lease(last_queue_event_id="evt-new", last_used_at="2026-12-29T03:00:00Z")
        same_event_again = self._lease(last_used_at="2026-12-29T03:00:00Z")
        for name, before, now in (
            ("observed", {"T-1": old, "T-2": other}, {"T-1": self._seen(old), "T-2": other}),
            ("observed, then leased again", {"T-1": self._seen(old)}, {"T-1": new}),
            ("observed, then the same event ran again", {"T-1": self._seen(old)}, {"T-1": same_event_again}),
            # A lease made for the same event, branch and path within the same second.
            *(
                (f"observed, then a new lease with another {field}", {"T-1": self._seen(old)},
                 {"T-1": self._lease(**{field: value})})
                for field, value in self.OTHER_ALLOCATION.items()
            ),
            ("observed, then cleared", {"T-1": self._seen(old), "T-2": other}, {"T-2": other}),
            ("leased and observed since", {"T-2": other}, {"T-1": self._seen(old), "T-2": other}),
        ):
            for writer in ("ordinary", "watchdog"):
                with self.subTest(name, writer=writer):
                    self.state_path.unlink(missing_ok=True)
                    self._write(lambda leases, before=before: leases.update(deepcopy(before)))
                    if writer == "ordinary":
                        stale = runtime_state.load_runtime_state(self.config)
                    else:
                        stale, error = supervisor_watchdog.load_runtime_state_file(self.config)
                        self.assertIsNone(error)

                    def supervise(leases, now=now) -> None:
                        leases.clear()
                        leases.update(deepcopy(now))

                    self._write(supervise)
                    self.assertEqual(self._saved(), now)
                    for _ in range(2):
                        if writer == "ordinary":
                            runtime_state.save_runtime_state(self.config, stale)
                        else:
                            supervisor_watchdog.enter_watchdog_safe_mode(
                                self.config, stale, datetime.now(UTC), {"safe_mode_seconds": 60}, "fixture"
                            )
                        self.assertEqual(self._saved(), now)
                        self.assertEqual(
                            runtime_state.load_runtime_state(self.config)["worker_worktrees"]["leases"], now
                        )

    def test_interleaved_writers_of_one_lease_keep_the_first_observation(self) -> None:
        lease, other = self._lease(), self._lease("T-2")
        self._write(lambda leases: leases.update({"T-1": lease, "T-2": other}))
        state = runtime_state.load_runtime_state(self.config)
        self._write(lambda leases: leases.update({"T-1": self._seen(lease, self.LATER)}))
        state["worker_worktrees"]["leases"]["T-2"] = self._seen(other)
        runtime_state.save_runtime_state(self.config, state)
        self.assertEqual(self._saved(), {"T-1": self._seen(lease, self.LATER), "T-2": self._seen(other)})
        # The first observation stands, and the saving writer sees the result.
        self._write(lambda leases: leases["T-1"].update({runtime_state.REMOTE_BRANCH_OBSERVED_FIELD: self.SEEN}))
        runtime_state.save_runtime_state(self.config, state)
        self.assertEqual(state["worker_worktrees"]["leases"]["T-1"], self._seen(lease))
        self.assertEqual(
            runtime_state.load_runtime_state(self.config)["worker_worktrees"]["leases"], self._saved()
        )
        # Its own clearing stands as well.
        state["worker_worktrees"]["leases"].pop("T-1")
        runtime_state.save_runtime_state(self.config, state)
        self.assertEqual(self._saved(), {"T-2": self._seen(other)})

    def test_a_new_lease_made_in_the_same_second_does_not_inherit_an_observation(self) -> None:
        """The writer leases anew while another one records what it saw under the old lease."""
        old = self._lease()
        for field, value in self.OTHER_ALLOCATION.items():
            for read_before in (True, False):
                with self.subTest(field, read_before=read_before):
                    self.state_path.unlink(missing_ok=True)
                    self._write(lambda leases: leases.update({"T-1": old}))
                    state = (
                        runtime_state.load_runtime_state(self.config) if read_before else runtime_state.default_state()
                    )
                    self._write(lambda leases: leases.update({"T-1": self._seen(old)}))
                    new = self._lease(**{field: value})
                    state["worker_worktrees"]["leases"]["T-1"] = deepcopy(new)
                    for _ in range(2):
                        runtime_state.save_runtime_state(self.config, state)
                        self.assertEqual(self._saved(), {"T-1": new})
                        state = runtime_state.load_runtime_state(self.config)
                    # What is seen under the new lease is its own, and stays.
                    state["worker_worktrees"]["leases"]["T-1"] = self._seen(new, self.LATER)
                    runtime_state.save_runtime_state(self.config, state)
                    self.assertEqual(self._saved(), {"T-1": self._seen(new, self.LATER)})

    def test_a_writer_that_read_nothing_still_keeps_the_observation(self) -> None:
        self._write(lambda leases: leases.update({"T-1": self._seen(self._lease()), "T-2": self._lease("T-2")}))
        state = runtime_state.default_state()
        state["worker_worktrees"]["leases"]["T-1"] = self._lease()
        runtime_state.save_runtime_state(self.config, state)
        self.assertEqual(self._saved(), {"T-1": self._seen(self._lease())})

    def test_same_second_identical_value_replacement_does_not_inherit_observation(self) -> None:
        """A rebuilt lease with identical fields in the same second is a new generation."""
        old = self._lease()
        new = self._lease(**{runtime_state.LEASE_ALLOCATION_ID_FIELD: "wlease-T-1-rebuilt"})
        self.assertEqual(
            {k: v for k, v in old.items() if k != runtime_state.LEASE_ALLOCATION_ID_FIELD},
            {k: v for k, v in new.items() if k != runtime_state.LEASE_ALLOCATION_ID_FIELD},
        )
        for read_before in (True, False):
            with self.subTest(read_before=read_before):
                self.state_path.unlink(missing_ok=True)
                self._write(lambda leases: leases.update({"T-1": self._seen(old)}))
                state = (
                    runtime_state.load_runtime_state(self.config) if read_before else runtime_state.default_state()
                )
                state["worker_worktrees"]["leases"]["T-1"] = deepcopy(new)
                runtime_state.save_runtime_state(self.config, state)
                self.assertEqual(self._saved(), {"T-1": new})
                reloaded = runtime_state.load_runtime_state(self.config)
                self.assertEqual(reloaded["worker_worktrees"]["leases"], {"T-1": new})
                # A stale watchdog save carrying the old observation cannot pollute the new generation.
                stale_wd = runtime_state.load_runtime_state(self.config)
                stale_wd["worker_worktrees"]["leases"]["T-1"] = self._seen(old)
                stale_wd.pop(runtime_state.READ_BASE_KEY, None)
                supervisor_watchdog.enter_watchdog_safe_mode(
                    self.config, stale_wd, datetime.now(UTC), {"safe_mode_seconds": 60}, "fixture"
                )
                self.assertEqual(self._saved(), {"T-1": new})

    def test_legacy_leases_without_allocation_id_do_not_inherit_observation(self) -> None:
        old = self._lease()
        old.pop(runtime_state.LEASE_ALLOCATION_ID_FIELD)
        self._write(lambda leases: leases.update({"T-1": self._seen(old)}))
        fresh = runtime_state.default_state()
        fresh["worker_worktrees"]["leases"]["T-1"] = deepcopy(old)
        runtime_state.save_runtime_state(self.config, fresh)
        self.assertEqual(self._saved(), {"T-1": old})
        reloaded = runtime_state.load_runtime_state(self.config)
        self.assertNotIn(runtime_state.REMOTE_BRANCH_OBSERVED_FIELD, reloaded["worker_worktrees"]["leases"]["T-1"])

    def test_replaced_registration_identity_does_not_inherit_observation(self) -> None:
        reg_old = {"admin": "/repo/.git/worktrees/t1", "device": 1, "inode": 100, "checkout_inode": 200}
        reg_new = {"admin": "/repo/.git/worktrees/t1", "device": 1, "inode": 101, "checkout_inode": 201}
        old = self._lease(**{runtime_state.LEASE_REGISTRATION_IDENTITY_FIELD: reg_old})
        new = self._lease(**{runtime_state.LEASE_REGISTRATION_IDENTITY_FIELD: reg_new})
        self._write(lambda leases: leases.update({"T-1": self._seen(old)}))
        state = runtime_state.load_runtime_state(self.config)
        state["worker_worktrees"]["leases"]["T-1"] = deepcopy(new)
        runtime_state.save_runtime_state(self.config, state)
        saved = self._saved()["T-1"]
        self.assertEqual(saved[runtime_state.LEASE_REGISTRATION_IDENTITY_FIELD], reg_new)
        self.assertNotIn(runtime_state.REMOTE_BRANCH_OBSERVED_FIELD, saved)

    def test_malformed_leases_do_not_stop_a_save(self) -> None:
        for disk, mem in ((["x"], {}), ({"T-1": "x"}, {"T-1": self._lease()}), ({}, None)):
            with self.subTest(disk=disk, mem=mem):
                self.assertEqual(
                    runtime_state._merge_worktree_leases(None, disk, mem), mem or {}
                )


class TopLevelStateKeyPersistenceTests(unittest.TestCase):
    """`migrate_state` must never discard a top-level key without being told to.

    The old filter kept only keys already in `default_state()` plus a hardcoded
    whitelist. That made "a writer added a state key and forgot to declare it"
    indistinguishable from "the feature works": every save appeared to succeed,
    every read returned the default, and nothing was ever logged. The
    worktree-lease escalation counter lived in exactly that blind spot and so
    never fired once.
    """

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.config = {
            "paths": {
                "state_file": str(self.root / "state.json"),
                "event_queue": str(self.root / "event-queue.jsonl"),
            }
        }
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")

    def test_undeclared_top_level_keys_survive_migration(self) -> None:
        migrated = runtime_state.migrate_state(
            {
                "some_future_counter": {"task-a": {"count": 4}},
                "another_new_key": [1, 2, 3],
            }
        )

        self.assertEqual(migrated["some_future_counter"], {"task-a": {"count": 4}})
        self.assertEqual(migrated["another_new_key"], [1, 2, 3])

    def test_undeclared_top_level_keys_survive_save_and_reload(self) -> None:
        state = runtime_state.default_state()
        state["some_future_counter"] = {"task-a": {"count": 4}}

        runtime_state.save_runtime_state(self.config, state)

        # `save_runtime_state` rewrites the caller's live dict from what it
        # persisted, so a dropped key is lost in memory too -- which is why a
        # counter incremented once per loop could never climb past 1.
        self.assertEqual(state["some_future_counter"], {"task-a": {"count": 4}})
        reloaded = runtime_state.load_runtime_state(self.config)
        self.assertEqual(reloaded["some_future_counter"], {"task-a": {"count": 4}})

    def test_only_explicitly_retired_keys_are_dropped(self) -> None:
        with mock.patch.object(
            runtime_state, "RETIRED_STATE_KEYS", frozenset({"legacy_bucket"})
        ):
            migrated = runtime_state.migrate_state(
                {"legacy_bucket": {"stale": True}, "kept_bucket": {"live": True}}
            )

        self.assertNotIn("legacy_bucket", migrated)
        self.assertEqual(migrated["kept_bucket"], {"live": True})

    def test_worktree_lease_blocks_is_declared_default_state(self) -> None:
        self.assertEqual(
            runtime_state.default_state()["worker_worktree_lease_blocks"], {}
        )

    def test_worktree_lease_block_counts_survive_save_and_reload(self) -> None:
        entry = {
            "count": 4,
            "first_at": "2026-08-07T07:51:00Z",
            "last_at": "2026-08-08T06:52:00Z",
            "refresh_status": "task_head_mismatch: local=a remote=b",
            "escalated": False,
        }
        state = runtime_state.default_state()
        state["worker_worktree_lease_blocks"]["odp-orch-example-001"] = entry

        runtime_state.save_runtime_state(self.config, state)
        reloaded = runtime_state.load_runtime_state(self.config)

        self.assertEqual(
            state["worker_worktree_lease_blocks"]["odp-orch-example-001"], entry
        )
        self.assertEqual(
            reloaded["worker_worktree_lease_blocks"]["odp-orch-example-001"], entry
        )

    def test_malformed_worktree_lease_blocks_normalize_instead_of_crashing(self) -> None:
        self.assertEqual(
            runtime_state.migrate_state(
                {"worker_worktree_lease_blocks": "not-a-mapping"}
            )["worker_worktree_lease_blocks"],
            {},
        )
        self.assertEqual(
            runtime_state.migrate_state(
                {
                    "worker_worktree_lease_blocks": {
                        "odp-orch-example-001": {"count": 2},
                        "odp-orch-garbage-001": "junk",
                    }
                }
            )["worker_worktree_lease_blocks"],
            {"odp-orch-example-001": {"count": 2}},
        )


class HandedOffWorkerStatusTests(unittest.TestCase):
    """A retry/fallback parent has delegated its queue event to a successor run."""

    def _worker(self, status: str) -> dict[str, object]:
        return {
            "run_id": f"run-{status}",
            "status": status,
            "task_id": "ODP-ORCH-EXAMPLE-001",
            "queue_event_id": "evt-1",
        }

    def test_retried_parent_is_garbage_collected(self) -> None:
        # `retried` used to match neither the keep-set nor the drop-set, so the
        # record fell through to the trailing `keep[run_id] = worker` and stayed
        # in state.json forever.
        state = {
            "workers": {"run-retried": self._worker("retried")},
            "queue": {"events": {"evt-1": {"status": "completed"}}},
        }
        runtime_state.prune_worker_records(state, {"ODP-ORCH-EXAMPLE-001": "done"})
        self.assertEqual(state["workers"], {})

    def test_fallback_parent_is_kept_while_its_child_runs(self) -> None:
        state = {
            "workers": {"run-fallback": self._worker("fallback")},
            "queue": {"events": {"evt-1": {"status": "started"}}},
        }
        runtime_state.prune_worker_records(state, {"ODP-ORCH-EXAMPLE-001": "in_progress"})
        self.assertIn("run-fallback", state["workers"])

    def test_handed_off_statuses_are_not_double_counted_as_active(self) -> None:
        # `retried` is deliberately NOT here. It is terminal, so poll_workers skips
        # it at the top of the loop and the handed-off guard further down can never
        # see it -- keeping it in this set made it a dead member that read as
        # meaningful. `fallback` is the only status the guard actually acts on.
        self.assertEqual(runtime_state.HANDED_OFF_WORKER_STATUSES, {"fallback"})
        self.assertIn("retried", runtime_state.TERMINAL_WORKER_STATUSES)
        self.assertIn("retried", runtime_state.TERMINAL_WORKER_STATUSES)
        # `fallback` must stay out of the terminal set: the queue event is still
        # in flight through the fallback child, and `_rebuild_queue_records`
        # relies on it being an active status.
        self.assertNotIn("fallback", runtime_state.TERMINAL_WORKER_STATUSES)
        self.assertIn("fallback", runtime_state.ACTIVE_WORKER_STATUSES)


if __name__ == "__main__":
    unittest.main()


class RotationDedupeGarbageCollectionTests(unittest.TestCase):
    """The rotation de-dupe map is anchored to live worker records."""

    def test_entries_for_dropped_workers_are_removed(self) -> None:
        state = {
            "workers": {
                "run-live": {"run_id": "run-live", "status": "running", "task_id": "T-1"},
                "run-gone": {"run_id": "run-gone", "status": "failed", "task_id": "T-2"},
            },
            "queue": {"events": {}},
            "provider_guardrails": {
                "processed_model_rotation_failures": {
                    "run-live": {"provider": "antigravity"},
                    "run-gone": {"provider": "antigravity"},
                    "run-ancient": {"provider": "antigravity"},
                }
            },
        }
        runtime_state.prune_worker_records(state, {"T-1": "in_progress", "T-2": "done"})
        self.assertEqual(
            set(state["provider_guardrails"]["processed_model_rotation_failures"]),
            {"run-live"},
        )

    def test_missing_bucket_is_left_alone(self) -> None:
        state = {"workers": {}, "queue": {"events": {}}, "provider_guardrails": {}}
        runtime_state.prune_worker_records(state, {})
        self.assertNotIn("processed_model_rotation_failures", state["provider_guardrails"])


class WorkerStatusTaxonomyTests(unittest.TestCase):
    """Every worker status must be classified by exactly one axis.

    `retried` was introduced without being added to any set, so it matched
    neither "still working" nor "finished" and silently fell through every
    branch that asked. This test fails the next time that happens.
    """

    # Every value ever assigned to worker["status"], plus the ones set when the
    # record is first created.
    KNOWN_WORKER_STATUSES = {
        "running",
        "started",
        "manual_pending",
        "waiting_approval",
        "suspended_approval",
        "retry_backoff",
        "stalled",
        "fallback",
        "completed",
        "failed",
        "superseded",
        "reassigned",
        "retried",
    }

    def test_every_status_is_active_or_terminal(self) -> None:
        classified = runtime_state.ACTIVE_WORKER_STATUSES | runtime_state.TERMINAL_WORKER_STATUSES
        self.assertEqual(self.KNOWN_WORKER_STATUSES - classified, set())

    def test_active_and_terminal_do_not_overlap(self) -> None:
        self.assertEqual(
            runtime_state.ACTIVE_WORKER_STATUSES & runtime_state.TERMINAL_WORKER_STATUSES,
            set(),
        )

    def test_handed_off_statuses_are_a_subset_of_the_vocabulary(self) -> None:
        self.assertTrue(runtime_state.HANDED_OFF_WORKER_STATUSES <= self.KNOWN_WORKER_STATUSES)


class ActiveWorkerStatusFloorTests(unittest.TestCase):
    """Configuration may widen "still working"; it may not narrow it.

    Sixteen call sites ask this question -- can this queue event be finalized, is
    this agent at capacity, is a worker using this worktree -- and all sixteen are
    dangerous in the same direction: treating a live worker as finished. The
    shipped `ready_dispatcher.active_worker_statuses` was missing `fallback` and
    `started`, so a parent that had handed off to a file_inbox child did not
    protect its own queue event.
    """

    def test_configured_list_cannot_drop_below_the_floor(self) -> None:
        for configured in ([], ["running"], ["running", "stalled"]):
            with self.subTest(configured=configured):
                config = {"ready_dispatcher": {"active_worker_statuses": configured}}
                self.assertTrue(
                    runtime_state.ACTIVE_WORKER_STATUSES
                    <= runtime_state.active_worker_statuses(config)
                )

    def test_missing_key_and_null_still_give_the_floor(self) -> None:
        for config in ({}, {"ready_dispatcher": {}}, {"ready_dispatcher": {"active_worker_statuses": None}}):
            with self.subTest(config=config):
                self.assertEqual(
                    runtime_state.active_worker_statuses(config),
                    runtime_state.ACTIVE_WORKER_STATUSES,
                )

    def test_configuration_can_still_add(self) -> None:
        config = {"ready_dispatcher": {"active_worker_statuses": ["a_custom_status"]}}
        resolved = runtime_state.active_worker_statuses(config)
        self.assertIn("a_custom_status", resolved)
        self.assertTrue(runtime_state.ACTIVE_WORKER_STATUSES <= resolved)

    def test_the_floor_covers_the_statuses_that_were_missing(self) -> None:
        """`fallback` and `started` are the two the shipped config omitted."""
        for status in ("fallback", "started"):
            with self.subTest(status=status):
                self.assertIn(status, runtime_state.active_worker_statuses({}))

    # `compute_mode_occupancy` is the one legitimate raw reader. It answers
    # "does the execution lane look busy", not "is this worker still live", and a
    # manual-inbox record parked with no PID must not hold focus on execution.
    # Everything else is a safety question where narrowing is the dangerous
    # direction.
    RAW_READER_EXEMPTIONS = {"supervisor.py"}

    def test_no_safety_caller_reads_the_raw_setting(self) -> None:
        """A re-added direct read reintroduces the narrowing, so fail here instead."""
        package = Path(runtime_state.__file__).parent
        offenders = []
        for path in sorted(package.glob("*.py")):
            if (
                path.name.startswith("test_")
                or path.name == "runtime_state.py"
                or path.name in self.RAW_READER_EXEMPTIONS
            ):
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if 'get("active_worker_statuses"' in line:
                    offenders.append(f"{path.name}:{number}")
        self.assertEqual(
            offenders,
            [],
            f"{offenders} read the raw setting; call "
            "runtime_state.active_worker_statuses(config) so the floor applies",
        )

    def test_the_exemption_is_only_compute_mode_occupancy(self) -> None:
        """Keep the exemption honest: one reader, in one function."""
        source = (Path(runtime_state.__file__).parent / "supervisor.py").read_text(encoding="utf-8")
        raw_reads = [
            number
            for number, line in enumerate(source.splitlines(), 1)
            if 'get("active_worker_statuses"' in line
        ]
        self.assertEqual(len(raw_reads), 1, f"supervisor.py raw reads at {raw_reads}")
        tree = ast.parse(source)
        owning = [
            node.name
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.lineno <= raw_reads[0] <= node.end_lineno
        ]
        self.assertIn("compute_mode_occupancy", owning)


class QuotaRecoveryRuntimeStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.config = {
            "paths": {
                "state_file": str(self.root / "state.json"),
                "event_queue": str(self.root / "event-queue.jsonl"),
                "activity_log": str(self.root / "activity.jsonl"),
            },
            "account_pools": {"pool_a": {"max_concurrent": 2, "state": "healthy", "enabled": True}},
            "agents": {"codex": {"id": "codex", "provider": "codex", "account_pool": "pool_a"}},
            "providers": {"codex": {"delivery_mode": "codex", "quota_group": "codex"}},
        }

    def _write_json(self, path: Path, payload: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def test_merge_runtime_states_drops_stale_dispatch_pause_after_clearance(self) -> None:
        disk_state = runtime_state.default_state()
        disk_state["provider_guardrails"]["cleared_pauses"]["codex"] = {
            "provider": "codex",
            "cleared_at": "2026-09-11T02:04:50Z",
            "cleared_paused_at": "2026-09-11T01:37:15Z",
            "worker_run_id": "run-001",
        }

        in_mem_state = runtime_state.default_state()
        in_mem_state["provider_guardrails"]["dispatch_pauses"]["codex"] = {
            "provider": "codex",
            "paused_at": "2026-09-11T01:37:15Z",
            "blocked_until": "2026-09-11T02:37:15Z",
            "failure_kind": "quota_terminal",
        }

        merged = runtime_state.merge_runtime_states(disk_state, in_mem_state)

        self.assertNotIn("codex", merged["provider_guardrails"]["dispatch_pauses"])
        self.assertNotIn("codex", in_mem_state["provider_guardrails"]["dispatch_pauses"])
        self.assertIn("codex", merged["provider_guardrails"]["cleared_pauses"])

    def test_merge_runtime_states_preserves_new_failure_after_clearance(self) -> None:
        disk_state = runtime_state.default_state()
        disk_state["provider_guardrails"]["cleared_pauses"]["codex"] = {
            "provider": "codex",
            "cleared_at": "2026-09-11T02:04:50Z",
            "cleared_paused_at": "2026-09-11T01:37:15Z",
        }

        in_mem_state = runtime_state.default_state()
        in_mem_state["provider_guardrails"]["dispatch_pauses"]["codex"] = {
            "provider": "codex",
            "paused_at": "2026-09-11T02:10:00Z",
            "blocked_until": "2026-09-11T02:40:00Z",
            "failure_kind": "quota_terminal",
        }

        merged = runtime_state.merge_runtime_states(disk_state, in_mem_state)

        self.assertIn("codex", merged["provider_guardrails"]["dispatch_pauses"])
        self.assertEqual(
            merged["provider_guardrails"]["dispatch_pauses"]["codex"]["paused_at"],
            "2026-09-11T02:10:00Z",
        )

    def test_merge_runtime_states_preserves_concurrent_new_pause_on_disk(self) -> None:
        disk_state = runtime_state.default_state()
        disk_state["provider_guardrails"]["dispatch_pauses"]["codex"] = {
            "provider": "codex",
            "paused_at": "2026-09-11T02:10:00Z",
            "blocked_until": "2026-09-11T02:40:00Z",
            "failure_kind": "quota_terminal",
        }

        in_mem_state = runtime_state.default_state()
        in_mem_state["provider_guardrails"]["cleared_pauses"]["codex"] = {
            "provider": "codex",
            "cleared_at": "2026-09-11T02:04:50Z",
            "cleared_paused_at": "2026-09-11T01:37:15Z",
        }

        merged = runtime_state.merge_runtime_states(disk_state, in_mem_state)

        self.assertIn("codex", merged["provider_guardrails"]["dispatch_pauses"])
        self.assertEqual(
            merged["provider_guardrails"]["dispatch_pauses"]["codex"]["paused_at"],
            "2026-09-11T02:10:00Z",
        )

    def test_merge_runtime_states_account_pool_recovering_wins_over_stale_cooldown(self) -> None:
        disk_state = runtime_state.default_state()
        disk_state["account_pool_runtime"]["codex_bjoe"] = {
            "state": "recovering",
            "generation": 1,
            "effective_concurrency": 1,
            "last_probe_at": "2026-09-11T02:04:50Z",
        }

        in_mem_state = runtime_state.default_state()
        in_mem_state["account_pool_runtime"]["codex_bjoe"] = {
            "state": "cooldown",
            "generation": 1,
            "effective_concurrency": 0,
            "last_failure_at": "2026-09-11T01:37:15Z",
            "next_probe_at": "2026-09-11T02:37:15Z",
        }

        merged = runtime_state.merge_runtime_states(disk_state, in_mem_state)

        self.assertEqual(merged["account_pool_runtime"]["codex_bjoe"]["state"], "recovering")
        self.assertEqual(merged["account_pool_runtime"]["codex_bjoe"]["effective_concurrency"], 1)

    def test_merge_runtime_states_account_pool_new_generation_wins(self) -> None:
        disk_state = runtime_state.default_state()
        disk_state["account_pool_runtime"]["codex_bjoe"] = {
            "state": "recovering",
            "generation": 1,
            "effective_concurrency": 1,
        }

        in_mem_state = runtime_state.default_state()
        in_mem_state["account_pool_runtime"]["codex_bjoe"] = {
            "state": "cooldown",
            "generation": 2,
            "effective_concurrency": 0,
            "last_failure_at": "2026-09-11T02:10:00Z",
        }

        merged = runtime_state.merge_runtime_states(disk_state, in_mem_state)

        self.assertEqual(merged["account_pool_runtime"]["codex_bjoe"]["generation"], 2)
        self.assertEqual(merged["account_pool_runtime"]["codex_bjoe"]["state"], "cooldown")
        self.assertEqual(merged["account_pool_runtime"]["codex_bjoe"]["effective_concurrency"], 0)

    def test_interleaved_save_runtime_state_prevents_lost_clear_resurrection(self) -> None:
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")
        initial = runtime_state.default_state()
        initial["provider_guardrails"]["dispatch_pauses"]["codex"] = {
            "provider": "codex",
            "paused_at": "2026-09-11T01:37:15Z",
            "blocked_until": "2026-09-11T02:37:15Z",
            "failure_kind": "quota_terminal",
        }
        initial["account_pool_runtime"]["codex_bjoe"] = {
            "state": "cooldown",
            "generation": 1,
            "effective_concurrency": 0,
            "last_failure_at": "2026-09-11T01:37:15Z",
            "next_probe_at": "2026-09-11T02:37:15Z",
        }
        runtime_state.save_runtime_state(self.config, initial)

        # Writer A loads state with old pause and cooldown
        writer_a_state = runtime_state.load_runtime_state(self.config)

        # Writer B loads and clears provider pause
        writer_b_state = runtime_state.load_runtime_state(self.config)
        writer_b_state["provider_guardrails"]["dispatch_pauses"].pop("codex", None)
        writer_b_state["provider_guardrails"]["cleared_pauses"]["codex"] = {
            "provider": "codex",
            "cleared_at": "2026-09-11T02:04:50Z",
            "cleared_paused_at": "2026-09-11T01:37:15Z",
        }
        writer_b_state["account_pool_runtime"]["codex_bjoe"] = {
            "state": "recovering",
            "generation": 1,
            "effective_concurrency": 1,
            "last_probe_at": "2026-09-11T02:04:50Z",
        }
        runtime_state.save_runtime_state(self.config, writer_b_state)

        # Writer A performs a save from its stale in-memory state
        runtime_state.save_runtime_state(self.config, writer_a_state)

        # The cleared state on disk must not have been resurrected
        reloaded = runtime_state.load_runtime_state(self.config)
        self.assertNotIn("codex", reloaded["provider_guardrails"]["dispatch_pauses"])
        self.assertEqual(reloaded["account_pool_runtime"]["codex_bjoe"]["state"], "recovering")
        self.assertEqual(reloaded["account_pool_runtime"]["codex_bjoe"]["effective_concurrency"], 1)

        # Writer A subsequently observes a new quota failure at 02:10:00Z and saves
        writer_a_state["provider_guardrails"]["dispatch_pauses"]["codex"] = {
            "provider": "codex",
            "paused_at": "2026-09-11T02:10:00Z",
            "blocked_until": "2026-09-11T02:40:00Z",
            "failure_kind": "quota_terminal",
        }
        writer_a_state["account_pool_runtime"]["codex_bjoe"] = {
            "state": "cooldown",
            "generation": 2,
            "effective_concurrency": 0,
            "last_failure_at": "2026-09-11T02:10:00Z",
        }
        runtime_state.save_runtime_state(self.config, writer_a_state)

        # The new failure must be preserved on disk
        reloaded_after_failure = runtime_state.load_runtime_state(self.config)
        self.assertIn("codex", reloaded_after_failure["provider_guardrails"]["dispatch_pauses"])
        self.assertEqual(
            reloaded_after_failure["provider_guardrails"]["dispatch_pauses"]["codex"]["paused_at"],
            "2026-09-11T02:10:00Z",
        )
        self.assertEqual(
            reloaded_after_failure["account_pool_runtime"]["codex_bjoe"]["generation"],
            2,
        )
        self.assertEqual(
            reloaded_after_failure["account_pool_runtime"]["codex_bjoe"]["state"],
            "cooldown",
        )

    def test_same_second_new_run_failure_survives_clear(self) -> None:
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")
        old_time = "2026-09-11T01:37:15Z"
        clear_time = "2026-09-11T02:04:50Z"
        initial = runtime_state.default_state()
        initial["provider_guardrails"]["dispatch_pauses"]["codex"] = {
            "provider": "codex",
            "paused_at": old_time,
            "blocked_until": "2026-09-11T02:37:15Z",
            "worker_run_id": "old-run",
            "failure_kind": "quota_terminal",
        }
        runtime_state.save_runtime_state(self.config, initial)

        stale = runtime_state.load_runtime_state(self.config)
        fresh = runtime_state.load_runtime_state(self.config)
        fresh["provider_guardrails"]["dispatch_pauses"].pop("codex", None)
        fresh["provider_guardrails"]["cleared_pauses"]["codex"] = {
            "provider": "codex",
            "cleared_at": clear_time,
            "cleared_paused_at": old_time,
            "worker_run_id": "old-run",
        }
        runtime_state.save_runtime_state(self.config, fresh)

        # Stale writer records a NEW failure in the same second with a new run ID
        stale["provider_guardrails"]["dispatch_pauses"]["codex"] = {
            "provider": "codex",
            "paused_at": clear_time,
            "blocked_until": "2026-09-11T02:34:50Z",
            "worker_run_id": "new-run",
            "failure_kind": "quota_terminal",
        }
        runtime_state.save_runtime_state(self.config, stale)

        reloaded = runtime_state.load_runtime_state(self.config)
        pauses = reloaded["provider_guardrails"]["dispatch_pauses"]
        self.assertIn("codex", pauses)
        self.assertEqual(pauses["codex"]["worker_run_id"], "new-run")
        self.assertEqual(pauses["codex"]["paused_at"], clear_time)

    def test_task_failure_streak_reset_survives_save(self) -> None:
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")
        initial = runtime_state.default_state()
        initial["provider_guardrails"]["task_failure_streaks"]["TASK-1:codex"] = {
            "task_id": "TASK-1",
            "provider": "codex",
            "count": 2,
            "last_reason": "Failure streak",
        }
        runtime_state.save_runtime_state(self.config, initial)

        current = runtime_state.load_runtime_state(self.config)
        self.assertIn("TASK-1:codex", current["provider_guardrails"]["task_failure_streaks"])

        # Reset the streak (e.g. after successful task completion)
        current["provider_guardrails"]["task_failure_streaks"].pop("TASK-1:codex", None)
        runtime_state.save_runtime_state(self.config, current)

        reloaded = runtime_state.load_runtime_state(self.config)
        self.assertNotIn("TASK-1:codex", reloaded["provider_guardrails"]["task_failure_streaks"])

    def test_stale_clear_preserves_concurrent_new_failure_saved_before_clear(self) -> None:
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")
        old_time = "2026-09-11T01:37:15Z"
        new_time = "2026-09-11T02:04:49Z"
        clear_time = "2026-09-11T02:04:50Z"
        future_time = "2099-09-11T02:37:15Z"

        initial = runtime_state.default_state()
        initial["provider_guardrails"]["dispatch_pauses"]["codex"] = {
            "provider": "codex", "trigger_provider": "codex", "paused_at": old_time,
            "blocked_until": future_time, "failure_kind": "quota_terminal",
            "worker_run_id": "old-run", "task_id": "REVIEW-TASK", "auth_identity_hash": "auth-a",
        }
        initial["account_pool_runtime"]["pool_a"] = {
            "state": "cooldown", "effective_concurrency": 0, "generation": 1,
            "last_failure_at": old_time, "next_probe_at": future_time, "last_worker_run_id": "old-run",
            "auth_identity_hash": "auth-a", "failure_kind": "quota_terminal",
        }
        runtime_state.save_runtime_state(self.config, initial)
        clearer = runtime_state.load_runtime_state(self.config)
        failure_writer = runtime_state.load_runtime_state(self.config)

        # A new failure is durable after the CLI read but before its clear/save.
        failure_writer["provider_guardrails"]["dispatch_pauses"]["codex"].update(
            paused_at=new_time, worker_run_id="new-run",
        )
        failure_writer["account_pool_runtime"]["pool_a"].update(
            generation=2, last_worker_run_id="new-run", last_failure_at=new_time,
        )
        runtime_state.save_runtime_state(self.config, failure_writer)

        with (
            mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="auth-a"),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor, "utc_now", return_value=clear_time),
        ):
            self.assertTrue(supervisor.clear_provider_dispatch_pause(self.config, clearer, "codex"))
        runtime_state.save_runtime_state(self.config, clearer)

        loaded = runtime_state.load_runtime_state(self.config)
        self.assertEqual(loaded["account_pool_runtime"]["pool_a"]["generation"], 2)
        self.assertEqual(
            loaded["provider_guardrails"]["dispatch_pauses"].get("codex", {}).get("worker_run_id"),
            "new-run",
        )

    def test_same_second_new_failure_survives_later_old_snapshot_save(self) -> None:
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")
        clear_time = "2026-09-11T02:04:50Z"
        future_time = "2099-09-11T02:37:15Z"
        state = runtime_state.default_state()
        state["provider_guardrails"]["dispatch_pauses"]["codex"] = {
            "provider": "codex", "trigger_provider": "codex", "paused_at": clear_time,
            "blocked_until": future_time, "failure_kind": "quota_terminal",
            "worker_run_id": "old-run", "task_id": "REVIEW-TASK", "auth_identity_hash": "auth-a",
        }
        state["account_pool_runtime"]["pool_a"] = {
            "state": "cooldown", "effective_concurrency": 0, "generation": 1,
            "last_failure_at": clear_time, "next_probe_at": future_time, "last_worker_run_id": "old-run",
            "auth_identity_hash": "auth-a", "failure_kind": "quota_terminal",
        }
        runtime_state.save_runtime_state(self.config, state)
        stale_old = runtime_state.load_runtime_state(self.config)
        clearer = runtime_state.load_runtime_state(self.config)
        with (
            mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="auth-a"),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor, "utc_now", return_value=clear_time),
        ):
            self.assertTrue(supervisor.clear_provider_dispatch_pause(self.config, clearer, "codex"))
        runtime_state.save_runtime_state(self.config, clearer)

        new_writer = runtime_state.load_runtime_state(self.config)
        new_pause = deepcopy(stale_old["provider_guardrails"]["dispatch_pauses"]["codex"])
        new_pause["worker_run_id"] = "new-run"
        new_writer["provider_guardrails"]["dispatch_pauses"]["codex"] = new_pause
        runtime_state.save_runtime_state(self.config, new_writer)
        loaded = runtime_state.load_runtime_state(self.config)
        self.assertEqual(loaded["provider_guardrails"]["dispatch_pauses"]["codex"]["worker_run_id"], "new-run")

        runtime_state.save_runtime_state(self.config, stale_old)
        loaded = runtime_state.load_runtime_state(self.config)
        self.assertEqual(
            loaded["provider_guardrails"]["dispatch_pauses"].get("codex", {}).get("worker_run_id"),
            "new-run",
        )

    def test_disk_canary_success_survives_stale_recovering_writer(self) -> None:
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")
        old_time = "2026-09-11T01:37:15Z"
        clear_time = "2026-09-11T02:04:50Z"
        future_time = "2099-09-11T02:37:15Z"
        state = runtime_state.default_state()
        state["provider_guardrails"]["dispatch_pauses"]["codex"] = {
            "provider": "codex", "trigger_provider": "codex", "paused_at": old_time,
            "blocked_until": future_time, "failure_kind": "quota_terminal",
            "worker_run_id": "old-run", "task_id": "REVIEW-TASK", "auth_identity_hash": "auth-a",
        }
        state["account_pool_runtime"]["pool_a"] = {
            "state": "cooldown", "effective_concurrency": 0, "generation": 1,
            "last_failure_at": old_time, "next_probe_at": future_time, "last_worker_run_id": "old-run",
            "auth_identity_hash": "auth-a", "failure_kind": "quota_terminal",
        }
        with (
            mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="auth-a"),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor, "utc_now", return_value=clear_time),
        ):
            self.assertTrue(supervisor.clear_provider_dispatch_pause(self.config, state, "codex"))
        runtime_state.save_runtime_state(self.config, state)
        stale_recovering = runtime_state.load_runtime_state(self.config)
        successful_writer = runtime_state.load_runtime_state(self.config)
        with (
            mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="auth-a"),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor, "utc_now", return_value="2026-09-11T02:05:30Z"),
        ):
            self.assertTrue(
                supervisor.record_account_pool_canary_success(
                    self.config,
                    successful_writer,
                    {"logical_agent_id": "codex", "run_id": "canary-run", "task_id": "REVIEW-TASK", "auth_identity_hash": "auth-a"},
                )
            )
        runtime_state.save_runtime_state(self.config, successful_writer)
        self.assertEqual(
            runtime_state.load_runtime_state(self.config)["account_pool_runtime"]["pool_a"]["state"],
            "healthy",
        )

        runtime_state.save_runtime_state(self.config, stale_recovering)
        pool = runtime_state.load_runtime_state(self.config)["account_pool_runtime"]["pool_a"]
        self.assertEqual(pool["state"], "healthy")
        self.assertEqual(pool["effective_concurrency"], 2)

    def test_multi_clear_earlier_clear_survives_later_clear_and_stale_writer(self) -> None:
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")
        def pause(at, run, auth="auth-a"):
            return {
                "provider": "codex", "trigger_provider": "codex", "paused_at": at,
                "blocked_until": "2099-09-11T02:37:15Z", "worker_run_id": run,
                "auth_identity_hash": auth, "failure_kind": "quota_terminal",
            }
        def clear_pause(state, at):
            with (
                mock.patch.object(supervisor, "utc_now", return_value=at),
                mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="auth-a"),
                mock.patch.object(supervisor, "write_activity_log"),
            ):
                self.assertTrue(supervisor.clear_provider_dispatch_pause(self.config, state, "codex"))
            runtime_state.save_runtime_state(self.config, state)

        state = runtime_state.default_state()
        state["provider_guardrails"]["dispatch_pauses"]["codex"] = pause("2026-09-11T01:37:15Z", "run-a")
        runtime_state.save_runtime_state(self.config, state)
        stale_a = runtime_state.load_runtime_state(self.config)
        clear_pause(state, "2026-09-11T02:04:50Z")
        self.assertNotIn("codex", runtime_state.load_runtime_state(self.config)["provider_guardrails"]["dispatch_pauses"])

        state["provider_guardrails"]["dispatch_pauses"]["codex"] = pause("2026-09-11T02:05:00Z", "run-b", "auth-b")
        runtime_state.save_runtime_state(self.config, state)
        clear_pause(state, "2026-09-11T02:06:00Z")
        self.assertNotIn("codex", runtime_state.load_runtime_state(self.config)["provider_guardrails"]["dispatch_pauses"])

        runtime_state.save_runtime_state(self.config, stale_a)
        self.assertNotIn("codex", runtime_state.load_runtime_state(self.config)["provider_guardrails"]["dispatch_pauses"])

    def test_delayed_old_clear_does_not_replace_newer_failure_clear(self) -> None:
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")
        def pause(at, run, auth="auth-a"):
            return {
                "provider": "codex", "trigger_provider": "codex", "paused_at": at,
                "blocked_until": "2099-09-11T02:37:15Z", "worker_run_id": run,
                "auth_identity_hash": auth, "failure_kind": "quota_terminal",
            }
        def clear_pause(state, at):
            with (
                mock.patch.object(supervisor, "utc_now", return_value=at),
                mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="auth-a"),
                mock.patch.object(supervisor, "write_activity_log"),
            ):
                self.assertTrue(supervisor.clear_provider_dispatch_pause(self.config, state, "codex"))
            runtime_state.save_runtime_state(self.config, state)

        state = runtime_state.default_state()
        state["provider_guardrails"]["dispatch_pauses"]["codex"] = pause("2026-09-11T01:37:15Z", "run-a")
        runtime_state.save_runtime_state(self.config, state)
        delayed_clearer_a = runtime_state.load_runtime_state(self.config)
        clear_pause(state, "2026-09-11T02:04:50Z")
        state["provider_guardrails"]["dispatch_pauses"]["codex"] = pause("2026-09-11T02:05:00Z", "run-b")
        runtime_state.save_runtime_state(self.config, state)
        stale_b = deepcopy(state)
        clear_pause(state, "2026-09-11T02:06:00Z")
        clear_pause(delayed_clearer_a, "2026-09-11T02:07:00Z")
        runtime_state.save_runtime_state(self.config, stale_b)
        self.assertNotIn("codex", runtime_state.load_runtime_state(self.config)["provider_guardrails"]["dispatch_pauses"])

    def test_disk_clear_preserves_shared_auth_canary_fence(self) -> None:
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")
        config = deepcopy(self.config)
        config["account_pools"]["pool_b"] = {"max_concurrent": 2, "state": "healthy", "enabled": True}
        config["agents"]["codex2"] = {"id": "codex2", "provider": "codex2", "account_pool": "pool_b"}
        config["providers"]["codex2"] = {"delivery_mode": "codex", "quota_group": "codex"}

        initial = runtime_state.default_state()
        initial["provider_guardrails"]["dispatch_pauses"]["codex"] = {
            "provider": "codex", "trigger_provider": "codex", "paused_at": "2026-09-11T01:37:15Z",
            "blocked_until": "2099-09-11T02:37:15Z", "worker_run_id": "failed-run",
            "auth_identity_hash": "same-auth", "failure_kind": "quota_terminal",
        }
        initial["account_pool_runtime"]["pool_a"] = {
            "state": "cooldown", "effective_concurrency": 0, "generation": 1,
            "last_failure_at": "2026-09-11T01:37:15Z", "next_probe_at": "2099-09-11T02:37:15Z",
            "last_worker_run_id": "failed-run", "auth_identity_hash": "same-auth",
            "failure_kind": "quota_terminal",
        }
        initial["account_pool_runtime"]["pool_b"] = {
            "state": "healthy", "effective_concurrency": 2,
            "auth_identity_hash": "same-auth", "generation": 0,
        }
        runtime_state.save_runtime_state(config, initial)

        clearer = runtime_state.load_runtime_state(config)
        with (
            mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="same-auth"),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor, "utc_now", return_value="2026-09-11T02:04:50Z"),
        ):
            self.assertTrue(supervisor.clear_provider_dispatch_pause(config, clearer, "codex"))
        self.assertEqual(clearer["account_pool_runtime"]["pool_b"]["state"], "recovering")
        self.assertEqual(clearer["account_pool_runtime"]["pool_b"]["effective_concurrency"], 0)
        runtime_state.save_runtime_state(config, clearer)

        restored = runtime_state.load_runtime_state(config)
        self.assertNotIn("codex", restored["provider_guardrails"]["dispatch_pauses"])
        with mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="same-auth"):
            slots = [supervisor.account_pool_effective_concurrency(config, restored, a) for a in ("codex", "codex2")]
        self.assertLessEqual(sum(slots), 1, f"first clear/save restored shared-auth slots {slots} before any success")

    def test_new_failure_epoch_survives_stale_clear_pool_merge_both_save_orders(self) -> None:
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")
        old_time = "2099-09-11T01:37:15Z"
        clear_time = "2099-09-11T02:04:50Z"
        new_time = "2099-09-11T02:04:49Z"
        future_time = "2099-09-11T03:37:15Z"

        for failure_saved_first in (True, False):
            (self.root / "state.json").unlink(missing_ok=True)
            initial = runtime_state.default_state()
            initial["provider_guardrails"]["dispatch_pauses"]["codex"] = {
                "provider": "codex", "trigger_provider": "codex", "paused_at": old_time,
                "blocked_until": future_time, "failure_kind": "quota_terminal",
                "worker_run_id": "old-run", "auth_identity_hash": "auth-a",
            }
            initial["account_pool_runtime"]["pool_a"] = {
                "state": "cooldown", "effective_concurrency": 0, "generation": 1,
                "last_failure_at": old_time, "next_probe_at": future_time,
                "last_worker_run_id": "old-run", "auth_identity_hash": "auth-a",
                "failure_kind": "quota_terminal",
            }
            runtime_state.save_runtime_state(self.config, initial)

            clearer = runtime_state.load_runtime_state(self.config)
            failure_writer = runtime_state.load_runtime_state(self.config)

            worker = {"run_id": "new-run", "logical_agent_id": "codex", "provider": "codex"}
            with (
                mock.patch.object(supervisor, "utc_now", return_value=new_time),
                mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="auth-a"),
                mock.patch.object(supervisor, "write_activity_log"),
                mock.patch.object(supervisor.model_rotation, "rotation_enabled", return_value=False),
            ):
                self.assertTrue(supervisor.mark_provider_dispatch_paused(
                    self.config, failure_writer, "codex", "usage limit reached",
                    worker_run_id="new-run", worker=worker, failure_kind="quota_terminal",
                ))

            with (
                mock.patch.object(supervisor, "utc_now", return_value=clear_time),
                mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="auth-a"),
                mock.patch.object(supervisor, "write_activity_log"),
            ):
                self.assertTrue(supervisor.clear_provider_dispatch_pause(self.config, clearer, "codex"))

            first, second = (failure_writer, clearer) if failure_saved_first else (clearer, failure_writer)
            runtime_state.save_runtime_state(self.config, first)
            runtime_state.save_runtime_state(self.config, second)

            restored = runtime_state.load_runtime_state(self.config)
            self.assertEqual(restored["provider_guardrails"]["dispatch_pauses"]["codex"]["worker_run_id"], "new-run")
            pool = restored["account_pool_runtime"]["pool_a"]
            self.assertEqual((pool["state"], pool["last_worker_run_id"], pool["effective_concurrency"]), ("cooldown", "new-run", 0))

    def test_post_canary_new_failure_survives_equal_generation_recovery(self) -> None:
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")
        old_time = "2099-09-11T01:37:15Z"
        clear_time = "2099-09-11T02:04:50Z"
        canary_time = "2099-09-11T02:05:00Z"
        new_time = "2099-09-11T02:06:00Z"
        future_time = "2099-09-11T03:37:15Z"

        initial = runtime_state.default_state()
        initial["provider_guardrails"]["dispatch_pauses"]["codex"] = {
            "provider": "codex", "trigger_provider": "codex", "paused_at": old_time,
            "blocked_until": future_time, "failure_kind": "quota_terminal",
            "worker_run_id": "old-run", "auth_identity_hash": "auth-a",
        }
        initial["account_pool_runtime"]["pool_a"] = {
            "state": "cooldown", "effective_concurrency": 0, "generation": 1,
            "last_failure_at": old_time, "next_probe_at": future_time,
            "last_worker_run_id": "old-run", "auth_identity_hash": "auth-a",
            "failure_kind": "quota_terminal",
        }
        runtime_state.save_runtime_state(self.config, initial)

        stale_failure_writer = runtime_state.load_runtime_state(self.config)
        clearer = runtime_state.load_runtime_state(self.config)
        with (
            mock.patch.object(supervisor, "utc_now", return_value=clear_time),
            mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="auth-a"),
            mock.patch.object(supervisor, "write_activity_log"),
        ):
            self.assertTrue(supervisor.clear_provider_dispatch_pause(self.config, clearer, "codex"))
        runtime_state.save_runtime_state(self.config, clearer)

        with (
            mock.patch.object(supervisor, "utc_now", return_value=canary_time),
            mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="auth-a"),
            mock.patch.object(supervisor, "write_activity_log"),
        ):
            self.assertTrue(supervisor.record_account_pool_canary_success(
                self.config, clearer, {"logical_agent_id": "codex", "run_id": "canary-run", "started_at": canary_time, "auth_identity_hash": "auth-a"}
            ))
        runtime_state.save_runtime_state(self.config, clearer)

        worker = {"run_id": "new-run", "logical_agent_id": "codex", "provider": "codex"}
        with (
            mock.patch.object(supervisor, "utc_now", return_value=new_time),
            mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="auth-a"),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor.model_rotation, "rotation_enabled", return_value=False),
        ):
            self.assertTrue(supervisor.mark_provider_dispatch_paused(
                self.config, stale_failure_writer, "codex", "usage limit reached",
                worker_run_id="new-run", worker=worker, failure_kind="quota_terminal",
            ))
        runtime_state.save_runtime_state(self.config, stale_failure_writer)

        restored = runtime_state.load_runtime_state(self.config)
        self.assertEqual(restored["provider_guardrails"]["dispatch_pauses"]["codex"]["worker_run_id"], "new-run")
        pool = restored["account_pool_runtime"]["pool_a"]
        self.assertEqual((pool["state"], pool["last_worker_run_id"], pool["effective_concurrency"]), ("cooldown", "new-run", 0))

    def test_blind_clear_does_not_erase_new_failure_in_same_second(self) -> None:
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")
        clear_time = "2099-09-11T02:04:50Z"
        state = runtime_state.default_state()
        runtime_state.save_runtime_state(self.config, state)
        clearer = runtime_state.load_runtime_state(self.config)
        with (
            mock.patch.object(supervisor, "utc_now", return_value=clear_time),
            mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="auth-a"),
            mock.patch.object(supervisor, "write_activity_log"),
        ):
            self.assertFalse(supervisor.clear_provider_dispatch_pause(self.config, clearer, "codex"))
        runtime_state.save_runtime_state(self.config, clearer)

        writer = runtime_state.load_runtime_state(self.config)
        worker = {"run_id": "new-run", "logical_agent_id": "codex", "provider": "codex"}
        with (
            mock.patch.object(supervisor, "utc_now", return_value=clear_time),
            mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="auth-a"),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor.model_rotation, "rotation_enabled", return_value=False),
        ):
            self.assertTrue(supervisor.mark_provider_dispatch_paused(
                self.config, writer, "codex", "usage limit reached",
                worker_run_id="new-run", worker=worker, failure_kind="quota_terminal",
            ))
        runtime_state.save_runtime_state(self.config, writer)

        restored = runtime_state.load_runtime_state(self.config)
        self.assertEqual(restored["provider_guardrails"]["dispatch_pauses"]["codex"]["worker_run_id"], "new-run")
        pool = restored["account_pool_runtime"]["pool_a"]
        self.assertEqual((pool["state"], pool["last_worker_run_id"], pool["effective_concurrency"]), ("cooldown", "new-run", 0))

    def test_alias_clear_with_existing_legacy_pause_preserves_new_group_failure(self) -> None:
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")
        old_time = "2099-09-11T01:37:15Z"
        clear_time = "2099-09-11T02:04:50Z"
        future_time = "2099-09-11T03:37:15Z"
        config = deepcopy(self.config)
        config["providers"]["codex2"] = {"delivery_mode": "codex", "quota_group": "codex"}
        config["agents"]["codex2"] = {"id": "codex2", "provider": "codex2", "account_pool": "pool_a"}

        state = runtime_state.default_state()
        state["provider_guardrails"]["dispatch_pauses"]["codex2"] = {
            "provider": "codex2", "trigger_provider": "codex2", "paused_at": old_time,
            "blocked_until": future_time, "failure_kind": "quota_terminal",
            "worker_run_id": "legacy-alias-run", "auth_identity_hash": "auth-a",
        }
        runtime_state.save_runtime_state(config, state)

        clearer = runtime_state.load_runtime_state(config)
        with (
            mock.patch.object(supervisor, "utc_now", return_value=clear_time),
            mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="auth-a"),
            mock.patch.object(supervisor, "write_activity_log"),
        ):
            self.assertTrue(supervisor.clear_provider_dispatch_pause(config, clearer, "codex2"))
        self.assertIsNone(clearer["provider_guardrails"]["cleared_pauses"]["codex"]["cleared_paused_at"])
        runtime_state.save_runtime_state(config, clearer)

        writer = runtime_state.load_runtime_state(config)
        worker = {"run_id": "new-run", "logical_agent_id": "codex", "provider": "codex"}
        with (
            mock.patch.object(supervisor, "utc_now", return_value=clear_time),
            mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="auth-a"),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor.model_rotation, "rotation_enabled", return_value=False),
        ):
            self.assertTrue(supervisor.mark_provider_dispatch_paused(
                config, writer, "codex", "usage limit reached",
                worker_run_id="new-run", worker=worker, failure_kind="quota_terminal",
            ))
        runtime_state.save_runtime_state(config, writer)

        restored = runtime_state.load_runtime_state(config)
        self.assertEqual(restored["provider_guardrails"]["dispatch_pauses"].get("codex", {}).get("worker_run_id"), "new-run")

    def test_distinct_failure_run_survives_stale_clear_same_second(self) -> None:
        (self.root / "event-queue.jsonl").write_text("", encoding="utf-8")
        old_time = "2099-09-11T02:04:50Z"
        new_time = "2099-09-11T02:04:50Z"
        config = deepcopy(self.config)

        for failure_saved_first in (True, False):
            Path(config["paths"]["state_file"]).write_text("{}", encoding="utf-8")
            state = runtime_state.default_state()
            state["provider_guardrails"]["dispatch_pauses"]["codex"] = {
                "provider": "codex", "trigger_provider": "codex", "paused_at": old_time,
                "blocked_until": "2099-09-11T03:37:15Z", "failure_kind": "quota_terminal",
                "worker_run_id": "old-run", "auth_identity_hash": "auth-a",
            }
            state["account_pool_runtime"]["pool_a"] = {
                "state": "cooldown", "effective_concurrency": 0, "generation": 1,
                "last_failure_at": old_time, "next_probe_at": "2099-09-11T03:37:15Z",
                "last_worker_run_id": "old-run", "auth_identity_hash": "auth-a",
                "failure_kind": "quota_terminal",
            }
            runtime_state.save_runtime_state(config, state)
            clearer = runtime_state.load_runtime_state(config)
            failure_writer = runtime_state.load_runtime_state(config)

            with (
                mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="auth-a"),
                mock.patch.object(supervisor, "write_activity_log"),
                mock.patch.object(supervisor, "utc_now", return_value=new_time),
                mock.patch.object(supervisor.model_rotation, "rotation_enabled", return_value=False),
            ):
                supervisor.mark_provider_dispatch_paused(
                    config, failure_writer, "codex", "usage limit reached", worker_run_id="new-run",
                    worker={"run_id": "new-run", "logical_agent_id": "codex", "provider": "codex"},
                    failure_kind="quota_terminal",
                )
            with (
                mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="auth-a"),
                mock.patch.object(supervisor, "write_activity_log"),
                mock.patch.object(supervisor, "utc_now", return_value="2099-09-11T02:04:52Z"),
            ):
                self.assertTrue(supervisor.clear_provider_dispatch_pause(config, clearer, "codex"))

            snapshots = (failure_writer, clearer) if failure_saved_first else (clearer, failure_writer)
            for snapshot in snapshots:
                runtime_state.save_runtime_state(config, snapshot)
            restored = runtime_state.load_runtime_state(config)
            self.assertEqual(restored["provider_guardrails"]["dispatch_pauses"]["codex"]["worker_run_id"], "new-run")
            pool = restored["account_pool_runtime"]["pool_a"]
            self.assertEqual(
                (pool["state"], pool["last_worker_run_id"], pool["effective_concurrency"]),
                ("cooldown", "new-run", 0),
            )
            self.assertEqual(pool["last_failure_at"], new_time)
            self.assertEqual(pool["next_probe_at"], "2099-09-11T03:37:15Z")


@pytest.mark.parametrize("stale_on_disk", [False, True])
def test_cleared_old_run_cooldown_cannot_resurrect_after_new_run_also_cleared(tmp_path, stale_on_disk):
    config = {
        "paths": {
            "state_file": str(tmp_path / "state.json"),
            "event_queue": str(tmp_path / "events.jsonl"),
            "activity_log": str(tmp_path / "activity.jsonl"),
        },
        "account_pools": {"pool_a": {"max_concurrent": 2, "state": "healthy", "enabled": True}},
        "agents": {"codex": {"id": "codex", "provider": "codex", "account_pool": "pool_a"}},
        "providers": {"codex": {"delivery_mode": "codex", "quota_group": "codex"}},
    }
    Path(config["paths"]["event_queue"]).write_text("")
    state = runtime_state.default_state()
    failure_time = "2099-09-11T02:04:50Z"
    with (
        mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="fixture-auth"),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor.model_rotation, "rotation_enabled", return_value=False),
    ):
        with mock.patch.object(supervisor, "utc_now", return_value=failure_time):
            supervisor.mark_provider_dispatch_paused(
                config, state, "codex", "usage limit reached", worker_run_id="run-a",
                worker={"run_id": "run-a", "logical_agent_id": "codex", "provider": "codex"},
                failure_kind="quota_terminal",
            )
        runtime_state.save_runtime_state(config, state)
        stale_run_a = runtime_state.load_runtime_state(config)

        with mock.patch.object(supervisor, "utc_now", return_value=failure_time):
            assert supervisor.clear_provider_dispatch_pause(config, state, "codex")
        runtime_state.save_runtime_state(config, state)

        with mock.patch.object(supervisor, "utc_now", return_value=failure_time):
            supervisor.mark_provider_dispatch_paused(
                config, state, "codex", "usage limit reached", worker_run_id="run-b",
                worker={"run_id": "run-b", "logical_agent_id": "codex", "provider": "codex"},
                failure_kind="quota_terminal",
            )
        runtime_state.save_runtime_state(config, state)
        assert state["account_pool_runtime"]["pool_a"]["last_worker_run_id"] == "run-b"

        with mock.patch.object(supervisor, "utc_now", return_value="2099-09-11T02:04:52Z"):
            assert supervisor.clear_provider_dispatch_pause(config, state, "codex")
        runtime_state.save_runtime_state(config, state)
        before_stale_save = deepcopy(state["account_pool_runtime"]["pool_a"])
        assert before_stale_save["state"] == "recovering"
        assert before_stale_save["last_worker_run_id"] == "run-b"

        if stale_on_disk:
            Path(config["paths"]["state_file"]).write_text(json.dumps(stale_run_a))
            runtime_state.save_runtime_state(config, state)
        else:
            runtime_state.save_runtime_state(config, stale_run_a)
        restored = runtime_state.load_runtime_state(config)
        assert not restored["provider_guardrails"]["dispatch_pauses"]
        assert restored["account_pool_runtime"]["pool_a"] == before_stale_save


def _quota_auth_config():
    return {
        "account_pools": {
            "pool_a": {"max_concurrent": 3, "enabled": True},
            "pool_b": {"max_concurrent": 3, "enabled": True},
        },
        "agents": {
            "codex": {"id": "codex", "provider": "codex", "account_pool": "pool_a"},
            "codex2": {"id": "codex2", "provider": "codex2", "account_pool": "pool_b"},
        },
        "providers": {
            "codex": {"delivery_mode": "codex", "quota_group": "codex"},
            "codex2": {"delivery_mode": "codex", "quota_group": "codex"},
        },
    }


@pytest.mark.parametrize("current_auth,pool_auth", [("auth-a", "auth-a"), ("auth-b", "auth-a"), ("auth-b", "auth-b")])
def test_own_pool_success_requires_current_dispatch_auth(current_auth, pool_auth):
    config = _quota_auth_config()
    state = {"account_pool_runtime": {
        "pool_a": {
            "state": "recovering", "effective_concurrency": 1,
            "auth_identity_hash": pool_auth, "last_probe_at": "2026-09-11T02:05:00Z",
        },
    }}
    worker = {
        "run_id": "canary-on-a", "logical_agent_id": "codex", "provider": "codex",
        "started_at": "2026-09-11T02:05:00Z", "auth_identity_hash": "auth-a",
        "status": "completed", "runner_status": "completed", "exit_code": 0,
    }
    with (
        mock.patch.object(supervisor, "provider_auth_identity_hash", return_value=current_auth),
        mock.patch.object(supervisor, "write_activity_log"),
    ):
        supervisor.record_account_pool_canary_success(config, state, worker)
        capacity = supervisor.account_pool_effective_concurrency(config, state, "codex")
    if current_auth == "auth-a":
        assert capacity == 3
    else:
        assert capacity <= 1, "Auth A success restored full capacity for current, unverified auth B"


@pytest.mark.parametrize("current_auth", ["auth-a", "auth-b"])
def test_late_failure_does_not_fence_new_auth_sibling(current_auth):
    config = _quota_auth_config()
    state = {"account_pool_runtime": {
        "pool_a": {"state": "healthy", "effective_concurrency": 3, "auth_identity_hash": current_auth},
        "pool_b": {"state": "healthy", "effective_concurrency": 3, "auth_identity_hash": current_auth},
    }}
    sibling_before = deepcopy(state["account_pool_runtime"]["pool_b"])
    failed_worker = {
        "run_id": "old-worker-on-a", "logical_agent_id": "codex", "provider": "codex",
        "started_at": "2026-09-11T02:05:00Z", "auth_identity_hash": "auth-a",
    }
    with (
        mock.patch.object(supervisor, "provider_auth_identity_hash", return_value=current_auth),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "utc_now", return_value="2026-09-11T02:06:00Z"),
    ):
        supervisor.mark_account_pool_cooldown(
            config, state, failed_worker, "quota exhausted", failure_kind="quota_terminal",
            blocked_until=datetime(2026, 9, 11, 3, 0, tzinfo=UTC),
        )
    if current_auth == "auth-a":
        assert state["account_pool_runtime"]["pool_b"]["state"] == "cooldown"
    else:
        assert state["account_pool_runtime"]["pool_b"] == sibling_before


@pytest.mark.parametrize("failure_kind", ["auth", "quota_terminal"])
@pytest.mark.parametrize("stale_save_after_clear", [False, True])
def test_clear_does_not_restore_auth_cooldown_from_pre_failure_writer(tmp_path, failure_kind, stale_save_after_clear):
    config = {
        "paths": {
            "state_file": str(tmp_path / "state.json"),
            "event_queue": str(tmp_path / "events.jsonl"),
            "activity_log": str(tmp_path / "activity.jsonl"),
        },
        "account_pools": {"pool_a": {"max_concurrent": 3, "enabled": True, "state": "healthy"}},
        "agents": {"codex": {"id": "codex", "provider": "codex", "account_pool": "pool_a"}},
        "providers": {"codex": {"delivery_mode": "codex", "quota_group": "codex"}},
    }
    Path(config["paths"]["event_queue"]).write_text("")
    state = runtime_state.default_state()
    state["account_pool_runtime"]["pool_a"] = {
        "state": "healthy", "effective_concurrency": 3, "generation": 0,
        "auth_identity_hash": "fixture-auth",
    }
    runtime_state.save_runtime_state(config, state)
    old_healthy_writer = runtime_state.load_runtime_state(config)
    failure_writer = runtime_state.load_runtime_state(config)
    with (
        mock.patch.object(supervisor, "provider_auth_identity_hash", return_value="fixture-auth"),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor.model_rotation, "rotation_enabled", return_value=False),
    ):
        with mock.patch.object(supervisor, "utc_now", return_value="2099-09-11T02:00:00Z"):
            assert supervisor.mark_provider_dispatch_paused(
                config, failure_writer, "codex", "authentication failed" if failure_kind == "auth" else "usage limit reached",
                worker_run_id="failure-run", failure_kind=failure_kind,
                worker={"run_id": "failure-run", "logical_agent_id": "codex", "provider": "codex", "auth_identity_hash": "fixture-auth"},
            )
        runtime_state.save_runtime_state(config, failure_writer)
        assert runtime_state.load_runtime_state(config)["account_pool_runtime"]["pool_a"]["state"] == "cooldown"
        clearer = runtime_state.load_runtime_state(config)
        if not stale_save_after_clear:
            runtime_state.save_runtime_state(config, old_healthy_writer)
        with mock.patch.object(supervisor, "utc_now", return_value="2099-09-11T02:01:00Z"):
            assert supervisor.clear_provider_dispatch_pause(config, clearer, "codex")
        expected = "cooldown" if failure_kind == "auth" else "recovering"
        assert clearer["account_pool_runtime"]["pool_a"]["state"] == expected
        runtime_state.save_runtime_state(config, clearer)
        assert runtime_state.load_runtime_state(config)["account_pool_runtime"]["pool_a"]["state"] == expected
        if stale_save_after_clear:
            runtime_state.save_runtime_state(config, old_healthy_writer)
        restored = runtime_state.load_runtime_state(config)
        pool = restored["account_pool_runtime"]["pool_a"]
        capacity = supervisor.account_pool_effective_concurrency(config, restored, "codex")
        assert (pool["state"], capacity) == (expected, 0 if failure_kind == "auth" else 1), pool


class PoolFailureClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2099, 9, 11, 1, 0, tzinfo=UTC)


@pytest.mark.parametrize('failure_kind', ['quota_terminal', 'auth'])
def test_rotated_auth_canary_survives_real_disk_save(tmp_path, failure_kind):
    config = {
        'paths': {
            'state_file': str(tmp_path / 'state.json'),
            'event_queue': str(tmp_path / 'events.jsonl'),
            'activity_log': str(tmp_path / 'activity.jsonl'),
        },
        'account_pools': {'pool_a': {'max_concurrent': 3, 'enabled': True, 'state': 'healthy'}},
        'agents': {'codex': {'id': 'codex', 'provider': 'codex', 'account_pool': 'pool_a'}},
        'providers': {'codex': {'delivery_mode': 'codex', 'quota_group': 'codex'}},
    }
    Path(config['paths']['event_queue']).write_text('')
    state = runtime_state.default_state()
    worker = {'run_id': 'old-auth-failure', 'logical_agent_id': 'codex', 'provider': 'codex', 'auth_identity_hash': 'auth-a'}
    with (
        mock.patch.object(supervisor, 'provider_auth_identity_hash', return_value='auth-a'),
        mock.patch.object(supervisor, 'datetime', PoolFailureClock),
        mock.patch.object(supervisor, 'utc_now', return_value='2099-09-11T01:00:00Z'),
        mock.patch.object(supervisor, 'write_activity_log'),
        mock.patch.object(supervisor.model_rotation, 'rotation_enabled', return_value=False),
    ):
        assert supervisor.mark_provider_dispatch_paused(
            config, state, 'codex', 'usage limit reached' if failure_kind == 'quota_terminal' else 'authentication failed',
            worker_run_id=worker['run_id'], worker=worker, failure_kind=failure_kind,
        )
    runtime_state.save_runtime_state(config, state)
    rotated_writer = runtime_state.load_runtime_state(config)
    assert rotated_writer['account_pool_runtime']['pool_a']['state'] == 'cooldown'
    with (
        mock.patch.object(supervisor, 'provider_auth_identity_hash', return_value='auth-b'),
        mock.patch.object(supervisor, 'write_activity_log'),
        mock.patch.object(supervisor, 'utc_now', return_value='2099-09-11T01:01:00Z'),
    ):
        assert supervisor.expire_provider_dispatch_pauses(config, rotated_writer)
        lifecycle, entry = supervisor.account_pool_runtime_state(
            config, rotated_writer, 'codex', now=datetime(2099, 9, 11, 1, 1, tzinfo=UTC)
        )
    assert (lifecycle, entry['auth_identity_hash'], entry['effective_concurrency']) == ('recovering', 'auth-b', 1)
    runtime_state.save_runtime_state(config, rotated_writer)
    restored = runtime_state.load_runtime_state(config)
    pool = restored['account_pool_runtime']['pool_a']
    assert (pool['state'], pool['auth_identity_hash'], pool['effective_concurrency']) == ('recovering', 'auth-b', 1), pool

    # A stale writer for A cannot undo B's admitted recovery.
    runtime_state.save_runtime_state(config, state)
    restored = runtime_state.load_runtime_state(config)
    assert restored['account_pool_runtime']['pool_a']['auth_identity_hash'] == 'auth-b'
    assert restored['account_pool_runtime']['pool_a']['state'] == 'recovering'
    stale_b = deepcopy(restored)

    # Retain predecessor evidence across more than one credential rotation.
    with mock.patch.object(supervisor, 'provider_auth_identity_hash', return_value='auth-c'):
        lifecycle, entry = supervisor.account_pool_runtime_state(
            config, restored, 'codex', now=datetime(2099, 9, 11, 1, 2, tzinfo=UTC)
        )
    assert lifecycle == 'recovering'
    runtime_state.save_runtime_state(config, restored)
    for stale in [state, stale_b]:
        runtime_state.save_runtime_state(config, stale)
        persisted = runtime_state.load_runtime_state(config)['account_pool_runtime']['pool_a']
        assert (persisted['state'], persisted['auth_identity_hash'], persisted['effective_concurrency']) == ('recovering', 'auth-c', 1)

    # The predecessor proof cannot erase a different, later failure on C.
    stale_recovery = runtime_state.load_runtime_state(config)
    later = deepcopy(stale_recovery)
    later_worker = {'run_id': 'later-auth-c-failure', 'logical_agent_id': 'codex', 'provider': 'codex', 'auth_identity_hash': 'auth-c'}
    with (
        mock.patch.object(supervisor, 'provider_auth_identity_hash', return_value='auth-c'),
        mock.patch.object(supervisor, 'utc_now', return_value='2099-09-11T01:03:00Z'),
        mock.patch.object(supervisor, 'write_activity_log'),
        mock.patch.object(supervisor.model_rotation, 'rotation_enabled', return_value=False),
    ):
        supervisor.mark_account_pool_cooldown(
            config, later, later_worker, 'later authentication failure', failure_kind='auth',
            blocked_until=datetime(2099, 9, 11, 2, 0, tzinfo=UTC),
        )
    runtime_state.save_runtime_state(config, later)
    runtime_state.save_runtime_state(config, stale_recovery)
    persisted = runtime_state.load_runtime_state(config)['account_pool_runtime']['pool_a']
    assert persisted['state'] == 'cooldown'
    assert persisted['auth_identity_hash'] == 'auth-c'
    assert persisted['last_worker_run_id'] == 'later-auth-c-failure'


class PoolExpiryClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2099, 9, 11, 3, 0, tzinfo=UTC)


@pytest.mark.parametrize('stale_save', [False, True])
@pytest.mark.parametrize('prior_epoch', [False, True])
def test_provider_expiry_does_not_allow_pre_failure_healthy_to_bypass_canary(tmp_path, stale_save, prior_epoch):
    config = {
        'paths': {
            'state_file': str(tmp_path / 'state.json'),
            'event_queue': str(tmp_path / 'events.jsonl'),
            'activity_log': str(tmp_path / 'activity.jsonl'),
        },
        'account_pools': {'pool_a': {'max_concurrent': 3, 'enabled': True, 'state': 'healthy'}},
        'agents': {'codex': {'id': 'codex', 'provider': 'codex', 'account_pool': 'pool_a'}},
        'providers': {'codex': {'delivery_mode': 'codex', 'quota_group': 'codex'}},
    }
    Path(config['paths']['event_queue']).write_text('')
    state = runtime_state.default_state()
    state['account_pool_runtime']['pool_a'] = {
        'state': 'healthy', 'generation': 0, 'effective_concurrency': 3, 'auth_identity_hash': 'auth-a'
    }
    if prior_epoch:
        state['account_pool_runtime']['pool_a'].update(
            last_failure_at='2099-09-11T01:00:00Z',
            last_worker_run_id='earlier-same-second-failure',
            last_recovered_at='2099-09-11T01:00:00Z',
        )
    runtime_state.save_runtime_state(config, state)
    pre_failure_writer = runtime_state.load_runtime_state(config)
    worker = {'run_id': 'failure-run', 'logical_agent_id': 'codex', 'provider': 'codex', 'auth_identity_hash': 'auth-a'}
    with (
        mock.patch.object(supervisor, 'provider_auth_identity_hash', return_value='auth-a'),
        mock.patch.object(supervisor, 'datetime', PoolFailureClock),
        mock.patch.object(supervisor, 'utc_now', return_value='2099-09-11T01:00:00Z'),
        mock.patch.object(supervisor, 'write_activity_log'),
        mock.patch.object(supervisor.model_rotation, 'rotation_enabled', return_value=False),
    ):
        assert supervisor.mark_provider_dispatch_paused(
            config, state, 'codex', 'usage limit reached',
            worker_run_id=worker['run_id'], worker=worker, failure_kind='quota_terminal',
        )
    runtime_state.save_runtime_state(config, state)
    with (
        mock.patch.object(supervisor, 'provider_auth_identity_hash', return_value='auth-a'),
        mock.patch.object(supervisor, 'datetime', PoolExpiryClock),
        mock.patch.object(supervisor, 'utc_now', return_value='2099-09-11T03:00:00Z'),
        mock.patch.object(supervisor, 'write_activity_log'),
    ):
        assert supervisor.expire_provider_dispatch_pauses(config, state)
    runtime_state.save_runtime_state(config, state)
    assert state['account_pool_runtime']['pool_a']['state'] == 'cooldown'
    if stale_save:
        runtime_state.save_runtime_state(config, pre_failure_writer)
    restored = runtime_state.load_runtime_state(config)
    assert not restored['provider_guardrails']['dispatch_pauses']
    with (
        mock.patch.object(supervisor, 'provider_auth_identity_hash', return_value='auth-a'),
        mock.patch.object(supervisor, 'datetime', PoolExpiryClock),
    ):
        capacity = supervisor.account_pool_effective_concurrency(config, restored, 'codex')
    assert capacity <= 1, restored['account_pool_runtime']['pool_a']


# U+2028, U+2029 and U+0085 end a line for str.splitlines but not for a file.
UNICODE_LINE_BREAKS = ("\u2028", "\u2029", "\x85")


def _queue_config(tmp_path):
    return {"paths": {"state_file": str(tmp_path / "state.json"), "event_queue": str(tmp_path / "event-queue.jsonl")}}


def _rows(*messages):
    return [{"event_id": f"evt-{index}", "message": message} for index, message in enumerate(messages)]


def _jsonl(rows, end="\n"):
    return end.join(json.dumps(row, ensure_ascii=False) for row in rows) + end


QUEUE_FILES = {
    "missing file": (None, []),
    "empty file": ("", []),
    "blank lines": ("\n" + _jsonl(_rows("a", "b"), end="\n   \n\n"), _rows("a", "b")),
    "crlf": (_jsonl(_rows("a", "b"), end="\r\n"), _rows("a", "b")),
    "no final line break": (_jsonl(_rows("a", "b")).rstrip("\n"), _rows("a", "b")),
    "U+2028": (_jsonl(_rows("a\u2028b", "c")), _rows("a\u2028b", "c")),
    "U+2029": (_jsonl(_rows("a\u2029b", "c")), _rows("a\u2029b", "c")),
    "U+0085": (_jsonl(_rows("a\x85b", "c")), _rows("a\x85b", "c")),
    "bad row": (_jsonl(_rows("a")) + "{bad\n" + _jsonl(_rows("b")), json.JSONDecodeError),
    "not utf-8": (b'{"event_id": "\xff"}\n', UnicodeDecodeError),
}


@pytest.mark.parametrize("content,expected", QUEUE_FILES.values(), ids=QUEUE_FILES.keys())
def test_queue_reads_the_same_with_and_without_a_deadline(tmp_path, content, expected):
    config = _queue_config(tmp_path)
    if content is not None:
        (tmp_path / "event-queue.jsonl").write_bytes(content if isinstance(content, bytes) else content.encode())

    def outcome(deadline):
        with mock.patch.object(runtime_state.time, "sleep") as sleep:
            try:
                result = runtime_state.load_event_queue(config, deadline=deadline)
            except Exception as exc:
                result = type(exc)
        return result, sleep.call_count

    retries = 9 if expected is json.JSONDecodeError else 0
    assert outcome(None) == (expected, retries)
    assert outcome(time.monotonic() + 60) == (expected, retries)
    # Out of time, no file has an answer: not even one that is missing or empty.
    assert outcome(time.monotonic() - 1) == (TimeoutError, 0)


@pytest.mark.parametrize(
    "name,slow",
    [("missing file", "open"), ("empty file", "open"), ("crlf", "open"), ("crlf", "parse"), ("bad row", "open"), ("bad row", "parse")],
)
def test_queue_outcome_known_after_the_deadline_is_refused(tmp_path, name, slow):
    config, path = _queue_config(tmp_path), tmp_path / "event-queue.jsonl"
    content, _expected = QUEUE_FILES[name]
    if content is not None:
        path.write_bytes(content.encode())
    clock, attempts = [100.0], []
    real_open, real_loads = Path.open, json.loads

    def open_late(self, *args, **kwargs):
        attempts.append(self)
        # The last attempt alone is slow: its outcome would otherwise be final.
        last = name != "bad row" or len(attempts) == runtime_state.EVENT_QUEUE_READ_ATTEMPTS
        if self == path and slow == "open" and last:
            clock[0] = 200.0
        return real_open(self, *args, **kwargs)

    def loads_late(text, **kwargs):
        if slow == "parse" and (name != "bad row" or len(attempts) == runtime_state.EVENT_QUEUE_READ_ATTEMPTS):
            clock[0] = 200.0
        return real_loads(text, **kwargs)

    with (
        mock.patch.object(runtime_state.time, "monotonic", side_effect=lambda: clock[0]),
        mock.patch.object(runtime_state.time, "sleep"),
        mock.patch.object(Path, "open", open_late),
        mock.patch.object(runtime_state.json, "loads", side_effect=loads_late),
        pytest.raises(TimeoutError),
    ):
        runtime_state.load_event_queue(config, deadline=150.0)
    assert len(attempts) == (runtime_state.EVENT_QUEUE_READ_ATTEMPTS if name == "bad row" else 1)


def test_one_large_row_is_whole_or_refused(tmp_path):
    """One physical row of 24 MB: read and parsed for real, with and without the time for it."""
    config, path = _queue_config(tmp_path), tmp_path / "event-queue.jsonl"
    rows = [{"event_id": "evt-large", "parts": ["x" * 1000 + "\u2028"] * 24_000}]
    path.write_text(_jsonl(rows), encoding="utf-8")
    started = time.monotonic()
    assert runtime_state.load_event_queue(config) == rows
    whole = time.monotonic() - started
    assert runtime_state.load_event_queue(config, deadline=time.monotonic() + 60 + 20 * whole) == rows
    # Time for a part of it only, then for hardly any.
    for budget in (min(whole / 4, 0.05), 0.001):
        with pytest.raises(TimeoutError):
            runtime_state.load_event_queue(config, deadline=time.monotonic() + budget)


def test_queue_that_arrives_slowly_is_refused_at_the_deadline(tmp_path):
    """A pipe fed piece by piece stands for a disk that answers slowly."""
    config, path = _queue_config(tmp_path), tmp_path / "event-queue.jsonl"
    os.mkfifo(path)
    row = json.dumps({"event_id": "evt-slow", "payload": "x" * 20_000}).encode() + b"\n"
    stop = threading.Event()

    def feed():
        with path.open("wb", buffering=0) as pipe, contextlib.suppress(BrokenPipeError):
            for start in range(0, len(row), 200):
                if stop.wait(0.05):
                    return
                pipe.write(row[start:start + 200])

    writer = threading.Thread(target=feed)
    writer.start()
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            runtime_state.load_event_queue(config, deadline=started + 0.5)
        # The whole row takes five seconds to arrive.
        assert 0.5 <= time.monotonic() - started < 3
    finally:
        stop.set()
        writer.join(timeout=10)
    assert not writer.is_alive()


@pytest.mark.parametrize(
    "arrives",
    [None, b'{"event_id": "evt-', b'{"event_id": "evt-1"}\n', b'{"event_id": "\xff"}\n'],
    ids=["nothing, not even a writer", "half a row", "every row but the end of the file", "bytes that are no text"],
)
def test_queue_read_that_blocks_ends_at_the_deadline_and_reads_again_later(tmp_path, arrives):
    """One open or one read that does not return, with nothing in between to look at a clock."""
    config, path = _queue_config(tmp_path), tmp_path / "event-queue.jsonl"
    os.mkfifo(path)
    found = path.stat()
    name = ("event queue", str(path), (found.st_dev, found.st_ino))
    # Open for both, so that neither end waits here. Until it is closed, the
    # reader gets no end of file; without it, its own open does not return.
    pipe = None if arrives is None else os.open(path, os.O_RDWR)
    try:
        if pipe is not None:
            os.write(pipe, arrives)
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            runtime_state.load_event_queue(config, deadline=started + 0.5)
        assert 0.5 <= time.monotonic() - started < 5
        late = worktree_cleanliness._LATE_CALLS[name]
        assert late.is_alive()
        # While it hangs, the next round neither waits for it nor joins it.
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            runtime_state.load_event_queue(config, deadline=started + 60)
        assert time.monotonic() - started < 5
        assert worktree_cleanliness._LATE_CALLS[name] is late
    finally:
        if pipe is None:
            pipe = os.open(path, os.O_RDWR)
        os.close(pipe)
    late.join(timeout=30)
    assert not late.is_alive()
    path.unlink()
    path.write_text(_jsonl(_rows("a\u2028b")), encoding="utf-8")
    assert runtime_state.load_event_queue(config, deadline=time.monotonic() + 60) == _rows("a\u2028b")


@pytest.mark.parametrize("stalled_in", ["open of a pipe", "read of a pipe", "open of a file"])
def test_queue_that_was_replaced_is_read_while_the_old_one_still_hangs(tmp_path, stalled_in):
    """The file under the path is a new one: whoever still waits for the old one does not stand in its way."""
    config, path = _queue_config(tmp_path), tmp_path / "event-queue.jsonl"
    old, kept, appended = _rows("old", "kept\u2028", "appended")
    release, readers, pipe = threading.Event(), [], None
    real_open, snapshot = Path.open, contextlib.nullcontext()
    if stalled_in == "open of a file":
        path.write_text(_jsonl([old, kept]), encoding="utf-8")
    else:
        os.mkfifo(path)
        # Whoever compacts the queue has read it before: here no second reader
        # could, without giving the first one its end of the file as well.
        snapshot = mock.patch.object(runtime_state, "load_event_queue", return_value=[old, kept])
        if stalled_in == "read of a pipe":
            pipe = os.open(path, os.O_RDWR)
            os.write(pipe, _jsonl([old]).encode())

    def open_queue(self, *args, **kwargs):
        if self == path and args[:1] == ("rb",) and threading.current_thread() is not threading.main_thread():
            readers.append(threading.current_thread())
            if stalled_in == "open of a file" and len(readers) == 1:
                release.wait(60)
        return real_open(self, *args, **kwargs)

    def late_reads():
        return [thread for thread in readers if thread.is_alive()]

    hanging = os.open(path, os.O_RDONLY | os.O_NONBLOCK) if stalled_in == "open of a pipe" else None
    try:
        with mock.patch.object(Path, "open", open_queue):
            for budget in (0.5, 60):
                with pytest.raises(TimeoutError):
                    runtime_state.load_event_queue(config, deadline=time.monotonic() + budget)
                # One and the same file is waited for once.
                assert len(readers) == len(late_reads()) == 1
            with snapshot:
                runtime_state.replace_event_queue(config, original_events=[old, kept], retained_events=[kept])
            for expected in ([kept], [kept, appended]):
                assert runtime_state.load_event_queue(config, deadline=time.monotonic() + 30) == expected
                assert late_reads() == readers[:1]
                assert runtime_state.load_event_queue(config) == expected
                with path.open("a", encoding="utf-8") as queue:
                    queue.write(_jsonl([appended]))
    finally:
        release.set()
        if hanging is not None:
            # The old pipe has no name any more; its reader goes on once there is a writer.
            os.close(os.open(f"/proc/self/fd/{hanging}", os.O_WRONLY | os.O_NONBLOCK))
            os.close(hanging)
        if pipe is not None:
            os.close(pipe)
    for thread in readers:
        thread.join(30)
        assert not thread.is_alive()


@pytest.mark.parametrize("replaced", ["before it is opened", "after it was opened", "after its last row"])
def test_queue_that_is_replaced_while_it_is_read_is_read_anew(tmp_path, replaced):
    """All of it in time: only the file that is there at the end says which events are left."""
    config, path = _queue_config(tmp_path), tmp_path / "event-queue.jsonl"
    removed, kept = _rows("removed", "kept\u2028")
    path.write_text(_jsonl([removed, kept]), encoding="utf-8")
    real_open, real_loads, done = Path.open, json.loads, []

    def replace(at):
        if at == replaced and not done:
            done.append(at)
            runtime_state.replace_event_queue(config, original_events=[removed, kept], retained_events=[kept])

    def open_queue(self, *args, **kwargs):
        if self == path:
            replace("before it is opened")
        handle = real_open(self, *args, **kwargs)
        if self == path:
            replace("after it was opened")
        return handle

    def loads(text, **kwargs):
        row = real_loads(text, **kwargs)
        if row == kept:
            replace("after its last row")
        return row

    with mock.patch.object(Path, "open", open_queue), mock.patch.object(runtime_state.json, "loads", loads):
        assert runtime_state.load_event_queue(config, deadline=time.monotonic() + 60) == [kept]
    assert done == [replaced]


def test_the_state_of_the_queue_file_tells_whether_rows_read_before_are_still_the_queue(tmp_path):
    config, path = _queue_config(tmp_path), tmp_path / "event-queue.jsonl"
    removed, kept = _rows("one", "two")

    def state():
        return runtime_state.event_queue_file_state(config, deadline=time.monotonic() + 60)

    seen = [state()]
    assert seen == [None]
    path.write_text(_jsonl([removed, kept]), encoding="utf-8")
    first = state()
    runtime_state.load_event_queue(config, deadline=time.monotonic() + 60)
    assert state() == first is not None
    seen.append(first)
    # Two replacements may give the new file the number of the first one.
    for before, after in (([removed, kept], [kept]), ([kept], [])):
        runtime_state.replace_event_queue(config, original_events=before, retained_events=after)
        seen.append(state())
    for text in (_jsonl([removed]), _jsonl([kept])):
        time.sleep(0.02)
        path.write_text(text, encoding="utf-8")
        seen.append(state())
    assert len(set(seen)) == len(seen)
    with pytest.raises(TimeoutError):
        runtime_state.event_queue_file_state(config, deadline=time.monotonic())


@pytest.mark.parametrize("budget", [None, 60])
def test_queue_row_still_being_written_is_read_again(tmp_path, budget):
    config, path, rows = _queue_config(tmp_path), tmp_path / "event-queue.jsonl", _rows("a", "b\u2028c")
    whole = _jsonl(rows)
    path.write_text(whole[:-5], encoding="utf-8")
    with mock.patch.object(
        runtime_state.time, "sleep", side_effect=lambda _: path.write_text(whole, encoding="utf-8")
    ) as sleep:
        deadline = None if budget is None else time.monotonic() + budget
        assert runtime_state.load_event_queue(config, deadline=deadline) == rows
    sleep.assert_called_once()


def test_every_queue_reader_finds_an_event_with_unicode_line_breaks(tmp_path):
    config, path = _queue_config(tmp_path), tmp_path / "event-queue.jsonl"

    def enqueue(task_id):
        return runtime_state.enqueue_event(config, {
            "task_id": task_id, "target_agent": "codex", "provider": "codex", "reason": "test",
            "message": "x".join(["", *UNICODE_LINE_BREAKS, ""]),
        })

    first = enqueue("QUEUE-FIRST")
    assert all(char in path.read_text(encoding="utf-8") for char in UNICODE_LINE_BREAKS)
    state = runtime_state.load_runtime_state(config)
    assert list(state["queue"]["events"]) == [first["event_id"]]
    # Appended after this writer read the queue: only the save can have found it.
    second = enqueue("QUEUE-SECOND")
    runtime_state.queue_event_record(state, first["event_id"])["status"] = "started"
    runtime_state.save_runtime_state(config, state)
    assert {key: record["status"] for key, record in state["queue"]["events"].items()} == {
        first["event_id"]: "started", second["event_id"]: "queued",
    }
    runtime_state.replace_event_queue(config, original_events=[first], retained_events=[])
    assert runtime_state.load_event_queue(config) == [second]


@pytest.mark.parametrize("entry", ["load_runtime_state", "save_runtime_state", "load_event_queue", "replace_event_queue"])
def test_every_queue_reader_refuses_a_bad_row(tmp_path, entry):
    config, path = _queue_config(tmp_path), tmp_path / "event-queue.jsonl"
    call = {
        "load_runtime_state": lambda: runtime_state.load_runtime_state(config),
        "save_runtime_state": lambda: runtime_state.save_runtime_state(config, runtime_state.default_state()),
        "load_event_queue": lambda: runtime_state.load_event_queue(config),
        "replace_event_queue": lambda: runtime_state.replace_event_queue(config, original_events=[], retained_events=[]),
    }[entry]
    path.write_text("{bad\n", encoding="utf-8")
    with mock.patch.object(runtime_state.time, "sleep"), pytest.raises(json.JSONDecodeError):
        call()
    assert path.read_text(encoding="utf-8") == "{bad\n"
    assert not (tmp_path / "state.json").exists()
