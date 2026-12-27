#!/usr/bin/env python3
"""Focused regression tests for registry-owned worker worktree authority."""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import errno
import hashlib
import json
import os
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))
MIGRATION_DIR = THIS_DIR.parent / "scripts" / "orchestrator"
if str(MIGRATION_DIR) not in sys.path:
    sys.path.insert(0, str(MIGRATION_DIR))

import capacity_controller
import common
import dispatch_engine
import dispatch_policy
import migrate_worker_worktree_config as migration
import supervisor
import task_archive
import worker_workspace
import worktree_cleanliness

from delivery_toolchain.governance import check_code_boundaries


class RegistryBaseCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.origin = root / "origin.git"
        self.seed = root / "seed"
        self.checkout = root / "checkout"
        self._git(root, "init", "--bare", str(self.origin))
        self._git(root, "init", "-b", "dev", str(self.seed))
        self._git(self.seed, "config", "user.name", "Test")
        self._git(self.seed, "config", "user.email", "test@example.invalid")
        (self.seed / "README.md").write_text("one\n", encoding="utf-8")
        self._git(self.seed, "add", "README.md")
        self._git(self.seed, "commit", "-m", "base one")
        self._git(self.seed, "remote", "add", "origin", str(self.origin))
        self._git(self.seed, "push", "-u", "origin", "dev")
        self.base_one = self._git(self.seed, "rev-parse", "HEAD").stdout.strip()
        self._git(root, "clone", "--branch", "dev", str(self.origin), str(self.checkout))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    @staticmethod
    def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, check=True)

    def _config(self) -> dict:
        return {
            "paths": {
                "status_file": str(self.checkout / "ai-status.json"),
                "activity_log": str(self.checkout / "activity.jsonl"),
            },
            "branch_workflow": {"task_branch_prefix": "task/", "dev_branch": "dev"},
            "coordination": {
                "repositories": {
                    "pantheon": {
                        "repo": None,
                        "local_path": str(self.checkout),
                        "default_branch": "dev",
                    }
                }
            },
            "worker_worktrees": {"root": str(Path(self.tmp.name) / "worktrees")},
        }

    def test_cache_fetches_once_and_new_task_starts_from_cached_sha(self) -> None:
        config = self._config()
        cache: dict = {}
        original_network = supervisor._run_git_network_command
        with mock.patch.object(supervisor, "_run_git_network_command", wraps=original_network) as fetch:
            base, error = supervisor.resolve_worker_base(
                self.checkout,
                repository_id="pantheon",
                default_branch="dev",
                base_cache=cache,
                network_timeout_seconds=5,
            )
            self.assertIsNone(error)
            self.assertEqual(base.sha, self.base_one)

            (self.seed / "README.md").write_text("two\n", encoding="utf-8")
            self._git(self.seed, "add", "README.md")
            self._git(self.seed, "commit", "-m", "base two")
            self._git(self.seed, "push", "origin", "dev")
            base_two = self._git(self.seed, "rev-parse", "HEAD").stdout.strip()

            request = supervisor.DeliveryRequest(
                agent_id="codex",
                provider="codex",
                delivery_mode="codex",
                message="wake",
                task_id="AUTHORITY-001",
                reason="owned_in_progress_dispatch",
                metadata={"task": {"id": "AUTHORITY-001"}},
            )
            with (
                mock.patch.object(supervisor, "materialize_worker_context_files", return_value=[]),
                mock.patch.object(supervisor, "write_activity_log"),
            ):
                ok, message = supervisor.prepare_worker_workspace(
                    config,
                    {},
                    request,
                    queue_event_id="event-1",
                    target_agent="Codex",
                    base_cache=cache,
                )

        self.assertTrue(ok, message)
        self.assertEqual(fetch.call_count, 1)
        self.assertIn("--no-recurse-submodules", fetch.call_args.args[1])
        self.assertNotEqual(base_two, self.base_one)
        self.assertEqual(request.metadata["base_sha"], self.base_one)
        self.assertEqual(request.metadata["base_relation"], "created_from_exact_base")
        self.assertEqual(
            self._git(Path(request.metadata["workspace_path"]), "rev-parse", "HEAD").stdout.strip(),
            self.base_one,
        )

    def test_reused_branch_fast_forwards_only_to_explicit_sha(self) -> None:
        worktree = Path(self.tmp.name) / "existing"
        self._git(self.checkout, "worktree", "add", "-b", "task/AUTHORITY-002", str(worktree), self.base_one)
        (self.seed / "README.md").write_text("two\n", encoding="utf-8")
        self._git(self.seed, "add", "README.md")
        self._git(self.seed, "commit", "-m", "base two")
        self._git(self.seed, "push", "origin", "dev")
        base_two = self._git(self.seed, "rev-parse", "HEAD").stdout.strip()
        self._git(self.checkout, "fetch", "origin", "dev")

        ok, status = supervisor._refresh_reused_worker_worktree(
            self.checkout,
            worktree,
            base_two,
            "task/AUTHORITY-002",
        )

        self.assertTrue(ok, status)
        self.assertEqual(status, f"ff_to_{base_two[:12]}")
        self.assertEqual(self._git(worktree, "rev-parse", "HEAD").stdout.strip(), base_two)

    def test_owner_finalization_pins_the_approved_head_after_dev_advances(self) -> None:
        config = self._config()
        worktree = Path(self.tmp.name) / "existing-finalization"
        self._git(self.checkout, "worktree", "add", "-b", "task/FINALIZE-REUSED", str(worktree), self.base_one)
        (self.seed / "README.md").write_text("moving dev\n", encoding="utf-8")
        self._git(self.seed, "add", "README.md")
        self._git(self.seed, "commit", "-m", "advance dev after approval")
        self._git(self.seed, "push", "origin", "dev")
        moving_dev = self._git(self.seed, "rev-parse", "HEAD").stdout.strip()
        task_ids = ("FINALIZE-REUSED", "FINALIZE-FRESH")
        Path(config["paths"]["status_file"]).write_text(
            json.dumps({"tasks": [
                {"id": task_id, "status": "review_approved", "approved_head": self.base_one}
                for task_id in task_ids
            ]}),
            encoding="utf-8",
        )
        for task_id in task_ids:
            with self.subTest(task_id=task_id):
                request = supervisor.DeliveryRequest(
                    agent_id="codex",
                    provider="codex",
                    delivery_mode="codex",
                    message="wake",
                    task_id=task_id,
                    reason=supervisor.REASON_OWNED_FINALIZE,
                    metadata={"task": {"id": task_id, "approved_head": moving_dev}},
                )
                with (
                    mock.patch.object(supervisor, "materialize_worker_context_files", return_value=[]),
                    mock.patch.object(supervisor, "write_activity_log"),
                ):
                    ok, message = supervisor.prepare_worker_workspace(
                        config, {}, request, queue_event_id=task_id, target_agent="Codex", base_cache={},
                    )
                self.assertTrue(ok, message)
                self.assertEqual(request.metadata["base_sha"], moving_dev)
                self.assertEqual(request.metadata["base_relation"], "approved_head_pinned")
                self.assertIs(request.metadata["approved_head_immutable"], True)
                self.assertNotIn("review_head_immutable", request.metadata)
                path = Path(request.metadata["workspace_path"])
                self.assertEqual(self._git(path, "rev-parse", "HEAD").stdout.strip(), self.base_one)
                self.assertEqual(self._git(path, "rev-parse", f"task/{task_id}").stdout.strip(), self.base_one)
                self.assertEqual((path / "README.md").read_text(encoding="utf-8"), "one\n")

    def test_owner_finalization_refuses_a_snapshot_only_approval(self) -> None:
        task_id = "FINALIZE-MISSING-APPROVAL"
        request = supervisor.DeliveryRequest(
            agent_id="codex",
            provider="codex",
            delivery_mode="codex",
            message="wake",
            task_id=task_id,
            reason=supervisor.REASON_OWNED_FINALIZE,
            metadata={"task": {"id": task_id, "approved_head": self.base_one}},
        )

        ok, message = supervisor.prepare_worker_workspace(
            self._config(), {}, request, queue_event_id=task_id, target_agent="Codex", base_cache={},
        )

        self.assertFalse(ok)
        self.assertIn("no canonical approved head", message or "")
        self.assertNotIn("workspace_path", request.metadata)

    def test_owner_finalization_refuses_missing_approval_when_status_board_exists(self) -> None:
        config = self._config()
        Path(config["paths"]["status_file"]).write_text(json.dumps({"tasks": []}), encoding="utf-8")
        request = supervisor.DeliveryRequest(
            agent_id="codex",
            provider="codex",
            delivery_mode="codex",
            message="wake",
            task_id="FINALIZE-UNLISTED",
            reason=supervisor.REASON_OWNED_FINALIZE,
        )

        ok, message = supervisor.prepare_worker_workspace(
            config, {}, request, queue_event_id="evt-unlisted", target_agent="Codex", base_cache={},
        )

        self.assertFalse(ok)
        self.assertIn("no canonical approved head", message or "")
        self.assertNotIn("workspace_path", request.metadata)

    def test_boardless_finalize_harness_never_prompts_to_mutate_approved_head(self) -> None:
        config = self._config()
        worktree_path = Path(self.tmp.name) / "worktrees" / "pantheon" / "finalize-001"
        refresh_status = "base_advance_rebase_required:local=" + "a" * 40 + ",base=" + "b" * 40
        request = supervisor.DeliveryRequest(
            agent_id="codex",
            provider="codex",
            delivery_mode="codex",
            message="immutable finalize",
            task_id="FINALIZE-001",
            reason=supervisor.REASON_OWNED_FINALIZE,
        )
        with (
            mock.patch.object(supervisor, "_existing_worktree_for_branch", return_value=worktree_path),
            mock.patch.object(supervisor, "_refresh_reused_worker_worktree", return_value=(True, refresh_status)),
            mock.patch.object(supervisor, "materialize_worker_context_files", return_value=[]),
            mock.patch.object(supervisor, "write_activity_log"),
        ):
            ok, message = supervisor.prepare_worker_workspace(
                config, {}, request, queue_event_id="evt-finalize", target_agent="Codex", base_cache={},
            )

        self.assertTrue(ok, message)
        self.assertEqual(request.message, "immutable finalize")
        self.assertNotIn("base_advance_required", request.metadata)
        self.assertIs(request.metadata["approved_head_immutable"], True)
        self.assertIs(request.metadata["base_advance_deferred_to_merge_queue"], True)

    def test_dirty_reused_worktree_is_left_in_place_and_blocks_dispatch(self) -> None:
        config = self._config()
        task_id = "AUTHORITY-DIRTY-001"
        branch = f"task/{task_id}"
        worktree = Path(self.tmp.name) / "dirty-worktree"
        self._git(self.checkout, "worktree", "add", "-b", branch, str(worktree), self.base_one)
        dirty = worktree / "owner-wip.txt"
        dirty.write_text("do not replace me\n", encoding="utf-8")
        request = supervisor.DeliveryRequest(
            agent_id="codex",
            provider="codex",
            delivery_mode="codex",
            message="wake",
            task_id=task_id,
            reason="owned_in_progress_dispatch",
            metadata={"task": {"id": task_id}},
        )

        with mock.patch.object(supervisor, "write_activity_log"):
            ok, message = supervisor.prepare_worker_workspace(
                config,
                {},
                request,
                queue_event_id="event-dirty",
                target_agent="Codex",
                base_cache={},
            )

        self.assertFalse(ok)
        self.assertIn("Preserve and commit", message or "")
        self.assertEqual(dirty.read_text(encoding="utf-8"), "do not replace me\n")
        self.assertFalse(request.metadata.get("workspace_path"))
        self.assertEqual(len(list(Path(self.tmp.name).glob("dirty-worktree.lease_*"))), 0)


PROTECTED = ["guarded/zone"]


class LeaseRefusalParityTests(unittest.TestCase):
    """The question preemption asks has the answer preparation gives.

    Each case asks ``worker_workspace_lease_refusal`` first, proves asking left
    the repository alone, then runs the real ``prepare_worker_workspace``.
    """

    TASK = "PARITY-001"
    BRANCH = "task/PARITY-001"

    _git = staticmethod(RegistryBaseCacheTests._git)
    _config = RegistryBaseCacheTests._config
    tearDown = RegistryBaseCacheTests.tearDown

    @classmethod
    def setUpClass(cls) -> None:
        cls._template_tmp = tempfile.TemporaryDirectory(prefix="lease-parity-template-")
        tpl = Path(cls._template_tmp.name)
        origin = tpl / "origin.git"
        seed = tpl / "seed"
        checkout = tpl / "checkout"
        cls._git(tpl, "init", "--bare", str(origin))
        cls._git(tpl, "init", "-b", "dev", str(seed))
        cls._git(seed, "config", "user.name", "Test")
        cls._git(seed, "config", "user.email", "test@example.invalid")
        (seed / "README.md").write_text("one\n", encoding="utf-8")
        cls._git(seed, "add", "README.md")
        cls._git(seed, "commit", "-m", "base one")
        cls._git(seed, "remote", "add", "origin", str(origin))
        cls._git(seed, "push", "-u", "origin", "dev")
        cls._template_base_one = cls._git(seed, "rev-parse", "HEAD").stdout.strip()
        cls._git(tpl, "clone", "--no-local", "--branch", "dev", str(origin), str(checkout))
        cls._git(checkout, "config", "user.name", "Test")
        cls._git(checkout, "config", "user.email", "test@example.invalid")
        cls._template_root = tpl
        cls._template_origin = str(origin)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._template_tmp.cleanup()

    @staticmethod
    def _rewrite_origin(repo: Path, old_origin: str, new_origin: str) -> None:
        cfg_path = repo / ".git" / "config"
        text = cfg_path.read_text(encoding="utf-8")
        assert old_origin in text, f"expected {old_origin!r} in {cfg_path}"
        cfg_path.write_text(text.replace(old_origin, new_origin), encoding="utf-8")

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.origin = root / "origin.git"
        self.checkout = root / "checkout"
        shutil.copytree(self._template_root / "origin.git", self.origin)
        shutil.copytree(self._template_root / "checkout", self.checkout)
        self._rewrite_origin(self.checkout, self._template_origin, str(self.origin))
        self.base_one = self._template_base_one
        self._seed_path: Path | None = None
        self.worktree = root / "worktrees" / "pantheon" / self.TASK.lower()
        self.state: dict = {}

    @property
    def seed(self) -> Path:
        if self._seed_path is None:
            dest = Path(self.tmp.name) / "seed"
            shutil.copytree(self._template_root / "seed", dest)
            self._rewrite_origin(dest, self._template_origin, str(self.origin))
            self._seed_path = dest
        return self._seed_path

    def _out(self, cwd: Path, *args: str) -> str:
        return self._git(cwd, *args).stdout.strip()

    def _commit(self, repo: Path, name: str, text: str = "x\n") -> str:
        (repo / name).write_text(text, encoding="utf-8")
        self._git(repo, "add", "-f", name)
        self._git(repo, "commit", "-m", f"write {name}")
        return self._out(repo, "rev-parse", "HEAD")

    def _checkout_task(self) -> Path:
        self._git(self.checkout, "worktree", "add", "-b", self.BRANCH, str(self.worktree), self.base_one)
        return self.worktree

    def _advance_dev(self, name: str) -> str:
        head = self._commit(self.seed, name, "from dev\n")
        self._git(self.seed, "push", "origin", "dev")
        self._git(self.checkout, "fetch", "origin")
        return head

    def _footprint(self) -> tuple:
        trees = [self.checkout] + ([self.worktree] if (self.worktree / ".git").exists() else [])
        indexes = []
        for tree in trees:
            dot_git = tree / ".git"
            if dot_git.is_dir():
                git_dir = dot_git
            elif dot_git.is_file():
                raw = dot_git.read_text(encoding="utf-8").strip()
                target = Path(raw.split(":", 1)[1].strip())
                git_dir = target if target.is_absolute() else (tree / target).resolve()
            else:
                indexes.append(None)
                continue
            index = git_dir / "index"
            indexes.append(index.read_bytes() if index.exists() else None)
        with mock.patch.dict(os.environ, {"GIT_OPTIONAL_LOCKS": "0"}):
            seen = [self._out(self.checkout, "for-each-ref"), self._out(self.checkout, "worktree", "list", "--porcelain")]
            if (self.worktree / ".git").exists():
                seen += [
                    self._out(self.worktree, "status", "--porcelain=v2", "--branch", "--untracked-files=all"),
                    self._out(self.worktree, "ls-files", "--stage"),
                ]
        return (tuple(indexes), *seen)

    def _assert_parity(
        self, refusal: str | None, *, reason: str = "owned_in_progress_dispatch", agent: str = "Codex",
        context_files: list[str] | None = None, **task
    ) -> supervisor.DeliveryRequest:
        record = {"id": self.TASK, "owner": "Codex", **task}
        config = self._config()
        Path(config["paths"]["status_file"]).write_text(json.dumps({"tasks": [record]}), encoding="utf-8")
        request = supervisor.DeliveryRequest(
            agent_id=agent.lower(),
            provider="codex",
            delivery_mode="codex",
            message="wake",
            task_id=self.TASK,
            reason=reason,
            context_files=context_files or [],
            metadata={"task": record},
        )
        before, state_before = self._footprint(), json.dumps(self.state, sort_keys=True)
        with (
            mock.patch.object(supervisor, "materialize_worker_context_files", return_value=[]),
            mock.patch.object(supervisor, "write_activity_log"),
        ):
            with mock.patch.object(supervisor, "_run_git_network_command") as network:
                asked = worker_workspace.worker_workspace_lease_refusal(
                    config, self.state, request, target_agent=agent
                )
            network.assert_not_called()
            self.assertEqual(self._footprint(), before)
            self.assertEqual(json.dumps(self.state, sort_keys=True), state_before)
            self.assertEqual((request.message, request.metadata), ("wake", {"task": record}))
            ok, message = supervisor.prepare_worker_workspace(
                config, self.state, request, queue_event_id="event", target_agent=agent, base_cache={}
            )
        if refusal is None:
            self.assertIsNone(asked)
            self.assertTrue(ok, message)
        else:
            self.assertIn(refusal, asked or "(takeable)")
            self.assertFalse(ok)
        return request

    def _review(self, head: str) -> dict:
        return {"reason": "review_ready_dispatch", "status": "review", "review_submission": {"remote_sha": head}}

    def test_new_task_and_clean_task_checkout_are_takeable(self) -> None:
        self._assert_parity(None)
        self._assert_parity(None)

    def test_clean_checkout_on_another_branch_is_refused(self) -> None:
        self._git(self.checkout, "worktree", "add", "-b", "task/OTHER", str(self.worktree), self.base_one)
        self._assert_parity("wrong_branch")

    def test_detached_checkout_is_takeable_only_when_its_commit_is_on_the_branch(self) -> None:
        worktree = self._checkout_task()
        self._commit(worktree, "task.txt")
        self._git(worktree, "checkout", "--detach", self.base_one)
        self._assert_parity(None)
        self._git(worktree, "checkout", "--detach")
        self._commit(worktree, "orphan.txt")
        self._assert_parity("unmerged commits")

    def test_review_commit_unknown_to_the_repository_is_refused_with_and_without_a_checkout(self) -> None:
        self._assert_parity("review_head_unavailable", **self._review("d" * 40))
        self._checkout_task()
        self._assert_parity("review_head_unavailable", **self._review("d" * 40))

    def test_review_commit_behind_or_ahead_is_takeable_and_an_unrelated_one_is_not(self) -> None:
        worktree = self._checkout_task()
        submitted = self._commit(worktree, "submitted.txt")
        self._commit(worktree, "later.txt")
        self._assert_parity(None, **self._review(submitted))
        self.assertEqual(self._out(worktree, "rev-parse", "HEAD"), submitted)
        self._git(self.checkout, "checkout", "-b", "unrelated", self.base_one)
        unrelated = self._commit(self.checkout, "unrelated.txt")
        self._assert_parity("review_head_mismatch", **self._review(unrelated))

    def test_branch_that_never_contained_the_review_commit_is_refused_before_creation(self) -> None:
        self._git(self.checkout, "checkout", "-b", self.BRANCH, self.base_one)
        self._commit(self.checkout, "task.txt")
        self._git(self.checkout, "checkout", "-b", "unrelated", self.base_one)
        unrelated = self._commit(self.checkout, "unrelated.txt")
        self._assert_parity("review_head_mismatch", **self._review(unrelated))

    def test_dirty_checkout_and_unfinished_operation_are_refused(self) -> None:
        worktree = self._checkout_task()
        (worktree / "wip.py").write_text("x = 1\n", encoding="utf-8")
        self._assert_parity("skipped_dirty_worktree")
        (worktree / "wip.py").unlink()
        self._git(worktree, "checkout", "-b", "task/INCOMING", self.base_one)
        self._commit(worktree, "incoming.txt")
        self._git(worktree, "checkout", self.BRANCH)
        self._commit(worktree, "task.txt")
        self._git(worktree, "merge", "--no-ff", "--no-commit", "task/INCOMING")
        self._assert_parity("unresolved_git_operation")

    def test_sealed_owner_dirt_is_takeable_by_its_owner_alone(self) -> None:
        worktree = self._checkout_task()
        (worktree / "wip.py").write_text("x = 1\n", encoding="utf-8")
        inspection = worktree_cleanliness.inspect_worktree(worktree)
        self.state["worker_worktrees"] = {
            "handoff_blocks": {
                self.TASK: {
                    "owner": "Codex",
                    "workspace_path": str(worktree),
                    "workspace_branch": self.BRANCH,
                    "dirt_fingerprint": inspection.fingerprint,
                    "head_sha": self.base_one,
                    "rejection_count": 1,
                }
            }
        }
        self._assert_parity("skipped_dirty_worktree", agent="Claude")
        request = self._assert_parity(None)
        self.assertEqual(request.metadata["worktree_continuation"], "sealed_owner_dirt")

    def test_seeded_file_the_base_now_tracks_is_refused_by_the_dry_run_checkout(self) -> None:
        """Handoff-clean, yet Git itself will not fast-forward over the seed."""
        worktree = self._checkout_task()
        (worktree / "seeded.md").write_text("seed\n", encoding="utf-8")
        self.state["worker_worktrees"] = {"leases": {self.TASK: {"materialized_context_files": ["seeded.md"]}}}
        self._assert_parity(None)
        self.state["worker_worktrees"]["leases"][self.TASK]["materialized_context_files"] = ["seeded.md"]
        self._advance_dev("seeded.md")
        self._assert_parity("checkout_move_refused")
        self.assertEqual((worktree / "seeded.md").read_text(encoding="utf-8"), "seed\n")

    def test_base_advance_over_a_clean_checkout_is_takeable(self) -> None:
        worktree = self._checkout_task()
        head = self._advance_dev("advance.txt")
        self._assert_parity(None)
        self.assertEqual(self._out(worktree, "rev-parse", "HEAD"), head)

    def test_a_moved_mtime_alone_does_not_refuse_a_base_merge(self) -> None:
        """The merge refreshes stat data first; the question may not refresh the index.

        Only the timestamp of a file the base changes has moved. Asking is done
        before anything runs `status`, which would refresh the index itself and
        hide the stale entry; the index bytes must be what they were.
        """
        worktree = self._checkout_task()
        head = self._advance_dev("README.md")
        readme = worktree / "README.md"
        later = readme.stat().st_mtime + 120
        os.utime(readme, (later, later))
        index = Path(self._out(worktree, "rev-parse", "--path-format=absolute", "--git-path", "index"))
        before = index.read_bytes()
        record = {"id": self.TASK, "owner": "Codex"}
        config = self._config()
        Path(config["paths"]["status_file"]).write_text(json.dumps({"tasks": [record]}), encoding="utf-8")
        request = supervisor.DeliveryRequest(
            agent_id="codex",
            provider="codex",
            delivery_mode="codex",
            message="wake",
            task_id=self.TASK,
            reason="owned_in_progress_dispatch",
            metadata={"task": record},
        )
        with mock.patch.object(supervisor, "_run_git_network_command") as network:
            asked = worker_workspace.worker_workspace_lease_refusal(config, self.state, request, target_agent="Codex")
        network.assert_not_called()
        self.assertIsNone(asked)
        self.assertEqual(index.read_bytes(), before)
        self._assert_parity(None)
        self.assertEqual(self._out(worktree, "rev-parse", "HEAD"), head)

    def test_a_tracking_ref_without_its_remote_is_refused_without_a_fetch(self) -> None:
        """`refs/remotes/origin/dev` outlives `remote.origin`; the launch cannot fetch it."""
        self._git(self.checkout, "config", "--remove-section", "remote.origin")
        self.assertEqual(self._out(self.checkout, "rev-parse", "refs/remotes/origin/dev"), self.base_one)
        self._assert_parity("missing_origin_remote")
        self._checkout_task()
        self._assert_parity("missing_origin_remote")
        self._git(self.checkout, "remote", "add", "origin", str(self.origin))
        self._assert_parity(None)

    def test_paths_and_branches_git_would_not_add_are_refused(self) -> None:
        self._git(self.checkout, "checkout", "-b", self.BRANCH)
        self._assert_parity("branch_checked_out_in_root")
        self._git(self.checkout, "checkout", "dev")
        # A checkout deleted by hand stays registered until it is pruned.
        self._git(self.checkout, "worktree", "add", str(self.worktree), self.BRANCH)
        shutil.rmtree(self.worktree)
        self._assert_parity("still registered")
        self._git(self.checkout, "worktree", "prune")
        self.worktree.mkdir(parents=True)
        (self.worktree / "foreign.txt").write_text("not ours\n", encoding="utf-8")
        self._assert_parity("not a registered worktree")
        (self.worktree / "foreign.txt").unlink()
        self._assert_parity(None)

    def _lock(self, repo: Path, name: str) -> Path:
        lock = repo / self._out(repo, "rev-parse", "--git-path", f"{name}.lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.touch()
        return lock

    def test_branch_names_git_could_not_create_are_refused(self) -> None:
        for other in (f"{self.BRANCH}/wip", "task"):
            for packed in (False, True):
                with self.subTest(other=other, packed=packed):
                    self._git(self.checkout, "branch", other, self.base_one)
                    if packed:
                        self._git(self.checkout, "pack-refs", "--all")
                    self._assert_parity(f"refs/heads/{other} exists")
                    self._git(self.checkout, "branch", "-D", other)
        # Nothing Git lists as a ref, yet the path is taken all the same.
        heads = self.checkout / ".git" / "refs" / "heads"
        leftover = self._lock(self.checkout, f"refs/heads/{self.BRANCH}/wip")
        self._assert_parity("is occupied")
        leftover.unlink()
        leftover.parent.rmdir()
        (heads / self.BRANCH).write_text("not a commit\n", encoding="utf-8")
        self._assert_parity("is occupied")
        (heads / self.BRANCH).unlink()
        # Git clears an empty directory out of its own way.
        (heads / self.BRANCH / "empty").mkdir(parents=True)
        self._assert_parity(None)

    def test_reattaching_to_a_branch_only_origin_has_needs_the_name_free(self) -> None:
        self._git(self.checkout, "update-ref", f"refs/remotes/origin/{self.BRANCH}", self.base_one)
        self._git(self.checkout, "worktree", "add", "--detach", str(self.worktree), self.base_one)
        self._git(self.checkout, "branch", f"{self.BRANCH}/wip", self.base_one)
        self._assert_parity("branch_ref_conflict")
        self._git(self.checkout, "branch", "-D", f"{self.BRANCH}/wip")
        self._assert_parity(None)

    def test_locks_that_stop_creating_a_checkout_are_refused(self) -> None:
        lock = self._lock(self.checkout, f"refs/heads/{self.BRANCH}")
        self._assert_parity("git_lock_held")
        lock.unlink()
        # Tracking origin's branch writes the shared config as well.
        self._git(self.checkout, "update-ref", f"refs/remotes/origin/{self.BRANCH}", self.base_one)
        lock = self._lock(self.checkout, "config")
        self._assert_parity("git_lock_held: config.lock")
        lock.unlink()
        self._assert_parity(None)

    def test_branch_lock_stops_a_new_checkout_only_when_the_base_moves_the_branch(self) -> None:
        self._git(self.checkout, "branch", self.BRANCH, self.base_one)
        self._advance_dev("advance.txt")
        lock = self._lock(self.checkout, f"refs/heads/{self.BRANCH}")
        self._assert_parity("git_lock_held")
        lock.unlink()
        self._git(self.checkout, "worktree", "remove", "--force", str(self.worktree))
        self._git(self.checkout, "branch", "-f", self.BRANCH, "origin/dev")
        self._commit_on_branch_ahead_of_base()
        self._lock(self.checkout, f"refs/heads/{self.BRANCH}")
        self._assert_parity(None)

    def _commit_on_branch_ahead_of_base(self) -> None:
        self._git(self.checkout, "checkout", self.BRANCH)
        self._commit(self.checkout, "ahead.txt")
        self._git(self.checkout, "checkout", "dev")

    def test_checkout_locks_stop_every_move_and_only_a_move(self) -> None:
        worktree = self._checkout_task()
        tip = self._commit(worktree, "task.txt")
        # Already on its branch and ahead of the base: nothing to write.
        for name in ("HEAD", "index"):
            lock = self._lock(worktree, name)
            self._assert_parity(None)
            lock.unlink()
        # Detached at the branch's own commit: no file moves, HEAD still does.
        for name in ("HEAD", "index"):
            with self.subTest(attach=name):
                self._git(worktree, "checkout", "--detach", tip)
                lock = self._lock(worktree, name)
                self._assert_parity(f"git_lock_held: {name}.lock")
                self.assertTrue(lock.exists())
                lock.unlink()
                self._assert_parity(None)
                self.assertEqual(self._out(worktree, "symbolic-ref", "--short", "HEAD"), self.BRANCH)

    def test_branch_and_orig_head_locks_stop_a_fast_forward_but_not_a_review_pin(self) -> None:
        worktree = self._checkout_task()
        head = self._advance_dev("advance.txt")
        for name in ("ORIG_HEAD", f"refs/heads/{self.BRANCH}"):
            with self.subTest(name=name):
                lock = self._lock(worktree, name)
                self._assert_parity("git_lock_held")
                lock.unlink()
        self._assert_parity(None)
        self.assertEqual(self._out(worktree, "rev-parse", "HEAD"), head)
        self._lock(worktree, "ORIG_HEAD")
        self._lock(worktree, f"refs/heads/{self.BRANCH}")
        self._assert_parity(None, **self._review(self.base_one))

    def test_a_remote_name_without_a_url_is_not_a_fetch_target(self) -> None:
        self._git(self.checkout, "config", "--unset-all", "remote.origin.url")
        self.assertIn("origin", self._out(self.checkout, "remote").splitlines())
        self.assertEqual(self._out(self.checkout, "rev-parse", "origin/dev"), self.base_one)
        self._assert_parity("missing_origin_remote")

    def test_git_rejects_hidden_components_and_dot_suffixes_before_any_checkout(self) -> None:
        for branch in ("task/.hidden", "task/trailing.", "task/x.lock/child", "task//child", "task/control\x01"):
            with self.subTest(branch=branch):
                self._assert_parity("invalid task branch", branch=branch)
                self.assertFalse(self.worktree.exists())

    def test_required_context_cannot_overlap_canonical_protection(self) -> None:
        self._assert_parity(
            "overlaps protected path", protected_paths=["AI_COLLABORATION_GUIDE.md"],
            context_files=["AI_COLLABORATION_GUIDE.md"],
        )
        self.assertFalse(self.worktree.exists())

    def test_first_sparse_checkout_needs_shared_config_without_a_remote_task_branch(self) -> None:
        configured = subprocess.run(
            ["git", "config", "--get", "extensions.worktreeConfig"], cwd=self.checkout, capture_output=True, text=True
        )
        self.assertNotEqual(configured.stdout.strip(), "true")
        lock = self._lock(self.checkout, "config")
        self._assert_parity("git_lock_held: config.lock")
        self.assertTrue(lock.exists())
        lock.unlink()
        self._assert_parity(None)

    def test_checkout_mtime_changes_do_not_rewrite_the_real_index_during_the_probe(self) -> None:
        tree = self._checkout_task()
        readme = next(p for p in tree.iterdir() if p.is_file() and p.name != ".git")
        later = readme.stat().st_mtime + 120
        os.utime(readme, (later, later))
        self._assert_parity(None)

    def test_an_unconfigured_root_or_unreadable_board_confirms_nothing(self) -> None:
        request = self._assert_parity(None)
        ask = worker_workspace.worker_workspace_lease_refusal
        config = self._config()
        self.assertIsNone(ask(config, self.state, request, target_agent="Codex"))
        self.assertIn("root is not configured", ask({**config, "worker_worktrees": {}}, {}, request, target_agent="Codex"))
        board = Path(config["paths"]["status_file"])
        for text in ("{torn", "", json.dumps({"tasks": []})):
            board.write_text(text, encoding="utf-8")
            with mock.patch("time.sleep"):
                self.assertIn("is unavailable", ask(config, self.state, request, target_agent="Codex") or "(takeable)")

    def test_finalization_needs_the_canonical_approved_head(self) -> None:
        self._assert_parity("no canonical approved head", reason="owned_finalize_dispatch")
        self._assert_parity(None, reason="owned_finalize_dispatch", approved_head=self.base_one)

    def test_protected_tree_is_refused_for_creation_and_for_the_next_base(self) -> None:
        self._checkout_task()
        (self.seed / "guarded" / "zone").mkdir(parents=True)
        self._advance_dev("guarded/zone/body.txt")
        self._assert_parity("protected_metadata_refused", protected_paths=PROTECTED)
        self._git(self.checkout, "worktree", "remove", "--force", str(self.worktree))
        self._git(self.checkout, "branch", "-D", self.BRANCH)
        self._assert_parity("protected_metadata_refused", protected_paths=PROTECTED)

    def test_source_docs_protection_and_validation_refuse_readonly_without_cache_or_brief(self) -> None:
        """Read-only lease probe shares source_docs validation and protection without writing caches or briefs."""
        spec_repo = Path(self.tmp.name) / "spec-repo"
        spec_repo.mkdir()
        self._git(spec_repo, "init", "-b", "main")
        self._git(spec_repo, "config", "user.name", "Test")
        self._git(spec_repo, "config", "user.email", "test@example.invalid")
        (spec_repo / "docs").mkdir()
        (spec_repo / "docs" / "pinned.md").write_text("# pinned spec\n", encoding="utf-8")
        self._git(spec_repo, "add", "docs/pinned.md")
        self._git(spec_repo, "commit", "-m", "pinned spec")
        pinned_sha = self._out(spec_repo, "rev-parse", "HEAD")

        local_spec = self.checkout / "docs" / "secret-spec.md"
        local_spec.parent.mkdir(parents=True, exist_ok=True)
        local_spec.write_text("# secret\n", encoding="utf-8")
        (self.checkout / "AI_COLLABORATION_GUIDE.md").write_text("# guide\n", encoding="utf-8")

        config = self._config()
        config["coordination"]["repositories"]["spec_repo"] = {
            "repo": "example/spec",
            "local_path": str(spec_repo),
            "default_branch": "main",
        }
        brief_path = self.checkout / ".orchestrator" / "task-briefs" / "parity_001.md"
        cache_dir = self.checkout / ".orchestrator" / "source-doc-cache"

        def _probe(task_fields: dict) -> str | None:
            record = {
                "id": self.TASK,
                "owner": "Codex",
                "priority": "P0",
                "mutates_canonical": True,
                **task_fields,
            }
            Path(config["paths"]["status_file"]).write_text(json.dumps({"tasks": [record]}), encoding="utf-8")
            request = supervisor.DeliveryRequest(
                agent_id="codex",
                provider="codex",
                delivery_mode="codex",
                message="wake",
                task_id=self.TASK,
                reason="owned_in_progress_dispatch",
                context_files=common.required_execution_context_files(self.TASK),
                metadata={"task": record},
            )
            before = self._footprint()
            with (
                mock.patch.object(common, "task_brief_path", return_value=brief_path),
                mock.patch.object(supervisor, "_run_git_network_command") as network,
            ):
                refusal = worker_workspace.worker_workspace_lease_refusal(
                    config, self.state, request, target_agent="Codex"
                )
            network.assert_not_called()
            self.assertEqual(self._footprint(), before)
            self.assertFalse(brief_path.exists())
            self.assertFalse(cache_dir.exists())
            return refusal

        # (a) Local source_doc overlapping protected_paths: refused by both probe and prepare_worker_workspace.
        refusal_protected = _probe(
            {"source_docs": ["docs/secret-spec.md"], "protected_paths": ["docs/secret-spec.md"]}
        )
        self.assertIn("overlaps protected path", refusal_protected or "")
        with mock.patch.object(common, "task_brief_path", return_value=brief_path):
            full_context = common.execution_context_files(config, self.TASK)
        self.assertIn("docs/secret-spec.md", full_context)
        req_protected = supervisor.DeliveryRequest(
            agent_id="codex",
            provider="codex",
            delivery_mode="codex",
            message="wake",
            task_id=self.TASK,
            reason="owned_in_progress_dispatch",
            context_files=full_context,
            metadata={
                "task": {
                    "id": self.TASK,
                    "owner": "Codex",
                    "priority": "P0",
                    "mutates_canonical": True,
                    "source_docs": ["docs/secret-spec.md"],
                    "protected_paths": ["docs/secret-spec.md"],
                }
            },
        )
        with mock.patch.object(supervisor, "write_activity_log"):
            ok, msg = supervisor.prepare_worker_workspace(
                config, self.state, req_protected, queue_event_id="evt-prot", target_agent="Codex", base_cache={}
            )
        self.assertFalse(ok)
        self.assertIn("overlaps protected path", msg)
        if brief_path.exists():
            brief_path.unlink()

        # (b) Missing or traversal source_docs: fail-closed in both read-only probe and execution_context_files.
        for bad_doc, expected in (
            ("docs/missing.md", "missing source document"),
            ("../outside.md", "traversal path rejected"),
        ):
            refusal_bad = _probe({"source_docs": [bad_doc]})
            self.assertIn(expected, refusal_bad or "")
            with (
                mock.patch.object(common, "task_brief_path", return_value=brief_path),
                self.assertRaisesRegex(ValueError, expected),
            ):
                common.execution_context_files(config, self.TASK)

        # (c) Pinned cross-repo source_doc: takeable read-only with zero cache, receipt, or brief writes.
        pinned_ref = f"github://example/spec@{pinned_sha}/docs/pinned.md"
        self.assertIsNone(_probe({"source_docs": [pinned_ref]}))
        refusal_cached_prot = _probe(
            {"source_docs": [pinned_ref], "protected_paths": [".orchestrator/source-doc-cache"]}
        )
        self.assertIn("overlaps protected path", refusal_cached_prot or "")


class ProtectedWorktreeLifecycleTests(unittest.TestCase):
    """Real Git fixtures; protected entries are synthetic tree metadata only."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        # Keep host git config (e.g. a CI runner's global LFS filter) out of the fixtures.
        (self.root / "gitconfig").touch()
        env = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(self.root / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.repo = self.root / "repo"
        self._git(self.root, "init", "-b", "dev", str(self.repo))
        self._git(self.repo, "config", "user.name", "Test")
        self._git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "README.md").write_text("one\n", encoding="utf-8")
        self._git(self.repo, "add", "README.md")
        self._git(self.repo, "commit", "-m", "base one")
        self.base = self._rev(self.repo, "HEAD")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    @staticmethod
    def _git(cwd: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *args], cwd=cwd, text=True, input=stdin, capture_output=True, check=True)

    def _rev(self, cwd: Path, ref: str) -> str:
        return self._git(cwd, "rev-parse", ref).stdout.strip()

    def _commit_on_dev(self, name: str, text: str) -> str:
        (self.repo / name).write_text(text, encoding="utf-8")
        self._git(self.repo, "add", name)
        self._git(self.repo, "commit", "-m", f"add {name}")
        return self._rev(self.repo, "HEAD")

    def _synthetic_commit(self, root_entry: str) -> str:
        """A commit whose tree gains one synthetic entry; nothing is checked out."""
        listing = self._git(self.repo, "ls-tree", self.base).stdout
        tree = self._git(self.repo, "mktree", stdin=listing + root_entry + "\n").stdout.strip()
        return self._git(self.repo, "commit-tree", tree, "-p", self.base, "-m", "synthetic").stdout.strip()

    def _symlink_ancestor_commit(self) -> str:
        blob = self._git(self.repo, "hash-object", "-w", "--stdin", stdin="elsewhere").stdout.strip()
        return self._synthetic_commit(f"120000 blob {blob}\tguarded")

    def _gitlink_protected_commit(self) -> str:
        inner = self._git(self.repo, "mktree", stdin=f"160000 commit {self.base}\tzone\n").stdout.strip()
        return self._synthetic_commit(f"040000 tree {inner}\tguarded")

    def _tracked_protected_commit(self) -> str:
        """A commit tracking a regular synthetic body under the deny prefix."""
        blob = self._git(self.repo, "hash-object", "-w", "--stdin", stdin="synthetic body\n").stdout.strip()
        zone = self._git(self.repo, "mktree", stdin=f"100644 blob {blob}\tbody.txt\n").stdout.strip()
        guarded = self._git(self.repo, "mktree", stdin=f"040000 tree {zone}\tzone\n").stdout.strip()
        return self._synthetic_commit(f"040000 tree {guarded}\tguarded")

    def test_regular_protected_tree_is_metadata_safe_yet_refused_before_registration(self) -> None:
        tracked = self._tracked_protected_commit()
        self.assertEqual(
            worktree_cleanliness.inspect_protected_git_metadata(self.repo, tracked, PROTECTED).reason, "metadata_safe"
        )
        worktree = self.root / "wt-tracked"

        ok, error = supervisor._create_worker_worktree(
            self.repo, worktree, "task/PROT-TRACKED-001", tracked, protected_paths=PROTECTED
        )

        self.assertFalse(ok)
        self.assertIn("protected_entry_tracked", error or "")
        self.assertFalse(worktree.exists())
        self.assertNotIn(str(worktree), self._git(self.repo, "worktree", "list").stdout)

    def test_unprotected_task_still_materializes_a_tracked_tree(self) -> None:
        worktree = self.root / "wt-unprotected"
        ok, error = supervisor._create_worker_worktree(
            self.repo, worktree, "task/PLAIN-TRACKED-001", self._tracked_protected_commit()
        )
        self.assertTrue(ok, error)
        self.assertTrue((worktree / "guarded/zone/body.txt").is_file())

    def test_reuse_refuses_ff_and_review_targets_with_a_regular_protected_tree(self) -> None:
        worktree = self.root / "wt-tracked-ff"
        self._git(self.repo, "worktree", "add", "-b", "task/PROT-TRACKED-002", str(worktree), self.base)
        tracked = self._tracked_protected_commit()

        for required_head in (None, tracked):
            with self.subTest(required_head=required_head):
                ok, status = supervisor._refresh_reused_worker_worktree(
                    self.repo, worktree, tracked, "task/PROT-TRACKED-002",
                    required_head=required_head, protected_paths=PROTECTED,
                )
                self.assertFalse(ok)
                self.assertIn("protected_entry_tracked", status)
                self.assertEqual(self._rev(worktree, "HEAD"), self.base)
                self.assertFalse((worktree / "guarded").exists())

    def test_checkout_already_holding_a_protected_tree_refuses_before_status_and_keeps_wip(self) -> None:
        tracked = self._tracked_protected_commit()
        worktree = self.root / "wt-tracked-head"
        self._git(self.repo, "worktree", "add", "--no-checkout", "-b", "task/PROT-TRACKED-003", str(worktree), tracked)
        (worktree / "owner-wip.txt").write_text("keep me\n", encoding="utf-8")
        commands: list[list[str]] = []
        real_run = subprocess.run

        def recording_run(args, *a, **kw):
            commands.append(list(args))
            return real_run(args, *a, **kw)

        with mock.patch("subprocess.run", side_effect=recording_run):
            ok, status = supervisor._refresh_reused_worker_worktree(
                self.repo, worktree, self.base, "task/PROT-TRACKED-003", protected_paths=PROTECTED
            )
            identity = worker_workspace.compute_worktree_state_identity(worktree, protected_paths=PROTECTED)

        self.assertFalse(ok)
        self.assertIn("protected_entry_tracked", status)
        self.assertTrue(identity.startswith("protected_metadata_refused:"), identity)
        self.assertFalse([cmd for cmd in commands if cmd[:2] == ["git", "status"]])
        self.assertEqual((worktree / "owner-wip.txt").read_text(encoding="utf-8"), "keep me\n")

    def test_handoff_seal_refuses_a_protected_tree_the_owner_committed(self) -> None:
        tracked = self._tracked_protected_commit()
        worktree = self.root / "wt-tracked-seal"
        self._git(self.repo, "worktree", "add", "--no-checkout", "-b", "task/PROT-TRACKED-004", str(worktree), tracked)
        worker = {
            "workspace_mode": "isolated_worktree",
            "workspace_path": str(worktree),
            "workspace_branch": "task/PROT-TRACKED-004",
            "task_id": "PROT-TRACKED-004",
            "request_snapshot": {"metadata": {"protected_paths": PROTECTED}},
        }
        seal = supervisor.seal_worker_handoff({}, {}, worker, {"id": "PROT-TRACKED-004"})
        self.assertFalse(seal.accepted)
        self.assertEqual(seal.reason, "protected_metadata_refused")

    # --- what the checkout holds now, ahead of every reader that would read it

    def _protected_checkout(self, task_id: str) -> tuple[Path, str, dict, dict, dict]:
        branch = f"task/{task_id}"
        worktree = (self.root / "worktrees" / "pantheon" / task_id.lower()).resolve()
        self._git(self.repo, "worktree", "add", "-b", branch, str(worktree), self.base)
        task = {"id": task_id, "status": "review", "owner": "Claude", "reviewer": "Codex", "branch": branch}
        status_file = self.root / "ai-status.json"
        status_file.write_text(json.dumps({"tasks": [task]}), encoding="utf-8")
        config = {
            "paths": {
                "status_file": str(status_file),
                "activity_log": str(self.root / "activity.jsonl"),
                "state_file": str(self.root / "state.json"),
            },
            "branch_workflow": {"task_branch_prefix": "task/", "dev_branch": "dev"},
            "coordination": {
                "repositories": {"pantheon": {"repo": None, "local_path": str(self.repo), "default_branch": "dev"}}
            },
            "worker_worktrees": {"root": str(self.root / "worktrees")},
        }
        worker = {
            "run_id": f"run-{task_id}",
            "task_id": task_id,
            "status": "running",
            "pid": os.getpid(),
            "last_heartbeat_at": supervisor.utc_now(),
            "workspace_mode": "isolated_worktree",
            "workspace_path": str(worktree),
            "workspace_branch": branch,
            "repository_id": "pantheon",
            "request_snapshot": {"reason": "review_ready_dispatch", "metadata": {"protected_paths": PROTECTED}},
        }
        return worktree, branch, config, worker, task

    @staticmethod
    def _plant_staged_body(worktree: Path) -> None:
        body = worktree / "guarded/zone/staged.txt"
        body.parent.mkdir(parents=True)
        body.write_text("aaaa\n", encoding="utf-8")
        ProtectedWorktreeLifecycleTests._git(worktree, "add", "guarded/zone/staged.txt")
        body.write_text("bbbb\n", encoding="utf-8")

    @staticmethod
    def _plant_index_only_body(worktree: Path) -> None:
        ProtectedWorktreeLifecycleTests._plant_staged_body(worktree)
        (worktree / "guarded/zone/staged.txt").unlink()
        (worktree / "guarded/zone").rmdir()

    @staticmethod
    def _plant_untracked_ignore(worktree: Path) -> None:
        (worktree / "guarded/zone").mkdir(parents=True)
        (worktree / "guarded/zone/.gitignore").write_text("hidden.txt\n", encoding="utf-8")
        (worktree / "guarded/zone/kept.txt").write_text("kept\n", encoding="utf-8")

    @staticmethod
    def _plant_untracked_file_at_root(worktree: Path) -> None:
        (worktree / "guarded").mkdir()
        (worktree / "guarded/zone").write_text("a file in the directory's place\n", encoding="utf-8")

    @staticmethod
    def _plant_fifo_at_root(worktree: Path) -> None:
        (worktree / "guarded").mkdir()
        os.mkfifo(worktree / "guarded/zone")

    def _read_through_every_entry(self, worktree: Path, branch: str, config: dict, worker: dict, task: dict) -> dict:
        """Each original caller that hands the checkout to status, hashing or copying."""
        state: dict = {
            "workers": {worker["run_id"]: worker},
            "worker_worktrees": {
                "handoff_blocks": {
                    task["id"]: {
                        "owner": "Claude",
                        "workspace_path": str(worktree),
                        "workspace_branch": branch,
                        "head_sha": self.base,
                        "dirt_fingerprint": "recorded",
                        "reason": "owner_dirty",
                    }
                }
            },
        }
        outcomes: dict = {}
        outcomes["refresh"] = supervisor._refresh_reused_worker_worktree(
            self.repo, worktree, self.base, branch, protected_paths=PROTECTED
        )
        outcomes["identity"] = worker_workspace.compute_worktree_state_identity(worktree, protected_paths=PROTECTED)
        worker_workspace.observe_worker_worktree_activity(config, state, worker, task)
        outcomes["observer"] = worker["worktree_activity"]
        outcomes["seal"] = supervisor.seal_worker_handoff(config, state, worker, task)
        request = supervisor.DeliveryRequest(
            agent_id="claude",
            provider="claude",
            delivery_mode="claude",
            message="wake",
            task_id=task["id"],
            reason="owned_in_progress_dispatch",
            metadata={"protected_paths": PROTECTED},
        )
        outcomes["continuation"] = supervisor.sealed_owner_continuation_allowed(
            config, state, request, task, target_agent="Claude", worktree_path=worktree, branch=branch
        )
        outcomes["preempt"] = supervisor.worker_can_be_preempted(config, worker, {task["id"]: task}, state)
        outcomes["quarantine"] = worker_workspace._quarantine_and_preserve_dirty_worktree(
            config, state, worktree, task["id"], expected_branch=branch, run_id=worker["run_id"],
            owning_repo_root=self.repo, protected_paths=PROTECTED,
        )
        outcomes["preserve"] = supervisor.preserve_dead_worker_worktree(config, state, worker, task=task)
        return outcomes

    def test_body_only_in_index_or_on_disk_is_refused_before_any_reader_runs(self) -> None:
        plants = (
            self._plant_staged_body,
            self._plant_index_only_body,
            self._plant_untracked_ignore,
            self._plant_untracked_file_at_root,
            self._plant_fifo_at_root,
        )
        commands: list[list[str]] = []
        real_run = subprocess.run

        def recording_run(args, *a, **kw):
            commands.append(list(args))
            return real_run(args, *a, **kw)

        for number, plant in enumerate(plants):
            with self.subTest(plant.__name__):
                commands.clear()
                worktree, branch, config, worker, task = self._protected_checkout(f"PROT-BODY-{number}")
                plant(worktree)
                self.assertEqual(
                    worktree_cleanliness.inspect_protected_git_metadata(
                        worktree, "HEAD", PROTECTED, worktree_path=worktree, check_index=True
                    ).reason,
                    "metadata_safe",
                    "the gap this closes: the metadata verdict alone lets a reader through",
                )
                with mock.patch("subprocess.run", side_effect=recording_run):
                    outcomes = self._read_through_every_entry(worktree, branch, config, worker, task)

                self.assertEqual([c for c in commands if "status" in c or "diff" in c], [])
                self.assertFalse(outcomes["refresh"][0])
                self.assertIn("protected_entry_", outcomes["refresh"][1])
                self.assertTrue(outcomes["identity"].startswith("protected_metadata_refused:"), outcomes["identity"])
                self.assertEqual(
                    (outcomes["observer"]["status"], outcomes["observer"]["reason"]),
                    ("unverifiable", "protected_metadata_refused"),
                )
                self.assertEqual((outcomes["seal"].accepted, outcomes["seal"].reason), (False, "protected_metadata_refused"))
                self.assertEqual(outcomes["continuation"], (False, "protected_metadata_refused"))
                self.assertFalse(outcomes["preempt"])
                for name in ("quarantine", "preserve"):
                    self.assertFalse(outcomes[name], name)
                    self.assertEqual(outcomes[name].reason, "protected_metadata_refused", name)
                self.assertFalse((self.root / ".orchestrator" / "worktree-dirt-backups").exists())

    # --- the shared protected body domain, which binds every task

    DOMAIN_COPY = "archive/untracked/vault/copies/body.py.txt"

    def _enter_body_domain(self, *, tracked: bool = True) -> None:
        """A synthetic domain; with ``tracked`` the base also archives one copy of it."""
        for patcher in (
            mock.patch.object(worktree_cleanliness, "PROTECTED_BODY_PREFIXES", ("vault/copies",)),
            mock.patch.object(worktree_cleanliness, "PROTECTED_BODY_NAMES", ("synthetic_asset.py",)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        if tracked:
            (self.repo / self.DOMAIN_COPY).parent.mkdir(parents=True)
            (self.repo / self.DOMAIN_COPY).write_text("synthetic archived copy\n", encoding="utf-8")
            self._git(self.repo, "add", self.DOMAIN_COPY)
            self._git(self.repo, "commit", "-m", "archive a synthetic copy")
            self.base = self._rev(self.repo, "HEAD")

    def test_creation_excludes_the_body_domain_before_materializing_for_an_unprotected_task(self) -> None:
        self._enter_body_domain()
        worktree = (self.root / "worktrees" / "pantheon" / "dom-create-001").resolve()
        order: list[str] = []
        real_install = worktree_cleanliness.install_protected_body_sparse
        real_run = subprocess.run

        def recording_install(path, *a, **kw):
            order.append("exclude")
            return real_install(path, *a, **kw)

        def recording_run(args, *a, **kw):
            if list(args[:2]) == ["git", "read-tree"]:
                order.append("materialize")
            return real_run(args, *a, **kw)

        with mock.patch.object(worker_workspace, "install_protected_body_sparse", side_effect=recording_install), \
             mock.patch("subprocess.run", side_effect=recording_run):
            ok, error = supervisor._create_worker_worktree(self.repo, worktree, "task/DOM-CREATE-001", self.base)

        self.assertTrue(ok, error)
        self.assertEqual(order, ["exclude", "materialize"])
        self.assertTrue((worktree / "README.md").is_file())
        self.assertFalse(os.path.lexists(worktree / self.DOMAIN_COPY))
        self.assertEqual(self._git(worktree, "ls-files", "-t", "--", self.DOMAIN_COPY).stdout.split()[0], "S")
        ok, status = supervisor._refresh_reused_worker_worktree(self.repo, worktree, self.base, "task/DOM-CREATE-001")
        self.assertTrue(ok, status)
        self.assertEqual(worker_workspace.compute_worktree_state_identity(worktree), f"clean:{self.base}")

    def test_checkout_blank_lines_do_not_change_protected_sparse_rules(self) -> None:
        self._enter_body_domain()
        worktree = self.root / "wt-dom-checkout-blank"
        created, error = supervisor._create_worker_worktree(self.repo, worktree, "task/DOM-BLANK-001", self.base)
        self.assertTrue(created, error)
        patterns = Path(self._git(
            worktree, "rev-parse", "--path-format=absolute", "--git-path", "info/sparse-checkout",
        ).stdout.strip())
        original = patterns.read_text(encoding="utf-8")
        patterns.write_text("\n" + original + "\n", encoding="utf-8")

        self.assertIsNone(worktree_cleanliness.protected_body_checkout_refusal(worktree, require_sparse=True))
        self.assertFalse(os.path.lexists(worktree / self.DOMAIN_COPY))

        patterns.write_text("\n" + original + " \n", encoding="utf-8")
        refusal = worktree_cleanliness.protected_body_checkout_refusal(worktree, require_sparse=True)
        self.assertIn("sparse patterns differ", refusal or "")

    def test_creation_keeps_every_denied_name_spelling_out(self) -> None:
        self._enter_body_domain(tracked=False)
        control = "archive/vault/copiesx/keep.txt"
        (self.repo / control).parent.mkdir(parents=True)
        (self.repo / control).touch()
        self._git(self.repo, "add", control)
        base = self._domain_introducing_base()
        worktree = (self.root / "worktrees" / "pantheon" / "dom-spell-001").resolve()
        ok, error = supervisor._create_worker_worktree(self.repo, worktree, "task/DOM-SPELL-001", base)
        self.assertTrue(ok, error)
        for name in (self.DOMAIN_COPY, "archive/vault/copies", *self.DOMAIN_SPELLINGS):
            with self.subTest(path=name):
                self.assertTrue(worktree_cleanliness.in_protected_body_domain(name))
                self.assertFalse(os.path.lexists(worktree / name))
                self.assertEqual(self._git(worktree, "ls-files", "-t", "--", name).stdout.split()[0], "S")
        self.assertTrue((worktree / control).is_file())
        self.assertTrue((worktree / "README.md").is_file())
        self.assertIsNone(worktree_cleanliness.protected_body_checkout_refusal(worktree, require_sparse=True))
        self.assertEqual(worker_workspace.compute_worktree_state_identity(worktree), f"clean:{base}")

    def test_pinned_tracked_file_is_excluded_and_reviewable_without_exposing_its_body(self) -> None:
        self._enter_body_domain()
        protected = ("frozen_fixture.py",)
        manifest = Path("config/code-boundaries.yaml")
        (self.repo / manifest.parent).mkdir()
        self._commit_on_dev(str(manifest), "boundaries: {}\n")
        pin = self._commit_on_dev(protected[0], "synthetic frozen source")
        head = self._commit_on_dev("use_case.py", "import frozen_fixture\n")
        branch = "task/PINNED-TRACKED-001"
        worktree = self.root / "wt-pinned-tracked"
        ok, error = supervisor._create_worker_worktree(
            self.repo, worktree, branch, pin, protected_paths=protected, frozen_base=pin,
        )
        self.assertTrue(ok, error)
        ok, result = supervisor._refresh_reused_worker_worktree(
            self.repo, worktree, head, branch, required_head=head, protected_paths=protected, frozen_base=pin,
        )
        self.assertTrue(ok, result)
        self.assertEqual(result, f"review_head_pinned_at_{head[:12]}")
        self.assertFalse(os.path.lexists(worktree / self.DOMAIN_COPY))
        target = worktree / protected[0]
        self.assertFalse(target.exists())
        self.assertEqual(self._git(worktree, "ls-files", "-t", "--", protected[0]).stdout.strip(), f"S {protected[0]}")
        status_file = self.root / "task-registry.json"
        task = {"id": "PINNED-TRACKED-001", "protected_paths": list(protected), "frozen_evidence_base_sha": pin}
        status_file.write_text(json.dumps({"tasks": [task]}))
        upstream = "refs/remotes/origin/dev"
        self._git(self.repo, "update-ref", upstream, pin)
        argv = [
            "--repo", str(worktree), "--task-id", task["id"], "--status-file", str(status_file),
            "--upstream-ref", upstream,
        ]
        self.assertEqual(worktree_cleanliness.main(argv), 0)
        boundary_context = argparse.Namespace(task_id=task["id"], status_file=status_file, upstream_ref=upstream)
        sources = check_code_boundaries.verified_frozen_sources(boundary_context, worktree, worktree / manifest)
        self.assertEqual(sources, frozenset(protected))
        classified = [
            check_code_boundaries.ClassifiedFile(protected[0], "verification", "test", False),
            check_code_boundaries.ClassifiedFile("use_case.py", "product", "runtime", True),
        ]
        boundaries = {"boundaries": {"product": {"allowed_import_scopes": ["product"]}, "verification": {}}}
        errors = check_code_boundaries.validate_import_boundaries(
            worktree, classified, boundaries, frozen_sources=sources,
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("use_case.py", errors[0])
        self.assertIn("frozen_fixture", errors[0])
        (worktree / manifest).write_text("boundaries: {changed: {}}\n")
        with self.assertRaisesRegex(ValueError, "unchanged upstream code boundary manifest"):
            check_code_boundaries.verified_frozen_sources(boundary_context, worktree, worktree / manifest)
        (worktree / manifest).write_text("boundaries: {}\n")

        status_file.write_text(json.dumps({"tasks": [{**task, "frozen_evidence_base_sha": head}]}))
        self.assertEqual(worktree_cleanliness.main(argv), 1)
        status_file.write_text(json.dumps({"tasks": [task]}))
        self.assertEqual(
            worker_workspace.compute_worktree_state_identity(worktree, protected_paths=protected, frozen_base=pin),
            f"clean:{head}",
        )
        sandbox = worktree_cleanliness.plan_protected_execution(worktree, protected)
        self.assertIn(target, sandbox.absent_frozen_paths)
        shadow = next(op for op in sandbox.operations if op[0] == "shadow" and op[1] == worktree)
        self.assertIn(("README.md", "rw", None), shadow[2])
        self.assertFalse(target.exists())
        self.assertEqual(worktree_cleanliness.main(argv), 0)

        target.mkdir()
        self.assertEqual(worktree_cleanliness.main(argv), 1)
        target.rmdir()
        self._git(worktree, "update-index", "--skip-worktree", "--", protected[0])

        changed = self._commit_on_dev(protected[0], "synthetic alteration")
        refusal = worker_workspace._protected_commit_refusal(
            worktree, changed, protected, checkout_into=worktree, frozen_base=pin,
        )
        self.assertIn("frozen_path_changed", refusal or "")
        self.assertFalse(target.exists())

        # Writing stage-zero metadata for another blob cannot masquerade as
        # an unchanged sparse body, even when the working file is absent.
        blob = self._git(self.repo, "rev-parse", f"{changed}:{protected[0]}").stdout.strip()
        self._git(worktree, "update-index", "--cacheinfo", f"100644,{blob},{protected[0]}")
        self._git(worktree, "update-index", "--skip-worktree", "--", protected[0])
        self.assertEqual(worktree_cleanliness.main(argv), 1)
        self.assertFalse(target.exists())

    def test_creation_still_refuses_a_task_protected_tree_before_any_exclusion(self) -> None:
        self._enter_body_domain()
        worktree = self.root / "wt-dom-tracked"
        with mock.patch.object(worker_workspace, "install_protected_body_sparse") as excluded:
            ok, error = supervisor._create_worker_worktree(
                self.repo, worktree, "task/DOM-TRACKED-001", self._tracked_protected_commit(), protected_paths=PROTECTED
            )
        self.assertFalse(ok)
        self.assertIn("protected_entry_tracked", error or "")
        excluded.assert_not_called()

    def test_failed_exclusion_abandons_the_unmaterialized_registration(self) -> None:
        self._enter_body_domain()
        worktree = self.root / "wt-dom-fail"
        with mock.patch.object(worker_workspace, "install_protected_body_sparse", return_value="sparse_exclusion_failed: x"):
            ok, error = supervisor._create_worker_worktree(self.repo, worktree, "task/DOM-FAIL-001", self.base)
        self.assertFalse(ok)
        self.assertIn("sparse_exclusion_failed", error or "")
        self.assertFalse(worktree.exists())

    # POSIX Git keeps a backslash inside one name, where the domain reads a separator.
    DOMAIN_SPELLINGS = ("archive/vault\\copies/body.txt", "archive\\vault/copies/body.txt")

    def _domain_introducing_base(self) -> str:
        """Advance dev with generic empty domain entries: a copy, its exact-prefix twin, backslash spellings."""
        for name in (self.DOMAIN_COPY, "archive/vault/copies", *self.DOMAIN_SPELLINGS):
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).touch()
            self._git(self.repo, "add", name)
        self._git(self.repo, "commit", "-m", "archive generic domain entries")
        return self._rev(self.repo, "HEAD")

    def test_reuse_refuses_a_target_bringing_the_domain_into_an_unexcluded_checkout(self) -> None:
        """Empty task protection, no current domain entry: the target alone needs the exclusion."""
        self._enter_body_domain(tracked=False)
        old_base = self.base
        worktree = (self.root / "wt-dom-reuse-legacy").resolve()
        # A registered, same-common-dir checkout made before the exclusion existed.
        self._git(self.repo, "worktree", "add", "-b", "task/DOM-REUSE-001", str(worktree), old_base)
        self.assertIsNone(worktree_cleanliness.protected_body_checkout_refusal(worktree))
        new_base = self._domain_introducing_base()
        merges: list[list[str]] = []
        real_run = subprocess.run

        def recording_run(args, *a, **kw):
            if list(args[:2]) in (["git", "merge"], ["git", "checkout"], ["git", "read-tree"]):
                merges.append(list(args))
            return real_run(args, *a, **kw)

        for label, kwargs in (("base fast-forward", {}), ("review pin", {"required_head": new_base})):
            with self.subTest(path=label):
                merges.clear()
                with mock.patch("subprocess.run", side_effect=recording_run):
                    ok, status = supervisor._refresh_reused_worker_worktree(
                        self.repo, worktree, new_base, "task/DOM-REUSE-001", protected_paths=(), **kwargs
                    )
                self.assertFalse(ok)
                self.assertIn("protected_metadata_refused", status)
                self.assertIn("sparse checkout is not enabled", status)
                self.assertEqual(merges, [], "refused before Git could write a file")
                self.assertEqual(self._rev(worktree, "HEAD"), old_base)
                self.assertEqual(self._git(worktree, "symbolic-ref", "--short", "HEAD").stdout.strip(), "task/DOM-REUSE-001")
                for name in (self.DOMAIN_COPY, "archive/vault/copies", "archive", *self.DOMAIN_SPELLINGS):
                    self.assertFalse(os.path.lexists(worktree / name), name)

    def test_reuse_of_an_excluded_checkout_keeps_target_domain_entries_out(self) -> None:
        self._enter_body_domain(tracked=False)
        worktree = (self.root / "worktrees" / "pantheon" / "dom-reuse-002").resolve()
        ok, error = supervisor._create_worker_worktree(self.repo, worktree, "task/DOM-REUSE-002", self.base)
        self.assertTrue(ok, error)
        new_base = self._domain_introducing_base()
        ok, status = supervisor._refresh_reused_worker_worktree(
            self.repo, worktree, new_base, "task/DOM-REUSE-002", protected_paths=()
        )
        self.assertTrue(ok, status)
        self.assertEqual(status, f"ff_to_{new_base[:12]}")
        self.assertEqual(self._rev(worktree, "HEAD"), new_base)
        for name in (self.DOMAIN_COPY, "archive/vault/copies", *self.DOMAIN_SPELLINGS):
            with self.subTest(path=name):
                self.assertFalse(os.path.lexists(worktree / name))
                self.assertEqual(self._git(worktree, "ls-files", "-t", "--", name).stdout.split()[0], "S")
        self.assertIsNone(worktree_cleanliness.protected_body_checkout_refusal(worktree, require_sparse=True))
        self.assertEqual(worker_workspace.compute_worktree_state_identity(worktree), f"clean:{new_base}")

    def test_checkout_holding_a_domain_copy_is_refused_by_every_reader_and_left_in_place(self) -> None:
        self._enter_body_domain()
        worktree, branch, config, worker, task = self._protected_checkout("DOM-LEGACY-001")
        self.assertTrue((worktree / self.DOMAIN_COPY).is_file(), "a checkout made without the exclusion")
        (worktree / "owner-wip.txt").write_text("keep me\n", encoding="utf-8")
        commands: list[list[str]] = []
        real_run = subprocess.run

        def recording_run(args, *a, **kw):
            commands.append(list(args))
            return real_run(args, *a, **kw)

        with mock.patch("subprocess.run", side_effect=recording_run):
            outcomes = self._read_through_every_entry(worktree, branch, config, worker, task)

        self.assertEqual([c for c in commands if "status" in c or "diff" in c], [])
        self.assertFalse(outcomes["refresh"][0])
        self.assertIn("protected_body_not_excluded", outcomes["refresh"][1])
        self.assertTrue(outcomes["identity"].startswith("protected_metadata_refused:"), outcomes["identity"])
        self.assertEqual(
            (outcomes["observer"]["status"], outcomes["observer"]["reason"]),
            ("unverifiable", "protected_metadata_refused"),
        )
        self.assertEqual((outcomes["seal"].accepted, outcomes["seal"].reason), (False, "protected_metadata_refused"))
        self.assertEqual(outcomes["continuation"], (False, "protected_metadata_refused"))
        self.assertFalse(outcomes["preempt"])
        for name in ("quarantine", "preserve"):
            self.assertEqual(outcomes[name].reason, "protected_metadata_refused", name)
        self.assertFalse((self.root / ".orchestrator" / "worktree-dirt-backups").exists())
        self.assertTrue((worktree / self.DOMAIN_COPY).is_file(), "refusal never deletes the copy")
        self.assertEqual((worktree / "owner-wip.txt").read_text(encoding="utf-8"), "keep me\n")

    def test_untracked_domain_dirt_is_neither_hashed_backed_up_nor_sealed(self) -> None:
        self._enter_body_domain(tracked=False)
        worktree, branch, config, worker, task = self._protected_checkout("DOM-DIRT-001")
        copy = worktree / "notes" / "vault" / "copies" / "copy.txt"
        copy.parent.mkdir(parents=True)
        copy.write_text("synthetic stray copy\n", encoding="utf-8")
        (worktree / "owner-wip.txt").write_text("keep me\n", encoding="utf-8")
        opened: list[str] = []
        real_open = open

        def recording_open(path, *a, **kw):
            opened.append(str(path))
            return real_open(path, *a, **kw)

        with mock.patch("builtins.open", side_effect=recording_open), \
             mock.patch.object(worker_workspace.shutil, "copy2") as copied:
            outcome = worker_workspace._quarantine_and_preserve_dirty_worktree(
                config, {"workers": {}}, worktree, task["id"], expected_branch=branch, run_id=worker["run_id"],
                owning_repo_root=self.repo,
            )
        # The shared domain guard refuses from untracked names before status,
        # so the dirt is never listed, hashed, backed up or sealed.
        self.assertEqual(outcome.reason, "protected_metadata_refused")
        self.assertIn("notes/vault/copies/copy.txt is untracked domain content", outcome.detail)
        copied.assert_not_called()
        self.assertFalse([name for name in opened if "vault/copies" in name])
        inspection = worktree_cleanliness.inspect_worktree(worktree, materialized_paths=["notes"])
        self.assertEqual(inspection.kind, "protected_metadata_refused")
        self.assertIn("untracked domain content", inspection.detail)
        self.assertFalse(inspection.handoff_clean)
        self.assertEqual(inspection.fingerprint, "")
        # Were such an entry ever listed, the merge seal still refuses to bind it.
        listed = worktree_cleanliness.WorktreeInspection(
            kind="owner_dirty",
            entries=(("??", "notes/vault/copies/copy.txt"),),
            blocking_entries=(("??", "notes/vault/copies/copy.txt"),),
            fingerprint="x",
            detail="",
        )
        self.assertIsNone(worker_workspace._interrupted_merge_worktree_fingerprint(worktree, listed))
        self.assertTrue(copy.is_file())

    def test_empty_mount_point_of_a_real_protected_launch_stays_a_healthy_checkout(self) -> None:
        worktree, branch, config, worker, task = self._protected_checkout("PROT-MOUNT-001")
        for name, ready in (
            ("nothing there", lambda: None),
            ("mount point", lambda: worktree_cleanliness.plan_protected_execution(worktree, PROTECTED)),
        ):
            with self.subTest(name):
                ready()
                self.assertEqual((worktree / PROTECTED[0]).is_dir(), name == "mount point")
                outcomes = self._read_through_every_entry(worktree, branch, config, worker, task)
                self.assertTrue(outcomes["refresh"][0], outcomes["refresh"][1])
                self.assertEqual(outcomes["identity"], f"clean:{self.base}")
                self.assertEqual(outcomes["observer"]["status"], "verified")
                self.assertTrue(outcomes["seal"].accepted, outcomes["seal"].reason)
                self.assertEqual(outcomes["continuation"], (False, "dirt_changed"))
                self.assertTrue(outcomes["preempt"])
                for key in ("quarantine", "preserve"):
                    self.assertEqual(outcomes[key].reason, "worktree_clean", key)

    def test_owner_dirt_beside_a_mount_point_keeps_its_sealed_continuation_and_backup(self) -> None:
        worktree, branch, config, worker, task = self._protected_checkout("PROT-MOUNT-002")
        worktree_cleanliness.plan_protected_execution(worktree, PROTECTED)
        (worktree / "owner-wip.txt").write_text("keep me\n", encoding="utf-8")
        seal = supervisor.seal_worker_handoff(config, {}, worker, task)
        self.assertEqual((seal.accepted, seal.reason), (False, "owner_dirty"))
        state: dict = {"workers": {}}
        supervisor.record_unsealed_worker_handoff(config, state, worker, task, seal)
        request = supervisor.DeliveryRequest(
            agent_id="claude",
            provider="claude",
            delivery_mode="claude",
            message="wake",
            task_id=task["id"],
            reason="owned_in_progress_dispatch",
            metadata={"protected_paths": PROTECTED},
        )
        allowed, detail = supervisor.sealed_owner_continuation_allowed(
            config, state, request, task, target_agent="Claude", worktree_path=worktree, branch=branch
        )
        self.assertTrue(allowed, detail)
        outcome = worker_workspace._quarantine_and_preserve_dirty_worktree(
            config, state, worktree, task["id"], expected_branch=branch, run_id=worker["run_id"],
            owning_repo_root=self.repo, protected_paths=PROTECTED,
        )
        self.assertTrue(outcome, getattr(outcome, "reason", ""))
        self.assertEqual((worktree / "owner-wip.txt").read_text(encoding="utf-8"), "keep me\n")

    def test_preemption_denies_on_task_or_recorded_protection_alone(self) -> None:
        worktree, _branch, config, worker, task = self._protected_checkout("PROT-PREEMPT-001")
        self._plant_untracked_ignore(worktree)
        for name, recorded, on_task in (("recorded only", PROTECTED, None), ("task only", None, PROTECTED)):
            with self.subTest(name):
                worker["request_snapshot"]["metadata"] = {"protected_paths": recorded} if recorded else {}
                record = {**task, "protected_paths": on_task} if on_task else task
                with mock.patch("worktree_cleanliness.inspect_worktree") as inspect:
                    self.assertFalse(supervisor.worker_can_be_preempted(config, worker, {task["id"]: record}, {}))
                inspect.assert_not_called()

    def test_entry_beside_the_prefix_is_not_refused(self) -> None:
        worktree, _branch, config, worker, task = self._protected_checkout("PROT-SIBLING-001")
        (worktree / "guarded").mkdir()
        (worktree / "guarded/zone-two.txt").write_text("next door\n", encoding="utf-8")
        self._git(worktree, "add", "guarded/zone-two.txt")
        seal = supervisor.seal_worker_handoff(config, {}, worker, task)
        self.assertEqual(seal.reason, "owner_dirty")

    def test_a_current_checkout_that_cannot_be_proven_empty_is_refused(self) -> None:
        worktree, _branch, _config, _worker, _task = self._protected_checkout("PROT-ERROR-001")

        def refuse() -> str | None:
            return worker_workspace._protected_commit_refusal(
                worktree, "HEAD", tuple(PROTECTED), worktree_path=worktree, check_index=True
            )

        self.assertIsNone(refuse())
        for name, failure in (
            ("unsupported format", subprocess.CompletedProcess([], 129, b"", b"usage")),
            ("git unavailable", None),
        ):
            with self.subTest(name), mock.patch.object(worktree_cleanliness, "_git_metadata", return_value=failure):
                self.assertIn("unreadable_metadata: index", refuse() or "")
        worktree_cleanliness.plan_protected_execution(worktree, PROTECTED)
        self.assertIsNone(refuse())
        real_scandir = os.scandir

        def deny_target_scandir(target="."):
            if isinstance(target, Path) and target == worktree / PROTECTED[0]:
                raise PermissionError("denied")
            return real_scandir(target)

        def deny_untracked_scandir(target="."):
            if isinstance(target, int):  # the untracked scan lists through directory handles
                raise PermissionError("denied")
            return real_scandir(target)

        with mock.patch.object(worker_workspace.os, "scandir", side_effect=PermissionError("denied")):
            self.assertIn("unreadable_metadata: git directory", refuse() or "")
        with mock.patch.object(worker_workspace.os, "scandir", side_effect=deny_untracked_scandir):
            self.assertIn("unreadable_metadata: untracked entries", refuse() or "")
        with mock.patch.object(worker_workspace.os, "scandir", side_effect=deny_target_scandir):
            self.assertIn("unreadable_metadata: worktree", refuse() or "")
        (worktree / "guarded").chmod(0)
        try:
            self.assertIn("protected_metadata_refused", refuse() or "")
        finally:
            (worktree / "guarded").chmod(0o755)

    def _prune_with_protected_task(
        self, protected_on: str, *, plant: bool = True, archive_outcome: object = None
    ) -> tuple[Path, list[list[str]], dict]:
        task_id = f"PROT-PRUNE-{protected_on.upper().replace(' ', '-')}"
        worktree, _branch, config, _worker, task = self._protected_checkout(task_id)
        if plant:
            self._plant_untracked_ignore(worktree)
        else:
            worktree_cleanliness.plan_protected_execution(worktree, PROTECTED)
        task.update(status="done")
        lease: dict = {}
        if protected_on == "board":
            task["protected_paths"] = PROTECTED
        elif protected_on == "lease":
            lease["protected_paths"] = PROTECTED
        Path(config["paths"]["status_file"]).write_text(json.dumps({"tasks": [task]}), encoding="utf-8")
        archived = {**task, "protected_paths": PROTECTED} if protected_on == "archive" else archive_outcome
        config["worker_worktree_housekeeping"] = {"enabled": True, "tick_interval_seconds": 0}
        state: dict = {"workers": {}, "worker_worktrees": {"leases": {task_id: lease}}}
        if protected_on in {"archive", "unreadable archive"}:
            Path(config["paths"]["status_file"]).write_text(json.dumps({"tasks": []}), encoding="utf-8")
        with (
            mock.patch.object(
                supervisor,
                "load_archived_task",
                **({"side_effect": archived} if isinstance(archived, Exception) else {"return_value": archived}),
            ),
            mock.patch.object(supervisor, "_task_settlement", return_value="settled"),
        ):
            commands = self._run_pruner(config, state)
        return worktree, commands, state

    def _run_pruner(self, config: dict, state: dict) -> list[list[str]]:
        base = worker_workspace.WorkerBaseResolution(
            repository_id="pantheon", default_branch="dev", sha=self.base, remote_ref="refs/remotes/origin/dev"
        )
        commands: list[list[str]] = []
        real_run = subprocess.run

        def recording_run(args, *a, **kw):
            commands.append(list(args))
            return real_run(args, *a, **kw)

        with (
            mock.patch("subprocess.run", side_effect=recording_run),
            mock.patch.object(supervisor, "resolve_worker_base", return_value=(base, None)),
            mock.patch.object(supervisor, "_scan_process_paths_in_root", return_value=set()),
            mock.patch(
                "multi_repo_registry.iter_local_repositories",
                return_value=[{"id": "pantheon", "default_branch": "dev", "resolved_local_path": self.repo}],
            ),
        ):
            supervisor.prune_orphan_worktrees(config, state)
        return commands

    def _prune_with_real_authority(self, task_id: str, *, archive=None, board=None, plant: bool = True):
        """The real loader over real bytes, with a detached HEAD that really is merged.

        `archive` and `board` each receive their real path and may write what they like.
        """
        worktree, _branch, config, _worker, _task = self._protected_checkout(task_id)
        self._git(worktree, "checkout", "--detach", self.base)
        if plant:
            # Anything that reaches `git status` now sees dirt, so the refusal
            # counter below tells "refused unread" from "read, then refused".
            self._plant_untracked_ignore(worktree)
        status_file = Path(config["paths"]["status_file"])
        status_file.write_text(json.dumps({"tasks": []}), encoding="utf-8")
        if board is not None:
            board(status_file)
        config["worker_worktree_housekeeping"] = {"enabled": True, "tick_interval_seconds": 0}
        archive_root = self.root / "ai-task-archive"
        state: dict = {"workers": {}, "worker_worktrees": {"leases": {}}}
        with (
            mock.patch.multiple(
                task_archive,
                STATUS_ROOT=self.root,
                ARCHIVE_DIR=archive_root,
                ARCHIVE_TASKS_DIR=archive_root / "tasks",
                ARCHIVE_CORRECTIONS_DIR=archive_root / "corrections",
                ARCHIVE_INDEX_FILE=archive_root / "index.json",
            ),
            # load_json re-reads an unparseable file for a couple of seconds.
            mock.patch("common.time.sleep"),
        ):
            if archive is not None:
                path = task_archive.archive_task_path(task_id)
                path.parent.mkdir(parents=True, exist_ok=True)
                archive(path)
            commands = self._run_pruner(config, state)
        return worktree, commands, state

    def test_pruner_refuses_a_protected_worktree_before_status_or_removal(self) -> None:
        for protected_on in ("board", "archive", "lease"):
            with self.subTest(protected_on):
                worktree, commands, state = self._prune_with_protected_task(protected_on)
                self.assertTrue(worktree.is_dir())
                self.assertEqual([c for c in commands if "status" in c or c[-2:-1] == ["remove"]], [])
                self.assertEqual(
                    state["worker_worktree_housekeeping"]["last_scan"]["skipped"], {"protected_metadata_refused": 1}
                )
                self._git(self.repo, "worktree", "remove", "--force", str(worktree))

    def test_pruner_keeps_a_worktree_whose_archived_protection_cannot_be_read(self) -> None:
        for name, failure in (("corrupt", ValueError("not json")), ("unreadable", PermissionError("denied"))):
            with self.subTest(name):
                worktree, commands, state = self._prune_with_protected_task("unreadable archive", archive_outcome=failure)
                self.assertTrue(worktree.is_dir())
                self.assertEqual([c for c in commands if "status" in c or c[-2:-1] == ["remove"]], [])
                self.assertEqual(
                    state["worker_worktree_housekeeping"]["last_scan"]["skipped"], {"protected_metadata_refused": 1}
                )
                self._git(self.repo, "worktree", "remove", "--force", str(worktree))
                self._git(self.repo, "branch", "-D", "task/PROT-PRUNE-UNREADABLE-ARCHIVE")

    def test_pruner_treats_an_archive_that_vanished_as_absent(self) -> None:
        worktree, _commands, state = self._prune_with_protected_task(
            "unreadable archive", plant=False, archive_outcome=FileNotFoundError("gone")
        )
        self.assertFalse(worktree.exists())
        self.assertEqual(state["worker_worktree_housekeeping"]["last_scan"]["removed"], 1)

    def test_pruner_refuses_an_existing_archive_it_cannot_use_before_reading_the_checkout(self) -> None:
        def text(content: str):
            return lambda path: path.write_text(content, encoding="utf-8")

        def foreign_task(path: Path) -> None:
            path.write_text(json.dumps({"task": {"id": "SOMEONE-ELSE", "status": "done"}}), encoding="utf-8")

        cases = {
            "wrong_shape": text("[]"),
            "blank": text(""),
            "empty_envelope": text("{}"),
            "no_task": text('{"terminal_status": "done"}'),
            "task_not_a_record": text('{"task": []}'),
            "empty_task": text('{"task": {}}'),
            "malformed_protection": None,
            "foreign_task": foreign_task,
            "unparseable": text("{"),
            "directory": lambda path: path.mkdir(),
            "dangling_link": lambda path: path.symlink_to(path.with_name("missing.json")),
        }
        for number, (name, archive) in enumerate(cases.items()):
            task_id = f"PROT-INVALID-ARCHIVE-{number}"
            if archive is None:
                archive = text(json.dumps({"task": {"id": task_id, "status": "done", "protected_paths": "guarded/zone"}}))
            with self.subTest(name):
                worktree, commands, state = self._prune_with_real_authority(task_id, archive=archive)
                self.assertTrue(worktree.is_dir())
                self.assertEqual([c for c in commands if "status" in c or c[-2:-1] == ["remove"]], [])
                self.assertEqual(
                    state["worker_worktree_housekeeping"]["last_scan"]["skipped"], {"protected_metadata_refused": 1}
                )
                self._git(self.repo, "worktree", "remove", "--force", str(worktree))

    def test_pruner_refuses_when_the_board_cannot_say_what_the_task_protected(self) -> None:
        def text(content: str):
            return lambda path: path.write_text(content, encoding="utf-8")

        cases = {
            "missing": lambda path: path.unlink(),
            "blank": text(""),
            "empty_object": text("{}"),
            "wrong_shape": text("[]"),
            "tasks_not_a_list": text('{"tasks": null}'),
            "task_not_a_record": text('{"tasks": [1]}'),
            "unparseable": text("{"),
        }
        for number, (name, board) in enumerate(cases.items()):
            with self.subTest(name):
                worktree, commands, state = self._prune_with_real_authority(f"PROT-INVALID-BOARD-{number}", board=board)
                self.assertTrue(worktree.is_dir())
                self.assertEqual([c for c in commands if "status" in c or c[-2:-1] == ["remove"]], [])
                self.assertEqual(
                    state["worker_worktree_housekeeping"]["last_scan"]["skipped"], {"protected_metadata_refused": 1}
                )
                self._git(self.repo, "worktree", "remove", "--force", str(worktree))

    def test_pruner_reads_a_usable_archive_with_the_real_loader(self) -> None:
        def archived(task_id: str, **fields):
            task = {"id": task_id, "status": "done", **fields}
            return lambda path: path.write_text(
                json.dumps({"terminal_status": "done", "terminal_outcome": "completed", "task": task}), encoding="utf-8"
            )

        worktree, commands, state = self._prune_with_real_authority(
            "PROT-VALID-PROTECTED", archive=archived("PROT-VALID-PROTECTED", protected_paths=PROTECTED)
        )
        self.assertTrue(worktree.is_dir())
        self.assertEqual([c for c in commands if "status" in c], [])
        self.assertEqual(state["worker_worktree_housekeeping"]["last_scan"]["skipped"], {"protected_metadata_refused": 1})
        self._git(self.repo, "worktree", "remove", "--force", str(worktree))

        worktree, commands, state = self._prune_with_real_authority(
            "PROT-VALID-PLAIN", archive=archived("PROT-VALID-PLAIN"), plant=False
        )
        self.assertFalse(worktree.exists())
        self.assertTrue([c for c in commands if "status" in c])
        self.assertEqual(state["worker_worktree_housekeeping"]["last_scan"]["removed"], 1)

    def test_pruner_keeps_reclaiming_a_merged_checkout_whose_task_has_no_record_at_all(self) -> None:
        worktree, commands, state = self._prune_with_real_authority("PROT-TRULY-ABSENT", plant=False)
        self.assertFalse(worktree.exists())
        self.assertTrue([c for c in commands if "status" in c])
        self.assertEqual(state["worker_worktree_housekeeping"]["last_scan"]["removed"], 1)

    def test_pruner_still_reclaims_a_settled_protected_worktree_holding_only_its_mount_point(self) -> None:
        worktree, commands, state = self._prune_with_protected_task("board", plant=False)
        self.assertFalse(worktree.exists())
        self.assertEqual(state["worker_worktree_housekeeping"]["last_scan"]["removed"], 1)
        self.assertTrue([c for c in commands if "status" in c])

    def test_new_allocation_is_metadata_first_at_the_exact_base(self) -> None:
        worktree = self.root / "wt-new"
        commands: list[list[str]] = []
        real_run = subprocess.run

        def recording_run(args, *a, **kw):
            commands.append(list(args))
            return real_run(args, *a, **kw)

        real_add = worker_workspace._run_git_letting_it_undo

        def recording_add(command, cwd):
            commands.append(list(command))
            return real_add(command, cwd)

        with (
            mock.patch("subprocess.run", side_effect=recording_run),
            mock.patch.object(worker_workspace, "_run_git_letting_it_undo", side_effect=recording_add),
        ):
            ok, error = supervisor._create_worker_worktree(
                self.repo, worktree, "task/PROT-NEW-001", self.base, protected_paths=PROTECTED
            )

        self.assertTrue(ok, error)
        add = next(cmd for cmd in commands if cmd[:3] == ["git", "worktree", "add"])
        self.assertIn("--no-checkout", add)
        self.assertLess(
            commands.index(add),
            next(i for i, cmd in enumerate(commands) if cmd[:2] == ["git", "read-tree"]),
        )
        self.assertEqual(self._rev(worktree, "HEAD"), self.base)
        self.assertEqual(self._git(worktree, "symbolic-ref", "HEAD").stdout.strip(), "refs/heads/task/PROT-NEW-001")
        self.assertEqual(self._git(worktree, "status", "--porcelain").stdout, "")
        self.assertFalse((worktree / "guarded").exists())

    def test_symlink_ancestor_refuses_before_any_registration_or_materialization(self) -> None:
        escape = self._symlink_ancestor_commit()
        worktree = self.root / "wt-escape"

        ok, error = supervisor._create_worker_worktree(
            self.repo, worktree, "task/PROT-ESC-001", escape, protected_paths=PROTECTED
        )

        self.assertFalse(ok)
        self.assertIn("ancestor_escape", error or "")
        self.assertFalse(worktree.exists())
        self.assertNotIn(str(worktree), self._git(self.repo, "worktree", "list").stdout)

    def test_gitlink_protected_entry_refuses(self) -> None:
        ok, error = supervisor._create_worker_worktree(
            self.repo, self.root / "wt-gitlink", "task/PROT-GL-001", self._gitlink_protected_commit(),
            protected_paths=PROTECTED,
        )
        self.assertFalse(ok)
        self.assertIn("protected_entry_escape", error or "")

    def test_unsafe_checkout_hook_refuses_protected_creation_only(self) -> None:
        hooks = self.root / "hooks"
        hooks.mkdir()
        hook = hooks / "post-checkout"
        hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        hook.chmod(0o755)
        self._git(self.repo, "config", "core.hooksPath", str(hooks))

        ok, error = supervisor._create_worker_worktree(
            self.repo, self.root / "wt-hook", "task/PROT-HOOK-001", self.base, protected_paths=PROTECTED
        )
        self.assertFalse(ok)
        self.assertIn("post-checkout", error or "")
        ok, error = supervisor._create_worker_worktree(
            self.repo, self.root / "wt-plain", "task/PLAIN-HOOK-001", self.base
        )
        self.assertTrue(ok, error)

    def test_reused_clean_branch_fast_forwards_to_validated_base(self) -> None:
        worktree = self.root / "wt-ff"
        self._git(self.repo, "worktree", "add", "-b", "task/PROT-FF-001", str(worktree), self.base)
        advanced = self._commit_on_dev("two.txt", "two\n")

        ok, status = supervisor._refresh_reused_worker_worktree(
            self.repo, worktree, advanced, "task/PROT-FF-001", protected_paths=PROTECTED
        )

        self.assertTrue(ok, status)
        self.assertEqual(status, f"ff_to_{advanced[:12]}")
        self.assertEqual(self._rev(worktree, "HEAD"), advanced)

    def test_reuse_refuses_a_forbidden_ff_target_without_touching_the_checkout(self) -> None:
        worktree = self.root / "wt-ff-escape"
        self._git(self.repo, "worktree", "add", "-b", "task/PROT-FF-002", str(worktree), self.base)
        escape = self._symlink_ancestor_commit()

        ok, status = supervisor._refresh_reused_worker_worktree(
            self.repo, worktree, escape, "task/PROT-FF-002", protected_paths=PROTECTED
        )

        self.assertFalse(ok)
        self.assertIn("ancestor_escape", status)
        self.assertEqual(self._rev(worktree, "HEAD"), self.base)
        self.assertFalse((worktree / "guarded").exists())

    def test_review_pin_moves_forward_and_backward_to_exact_head(self) -> None:
        worktree = self.root / "wt-review"
        self._git(self.repo, "worktree", "add", "-b", "task/PROT-REV-001", str(worktree), self.base)
        (worktree / "review.txt").write_text("submitted\n", encoding="utf-8")
        self._git(worktree, "add", "review.txt")
        self._git(worktree, "commit", "-m", "submitted head")
        submitted = self._rev(worktree, "HEAD")
        self._git(worktree, "reset", "--hard", self.base)

        ok, status = supervisor._refresh_reused_worker_worktree(
            self.repo, worktree, self.base, "task/PROT-REV-001", required_head=submitted, protected_paths=PROTECTED
        )
        self.assertTrue(ok, status)
        self.assertEqual(self._rev(worktree, "HEAD"), submitted)

        (worktree / "later.txt").write_text("later\n", encoding="utf-8")
        self._git(worktree, "add", "later.txt")
        self._git(worktree, "commit", "-m", "later work")
        ok, status = supervisor._refresh_reused_worker_worktree(
            self.repo, worktree, self.base, "task/PROT-REV-001", required_head=submitted, protected_paths=PROTECTED
        )
        self.assertTrue(ok, status)
        self.assertEqual(self._rev(worktree, "HEAD"), submitted)
        self.assertNotEqual(self._rev(self.repo, "refs/heads/task/PROT-REV-001"), submitted)

    def test_backward_pin_keeps_unreferenced_detached_work(self) -> None:
        worktree = self.root / "wt-unref"
        self._git(self.repo, "worktree", "add", "--detach", str(worktree), self.base)
        (worktree / "orphan.txt").write_text("unreferenced\n", encoding="utf-8")
        self._git(worktree, "add", "orphan.txt")
        self._git(worktree, "commit", "-m", "unreferenced work")
        orphan = self._rev(worktree, "HEAD")

        ok, status = supervisor._refresh_reused_worker_worktree(
            self.repo, worktree, self.base, "task/PROT-UNREF-001", required_head=self.base, protected_paths=PROTECTED
        )

        self.assertFalse(ok)
        self.assertIn("unpreserved detached work", status)
        self.assertEqual(self._rev(worktree, "HEAD"), orphan)

    def test_detached_owner_reattaches_on_the_validated_sha(self) -> None:
        self._git(self.repo, "branch", "task/PROT-ATT-001", self.base)
        worktree = self.root / "wt-attach"
        self._git(self.repo, "worktree", "add", "--detach", str(worktree), self.base)
        ahead = self._commit_on_dev("ahead.txt", "ahead\n")
        self._git(self.repo, "branch", "-f", "task/PROT-ATT-001", ahead)

        ok, status = supervisor._refresh_reused_worker_worktree(
            self.repo, worktree, ahead, "task/PROT-ATT-001", protected_paths=PROTECTED
        )

        self.assertTrue(ok, status)
        self.assertEqual(self._git(worktree, "symbolic-ref", "--short", "HEAD").stdout.strip(), "task/PROT-ATT-001")
        self.assertEqual(self._rev(worktree, "HEAD"), ahead)

    def test_refresh_and_quarantine_bind_repository_identity_by_common_dir(self) -> None:
        """Refresh and quarantine share the common-dir identity rule.

        A separate clone holding the same HEAD on the same named branch is a
        different repository; both entries refuse it before any status,
        checkout or backup, while a registered worktree still passes.
        """
        branch = "task/PROT-IDENTITY-001"
        registered = self.root / "wt-registered"
        self._git(self.repo, "worktree", "add", "-b", branch, str(registered), self.base)
        foreign = self.root / "foreign-clone"
        self._git(self.root, "clone", "-q", "--no-local", str(self.repo), str(foreign))
        self._git(foreign, "switch", "-q", "-c", branch, self.base)
        self.assertEqual(self._rev(foreign, "HEAD"), self._rev(registered, "HEAD"))
        for checkout in (registered, foreign):
            (checkout / "owner-wip.txt").write_text("keep me\n", encoding="utf-8")
        status_file = self.root / "fleet" / "ai-status.json"
        status_file.parent.mkdir()
        config = {"paths": {
            "status_file": str(status_file),
            "activity_log": str(self.root / "fleet" / "activity.jsonl"),
            "state_file": str(self.root / "fleet" / "state.json"),
        }}
        backups = status_file.parent / ".orchestrator" / "worktree-dirt-backups"

        ok, status = supervisor._refresh_reused_worker_worktree(
            self.repo, foreign, self.base, branch, protected_paths=PROTECTED
        )
        self.assertEqual((ok, status), (False, "wrong_worktree: path is not the expected repository worktree"))
        outcome = worker_workspace._quarantine_and_preserve_dirty_worktree(
            config, {"workers": {}}, foreign, "PROT-IDENTITY-001", expected_branch=branch,
            owning_repo_root=self.repo, protected_paths=PROTECTED,
        )
        self.assertFalse(outcome)
        self.assertEqual(outcome.reason, "worktree_belongs_to_another_repository")
        self.assertFalse(backups.exists())
        self.assertEqual((foreign / "owner-wip.txt").read_text(encoding="utf-8"), "keep me\n")
        self.assertEqual(self._rev(foreign, "HEAD"), self.base)

        # A subdirectory of the registered worktree is not its top level.
        (registered / "sub").mkdir()
        ok, status = supervisor._refresh_reused_worker_worktree(
            self.repo, registered / "sub", self.base, branch, protected_paths=PROTECTED
        )
        self.assertEqual((ok, status), (False, "wrong_worktree: path is not the expected repository worktree"))

        # The registered worktree of the same repository passes identity in both.
        ok, status = supervisor._refresh_reused_worker_worktree(
            self.repo, registered, self.base, branch, protected_paths=PROTECTED
        )
        self.assertFalse(ok)
        self.assertIn("owner-wip.txt", status)
        outcome = worker_workspace._quarantine_and_preserve_dirty_worktree(
            config, {"workers": {}}, registered, "PROT-IDENTITY-001", expected_branch=branch,
            owning_repo_root=self.repo, protected_paths=PROTECTED,
        )
        self.assertTrue(outcome, getattr(outcome, "reason", ""))
        self.assertEqual(len(list(backups.glob("prot-identity-001-*"))), 1)

        # Unanswerable identity metadata refuses rather than passing.
        with mock.patch.object(worker_workspace, "shares_git_common_dir", return_value=False):
            ok, status = supervisor._refresh_reused_worker_worktree(
                self.repo, registered, self.base, branch, protected_paths=PROTECTED
            )
            outcome = worker_workspace._quarantine_and_preserve_dirty_worktree(
                config, {"workers": {}}, registered, "PROT-IDENTITY-001", expected_branch=branch,
                owning_repo_root=self.repo, protected_paths=PROTECTED,
            )
        self.assertEqual(status, "wrong_worktree: path is not the expected repository worktree")
        self.assertEqual(outcome.reason, "worktree_belongs_to_another_repository")

    def test_symbolic_ref_drift_after_precheck_refuses_before_mutation(self) -> None:
        worktree = self.root / "wt-drift"
        self._git(self.repo, "worktree", "add", "-b", "task/PROT-DRIFT-001", str(worktree), self.base)
        advanced = self._commit_on_dev("drift.txt", "drift\n")
        real_output = supervisor._git_output
        seen = {"count": 0}

        def drifting_output(cwd, *args):
            if args == ("symbolic-ref", "--quiet", "HEAD"):
                seen["count"] += 1
                if seen["count"] > 1:
                    return 0, "refs/heads/someone-else"
            return real_output(cwd, *args)

        with mock.patch.object(supervisor, "_git_output", side_effect=drifting_output):
            ok, status = supervisor._refresh_reused_worker_worktree(
                self.repo, worktree, advanced, "task/PROT-DRIFT-001", protected_paths=PROTECTED
            )

        self.assertFalse(ok)
        self.assertEqual(status, "head_drift_after_precheck")
        self.assertEqual(self._rev(worktree, "HEAD"), self.base)

    def test_dirty_protected_task_worktree_is_retained(self) -> None:
        worktree = self.root / "wt-dirty"
        self._git(self.repo, "worktree", "add", "-b", "task/PROT-DIRTY-001", str(worktree), self.base)
        (worktree / "owner-wip.txt").write_text("keep me\n", encoding="utf-8")
        advanced = self._commit_on_dev("three.txt", "three\n")

        ok, status = supervisor._refresh_reused_worker_worktree(
            self.repo, worktree, advanced, "task/PROT-DIRTY-001", protected_paths=PROTECTED
        )

        self.assertFalse(ok)
        self.assertIn("owner-wip.txt", status)
        self.assertEqual((worktree / "owner-wip.txt").read_text(encoding="utf-8"), "keep me\n")
        self.assertEqual(self._rev(worktree, "HEAD"), self.base)

    def _prepare(self, task_record: dict, snapshot: dict) -> tuple[bool, str | None, supervisor.DeliveryRequest, dict]:
        status_file = self.root / "ai-status.json"
        status_file.write_text(json.dumps({"tasks": [task_record]}), encoding="utf-8")
        config = {
            "paths": {"status_file": str(status_file), "activity_log": str(self.root / "activity.jsonl")},
            "branch_workflow": {"task_branch_prefix": "task/", "dev_branch": "dev"},
            "coordination": {
                "repositories": {"pantheon": {"repo": None, "local_path": str(self.repo), "default_branch": "dev"}}
            },
            "worker_worktrees": {"root": str(self.root / "worktrees")},
        }
        request = supervisor.DeliveryRequest(
            agent_id="claude",
            provider="claude",
            delivery_mode="claude",
            message="wake",
            task_id=task_record["id"],
            reason="owned_in_progress_dispatch",
            metadata={"task": snapshot},
        )
        state: dict = {}
        base = worker_workspace.WorkerBaseResolution(
            repository_id="pantheon", default_branch="dev", sha=self.base, remote_ref="refs/remotes/origin/dev"
        )
        with (
            mock.patch.object(supervisor, "materialize_worker_context_files", return_value=[]),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor, "resolve_worker_base", return_value=(base, None)),
        ):
            ok, message = supervisor.prepare_worker_workspace(
                config, state, request, queue_event_id="event", target_agent="Claude", base_cache={}
            )
        return ok, message, request, state

    def test_prepare_carries_only_canonical_protection_into_request_and_lease(self) -> None:
        task = {"id": "PROT-PREP-001", "protected_paths": PROTECTED}
        ok, message, request, state = self._prepare(task, {"id": "PROT-PREP-001"})
        self.assertTrue(ok, message)
        self.assertEqual(request.metadata["protected_paths"], PROTECTED)
        self.assertEqual(state["worker_worktrees"]["leases"]["PROT-PREP-001"]["protected_paths"], PROTECTED)

    def test_snapshot_protection_without_canonical_authority_refuses(self) -> None:
        ok, message, request, _state = self._prepare(
            {"id": "PROT-PREP-002"}, {"id": "PROT-PREP-002", "protected_paths": PROTECTED}
        )
        self.assertFalse(ok)
        self.assertIn("canonical task record does not", message or "")
        self.assertNotIn("workspace_path", request.metadata)


    def test_prepare_records_the_exact_checkout_head_in_request_and_lease(self) -> None:
        task = {"id": "PROT-LAUNCH-001"}
        ok, message, request, state = self._prepare(task, {"id": "PROT-LAUNCH-001"})
        self.assertTrue(ok, message)
        self.assertEqual(request.metadata["workspace_launch_head"], self.base)
        self.assertEqual(state["worker_worktrees"]["leases"]["PROT-LAUNCH-001"]["workspace_launch_head"], self.base)
        self.assertEqual(
            supervisor.request_snapshot(request)["metadata"]["workspace_launch_head"], self.base,
            "the worker record carries it through the existing snapshot",
        )

        # A reused checkout holding an old local anchor is recorded as it is, ahead of base.
        worktree = Path(request.metadata["workspace_path"])
        self._git(worktree, "config", "user.name", "Test")
        self._git(worktree, "config", "user.email", "test@example.invalid")
        (worktree / "anchor.txt").write_text("old anchor\n", encoding="utf-8")
        self._git(worktree, "add", "anchor.txt")
        self._git(worktree, "commit", "-m", "old anchor")
        anchor = self._rev(worktree, "HEAD")

        ok, message, request, state = self._prepare(task, {"id": "PROT-LAUNCH-001"})
        self.assertTrue(ok, message)
        self.assertEqual(request.metadata["workspace_launch_head"], anchor)
        self.assertNotEqual(anchor, request.metadata["base_sha"])

    def _sidecar(self, **overrides) -> dict:
        record = {
            "id": "SC-001",
            "task_class": "sidecar",
            "auto_created_by": "capacity-controller",
            "helper_parent": "PARENT-001",
            "owner": "Claude",
            "protected_paths": PROTECTED,
        }
        record.update(overrides)
        return record

    def _prepare_sidecar(
        self, sidecar: dict, parent: dict | None, repositories: dict | None = None
    ) -> tuple[bool, str | None]:
        status_file = self.root / "sidecar-status.json"
        board = [sidecar, *([parent] if parent else [])]
        status_file.write_text(json.dumps({"tasks": board}), encoding="utf-8")
        config = self._sidecar_config(repositories)
        request = supervisor.DeliveryRequest(
            agent_id="claude", provider="claude", delivery_mode="claude", message="wake",
            task_id=sidecar["id"], reason="owned_ready_dispatch", metadata={"task": {"id": sidecar["id"]}},
        )
        base = worker_workspace.WorkerBaseResolution(
            repository_id="pantheon", default_branch="dev", sha=self.base, remote_ref="refs/remotes/origin/dev"
        )
        with (
            mock.patch.object(supervisor, "materialize_worker_context_files", return_value=[]),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor, "resolve_worker_base", return_value=(base, None)) as base_resolver,
        ):
            result = supervisor.prepare_worker_workspace(
                config, {}, request, queue_event_id="event", target_agent="Claude", base_cache={}
            )
        self.prepared_request, self.base_resolver = request, base_resolver
        return result

    def _sidecar_config(self, repositories: dict | None = None) -> dict:
        return {
            "paths": {"status_file": str(self.root / "sidecar-status.json"), "activity_log": str(self.root / "activity.jsonl")},
            "branch_workflow": {"task_branch_prefix": "task/", "dev_branch": "dev"},
            "coordination": {
                "repositories": {
                    "pantheon": {"repo": None, "local_path": str(self.repo), "default_branch": "dev"},
                    **(repositories or {}),
                }
            },
            "worker_worktrees": {"root": str(self.root / "worktrees")},
            "agents": {"claude": {"provider": "claude"}, **{f"slot-{index}": {"slot_id": f"slot-{index}"} for index in range(8)}},
            "capacity_controller": {
                "coordination_reserved_slots": 1,
                "sidecars": {"max_new_per_wave": 1, "max_active": 4, "max_capacity_ratio": 0.5, "ttl_seconds": 7200},
            },
        }

    def test_capacity_sidecar_prepares_only_under_its_live_parent_authority(self) -> None:
        parent = {"id": "PARENT-001", "owner": "Claude", "protected_paths": PROTECTED}
        for name, sidecar, board_parent, expected in (
            ("parent unknown", self._sidecar(), None, "no canonical or archived record"),
            ("child dropped protection", self._sidecar(protected_paths=[]), parent, "does not carry parent protected_paths"),
            ("child owner moved", self._sidecar(owner="Antigravity3"), parent, "not its parent's selected owner"),
            ("parent policy invalid", self._sidecar(), {**parent, "protected_paths": "guarded/zone"}, "protection is invalid"),
            ("parent frozen later", self._sidecar(), {**parent, "frozen_evidence_base_sha": "a" * 40}, "frozen evidence base"),
            ("parent manual gate later", self._sidecar(), {**parent, "status": "blocked", "next": "Waiting for manual approval"}, "human or manual gate"),
            ("parent owner unregistered", self._sidecar(owner="Ghost"), {**parent, "owner": "Ghost"}, "no registered automatic owner"),
            ("parent gate status later", self._sidecar(), {**parent, "gate_status": "pending_human_signoff"}, "human gate"),
            ("parent gate class later", self._sidecar(), {**parent, "task_class": "human_gate"}, "human gate"),
            ("parent human roles later", self._sidecar(), {**parent, "human_required_roles": ["Human/Ops"]}, "human gate"),
            ("parent waits for human later", self._sidecar(), {**parent, "waiting_for": "Human/Ops"}, "human gate"),
            ("parent approval required later", self._sidecar(), {**parent, "requires_human_approval": True}, "human gate"),
            ("parent non-dispatchable later", self._sidecar(), {**parent, "non_dispatchable": True}, "non-dispatchable"),
        ):
            with self.subTest(name):
                ok, message = self._prepare_sidecar(sidecar, board_parent)
                self.assertFalse(ok)
                self.assertIn(expected, message or "")
                self.assertFalse((self.root / "worktrees" / "pantheon" / "sc-001").exists())

        ok, message = self._prepare_sidecar(self._sidecar(), parent)
        self.assertTrue(ok, message)
        ordinary_blocked = {**parent, "status": "blocked", "blocked_reason": "upstream API defect", "waiting_for": "Codex"}
        ok, message = self._prepare_sidecar(self._sidecar(), ordinary_blocked)
        self.assertTrue(ok, message)

    def _side_checkout(self) -> dict:
        side = self.root / "side"
        self._git(self.root, "clone", "--quiet", str(self.repo), str(side))
        self._git(side, "remote", "set-url", "origin", "https://github.com/org/side-repo.git")
        return {
            "side_repo": {
                "repo": "org/side-repo",
                "local_path": str(side),
                "default_branch": "trunk",
                "artifact_prefixes": ["side-repo/"],
            },
            "second_repo": {"repo": None, "local_path": str(self.root), "artifact_prefixes": ["second-repo/"]},
            "absent_repo": {"repo": None, "local_path": str(self.root / "absent")},
            # Another id of the one checkout `pantheon` names.
            "odayplus": {"repo": None, "local_path": str(self.repo), "default_branch": "dev"},
        }

    def test_capacity_sidecar_prepares_only_in_its_live_parent_source(self) -> None:
        repositories = self._side_checkout()
        parent = {"id": "PARENT-001", "owner": "Claude", "protected_paths": PROTECTED}
        for name, sidecar, board_parent, expected in (
            ("legacy child, parent inferred elsewhere", self._sidecar(), {**parent, "artifacts": ["side-repo/diag.md"]}, "current source"),
            ("child moved", self._sidecar(repository="side_repo"), parent, "current source"),
            ("parent moved", self._sidecar(repository="pantheon"), {**parent, "repository": "side_repo"}, "current source"),
            ("child names the unknown", self._sidecar(repository="org/unregistered"), parent, "current source"),
            ("child checkout gone", self._sidecar(repository="absent_repo"), parent, "current source"),
            ("parent names the unknown", self._sidecar(), {**parent, "repository": "org/unregistered"}, "source is unresolved"),
            ("parent checkout gone", self._sidecar(), {**parent, "repository": "absent_repo"}, "source is unresolved"),
            (
                "parent ambiguous",
                self._sidecar(),
                {**parent, "artifacts": ["side-repo/a.md", "second-repo/b.md"]},
                "source is unresolved",
            ),
        ):
            with self.subTest(name):
                ok, message = self._prepare_sidecar(sidecar, board_parent, repositories)
                self.assertFalse(ok)
                self.assertIn(expected, message or "")
                self.assertFalse((self.root / "worktrees").exists(), "refused before anything is materialized")

        for name, sidecar, board_parent, namespace in (
            ("one source by another id", self._sidecar(id="SC-ALIAS"), {**parent, "repository": "odayplus"}, "pantheon"),
            ("inherited elsewhere", self._sidecar(id="SC-SIDE", repository="side_repo"), {**parent, "artifacts": ["side-repo/diag.md"]}, "side-repo"),
        ):
            with self.subTest(name):
                ok, message = self._prepare_sidecar(sidecar, board_parent, repositories)
                self.assertTrue(ok, message)
                self.assertTrue((self.root / "worktrees" / namespace / sidecar["id"].lower()).is_dir())

    def test_artifact_inferred_parent_prepares_its_real_child_in_the_parents_checkout(self) -> None:
        with_slug = self._side_checkout()
        without_slug = {**with_slug, "side_repo": {**with_slug["side_repo"], "repo": None}}
        wave = {
            "capacity_controller": {
                "chair_decision": {"valid_until": "2999-01-01T00:00:00Z", "sidecar_wave": {"approved": True}}
            }
        }
        for parent_id, repositories, declared in (
            ("PARENT-001", with_slug, "org/side-repo"),
            ("PARENT-002", without_slug, "side_repo"),
        ):
            with self.subTest(declared):
                parent = {
                    "id": parent_id,
                    "status": "blocked",
                    "owner": "Claude",
                    "reviewer": "Codex",
                    "artifacts": ["side-repo/diag.md"],
                    "protected_paths": PROTECTED,
                }
                [child] = capacity_controller.sidecar_candidates(
                    self._sidecar_config(repositories), wave, [parent], runnable_tasks=set()
                )
                self.assertEqual(child["repository"], declared)

                ok, message = self._prepare_sidecar(child, parent, repositories)

                self.assertTrue(ok, message)
                metadata = self.prepared_request.metadata
                self.assertEqual(metadata["repository_id"], "side_repo")
                self.assertEqual(metadata["protected_paths"], PROTECTED)
                self.assertTrue(Path(metadata["workspace_path"]).is_relative_to(self.root / "worktrees" / "side-repo"))
                # The source's own configured branch, not the parent's or the fleet's.
                self.assertEqual(self.base_resolver.call_args.kwargs["default_branch"], "trunk")
                self.assertEqual(self.base_resolver.call_args.args[0], self.root / "side")

    def test_a_path_only_the_child_protects_is_not_opened_for_its_parent(self) -> None:
        policy = self.repo / "docs" / "frozen" / "policy.cfg"
        policy.parent.mkdir(parents=True)
        policy.write_text("[advice]\n\tdetachedHead = false\n", encoding="utf-8")
        with (self.repo / ".git" / "config").open("a", encoding="utf-8") as config:
            config.write(f"[include]\n\tpath = {policy}\n")
        parent = {"id": "PARENT-001", "owner": "Claude", "protected_paths": PROTECTED}
        watch = CrossRepoSparseDisabledRecoveryTests._watch_kernel_file_opens
        with watch(self, [policy]) as events:
            ok, message = self._prepare_sidecar(self._sidecar(protected_paths=[*PROTECTED, "docs/frozen"]), parent)
        self.assertFalse(ok)
        self.assertIn("source is unresolved: registration_unproven: ", message or "")
        self.assertEqual(events, [])
        self.assertFalse((self.root / "worktrees").exists(), "refused before anything is materialized")
        with self.subTest("control: neither protects it"):
            with watch(self, [policy]) as events:
                ok, message = self._prepare_sidecar(self._sidecar(id="SC-PLAIN"), parent)
            self.assertTrue(ok, message)
            self.assertTrue(events)

    def test_archived_parent_remains_the_sidecar_authority(self) -> None:
        archived = {"id": "PARENT-001", "owner": "Claude", "protected_paths": PROTECTED}
        with mock.patch.object(supervisor, "load_archived_task", return_value=archived):
            ok, message = self._prepare_sidecar(self._sidecar(), None)
            self.assertTrue(ok, message)
            ok, message = self._prepare_sidecar(self._sidecar(id="SC-002", protected_paths=[]), None)
            self.assertFalse(ok)
            self.assertIn("does not carry parent protected_paths", message or "")

    def test_ordinary_sidecar_without_controller_provenance_is_not_gated(self) -> None:
        ok, message = self._prepare_sidecar(
            {"id": "SC-OWN-001", "task_class": "sidecar", "owner": "Claude", "helper_parent": "GONE"}, None
        )
        self.assertTrue(ok, message)


class ProtectedContextSeedingTests(unittest.TestCase):
    def test_protected_or_aliased_context_is_refused_before_hash_or_copy(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            status_root = root / "status"
            (status_root / "guarded" / "zone").mkdir(parents=True)
            (status_root / "guarded" / "zone" / "canary.md").write_text("synthetic\n", encoding="utf-8")
            (status_root / "docs").mkdir()
            (status_root / "docs" / "alias").symlink_to(status_root / "guarded" / "zone", target_is_directory=True)
            (status_root / "docs" / "plain.md").write_text("plain\n", encoding="utf-8")
            (status_root / "ai-status.json").write_text(json.dumps({"tasks": [{"id": "SEED-1"}]}), encoding="utf-8")
            workspace = root / "workspace"
            workspace.mkdir()
            subprocess.run(["git", "init", "--quiet"], cwd=workspace, check=True)
            config = {"paths": {"status_file": str(status_root / "ai-status.json")}}
            for context in ("guarded/zone/canary.md", "guarded", "docs/alias/canary.md", "docs"):
                request = supervisor.DeliveryRequest(
                    agent_id="claude",
                    provider="claude",
                    delivery_mode="claude",
                    message="wake",
                    task_id="SEED-1",
                    context_files=[context],
                    metadata={"protected_paths": ["guarded/zone"]},
                )
                with (
                    self.subTest(context=context),
                    mock.patch.object(supervisor, "_file_or_dir_hash") as hashed,
                    mock.patch.object(supervisor, "_atomic_copy_context_file") as copied,
                    self.assertRaisesRegex(ValueError, "protected path"),
                ):
                    supervisor.materialize_worker_context_files(config, request, workspace)
                hashed.assert_not_called()
                copied.assert_not_called()
            self.assertFalse((workspace / "guarded").exists())
            self.assertFalse((workspace / "docs").exists())

    def test_body_domain_context_is_refused_for_an_unprotected_task(self) -> None:
        with tempfile.TemporaryDirectory() as raw, \
             mock.patch.object(worktree_cleanliness, "PROTECTED_BODY_PREFIXES", ("vault/copies",)):
            root = Path(raw)
            status_root = root / "status"
            (status_root / "archive" / "vault" / "copies").mkdir(parents=True)
            (status_root / "archive" / "vault" / "copies" / "copy.txt").write_text("synthetic\n", encoding="utf-8")
            (status_root / "archive" / "plain.md").write_text("plain\n", encoding="utf-8")
            (status_root / "ai-status.json").write_text(json.dumps({"tasks": [{"id": "SEED-2"}]}), encoding="utf-8")
            workspace = root / "workspace"
            workspace.mkdir()
            subprocess.run(["git", "init", "--quiet"], cwd=workspace, check=True)
            config = {"paths": {"status_file": str(status_root / "ai-status.json")}}
            for context in ("archive/vault/copies/copy.txt", "archive"):
                request = supervisor.DeliveryRequest(
                    agent_id="claude",
                    provider="claude",
                    delivery_mode="claude",
                    message="wake",
                    task_id="SEED-2",
                    context_files=[context],
                    metadata={},
                )
                with (
                    self.subTest(context=context),
                    mock.patch.object(supervisor, "_file_or_dir_hash") as hashed,
                    mock.patch.object(supervisor, "_atomic_copy_context_file") as copied,
                    self.assertRaisesRegex(ValueError, "protected body domain"),
                ):
                    supervisor.materialize_worker_context_files(config, request, workspace)
                hashed.assert_not_called()
                copied.assert_not_called()
            self.assertFalse((workspace / "archive").exists())

    def test_ancestor_alias_into_body_domain_is_refused_for_an_unprotected_task(self) -> None:
        # The alias target alone ("vault", "archive") lies outside the domain;
        # the resolved context path does not. Generic empty files only.
        with tempfile.TemporaryDirectory() as raw, \
             mock.patch.object(worktree_cleanliness, "PROTECTED_BODY_PREFIXES", ("vault/copies",)):
            root = Path(raw)
            status_root = root / "status"
            (status_root / "vault" / "copies").mkdir(parents=True)
            (status_root / "vault" / "copies" / "copy.txt").touch()
            (status_root / "docs").mkdir()
            (status_root / "docs" / "plain.md").touch()
            (status_root / "docs" / "alias").symlink_to("../vault", target_is_directory=True)
            (status_root / "docs" / "top").symlink_to("..", target_is_directory=True)
            (status_root / "ai-status.json").write_text(json.dumps({"tasks": [{"id": "SEED-3"}]}), encoding="utf-8")
            workspace = root / "workspace"
            workspace.mkdir()
            subprocess.run(["git", "init", "--quiet"], cwd=workspace, check=True)
            config = {"paths": {"status_file": str(status_root / "ai-status.json")}}

            def request(context: str) -> supervisor.DeliveryRequest:
                return supervisor.DeliveryRequest(
                    agent_id="claude",
                    provider="claude",
                    delivery_mode="claude",
                    message="wake",
                    task_id="SEED-3",
                    context_files=[context],
                    metadata={"protected_paths": []},
                )

            for context in ("docs/alias/copies/copy.txt", "docs/top/vault/copies/copy.txt", "docs/alias", "docs/top"):
                with (
                    self.subTest(context=context),
                    mock.patch.object(supervisor, "_file_or_dir_hash") as hashed,
                    mock.patch.object(supervisor, "_atomic_copy_context_file") as copied,
                    self.assertRaisesRegex(ValueError, "protected body domain"),
                ):
                    supervisor.materialize_worker_context_files(config, request(context), workspace)
                hashed.assert_not_called()
                copied.assert_not_called()
            self.assertFalse((workspace / "docs").exists())
            self.assertFalse((workspace / "vault").exists())

            with (
                mock.patch.object(supervisor, "_file_or_dir_hash", return_value="a" * 64),
                mock.patch.object(supervisor, "_atomic_copy_context_file") as copied,
            ):
                supervisor.materialize_worker_context_files(config, request("docs/plain.md"), workspace)
            copied.assert_called_once_with(status_root / "docs" / "plain.md", workspace / "docs" / "plain.md")

    def test_selected_task_brief_candidate_is_judged_before_it_is_read(self) -> None:
        """The compatibility candidate actually read, not only the requested brief path."""
        task_id = "SEED-BRIEF-4"
        requested = ".orchestrator/task-briefs/seed_brief_4.md"
        fallback = ".orchestrator/task-briefs/seed-brief-4.md"
        with tempfile.TemporaryDirectory() as raw, \
             mock.patch.object(worktree_cleanliness, "PROTECTED_BODY_PREFIXES", ("vault/copies",)):
            root = Path(raw)
            status_root = root / "status"
            (status_root / "vault" / "copies").mkdir(parents=True)
            (status_root / "vault" / "copies" / "empty.md").touch()
            briefs = status_root / ".orchestrator" / "task-briefs"
            briefs.mkdir(parents=True)
            (status_root / "ai-status.json").write_text(json.dumps({"tasks": [{"id": task_id}]}), encoding="utf-8")
            workspace = root / "workspace"
            workspace.mkdir()
            subprocess.run(["git", "init", "--quiet"], cwd=workspace, check=True)
            config = {"paths": {"status_file": str(status_root / "ai-status.json")}}
            request = supervisor.DeliveryRequest(
                agent_id="claude",
                provider="claude",
                delivery_mode="claude",
                message="wake",
                task_id=task_id,
                context_files=[requested],
                metadata={"protected_paths": []},
            )
            self.assertEqual(worker_workspace._task_brief_context_candidates(task_id, requested)[:2], [requested, fallback])
            denied = (status_root / "vault" / "copies" / "empty.md").resolve()
            reads: list[Path] = []
            real_read_text = Path.read_text

            def guarded_read_text(path: Path, *a, **kw):
                if Path(path).resolve() == denied:
                    reads.append(Path(path))
                    raise AssertionError(f"denied body read through {path}")
                return real_read_text(path, *a, **kw)

            # Requested path absent; the hyphen fallback is an alias into the domain.
            (briefs / "seed-brief-4.md").symlink_to("../../vault/copies/empty.md")
            with (
                mock.patch.object(Path, "read_text", autospec=True, side_effect=guarded_read_text),
                mock.patch.object(supervisor, "_file_or_dir_hash") as hashed,
                mock.patch.object(supervisor, "_atomic_copy_context_file") as copied,
                mock.patch.object(supervisor, "_generated_worker_task_brief") as generated,
                self.assertRaisesRegex(ValueError, "protected body domain"),
            ):
                supervisor.materialize_worker_context_files(config, request, workspace)
            self.assertEqual(reads, [])
            hashed.assert_not_called()
            copied.assert_not_called()
            generated.assert_not_called()
            self.assertFalse(os.path.lexists(workspace / requested))

            # Legitimate fallback: a fresh regular compatibility brief is still selected and copied.
            fresh = (
                "# Task Brief\n"
                f"- SHA256: {common.task_brief_canonical_hash({'id': task_id})}\n"
                "\n## Source Documents\n- none\n"
            )
            (briefs / "seed-brief-4.md").unlink()
            (briefs / "seed-brief-4.md").write_text(fresh, encoding="utf-8")
            with (
                mock.patch.object(Path, "read_text", autospec=True, side_effect=guarded_read_text),
                mock.patch.object(supervisor, "_file_or_dir_hash", return_value="a" * 64),
                mock.patch.object(supervisor, "_atomic_copy_context_file") as copied,
            ):
                self.assertEqual(supervisor.materialize_worker_context_files(config, request, workspace), [requested])
            copied.assert_called_once_with(briefs / "seed-brief-4.md", workspace / requested)

            # Generation: with no candidate on disk the brief is generated and written back.
            (briefs / "seed-brief-4.md").unlink()
            with (
                mock.patch.object(Path, "read_text", autospec=True, side_effect=guarded_read_text),
                mock.patch.object(supervisor, "_generated_worker_task_brief", return_value="# Generated\n"),
                mock.patch.object(supervisor, "_atomic_copy_context_file") as copied,
            ):
                self.assertEqual(supervisor.materialize_worker_context_files(config, request, workspace), [requested])
            copied.assert_not_called()
            self.assertEqual((workspace / requested).read_text(encoding="utf-8"), "# Generated\n")
            self.assertEqual((status_root / requested).read_text(encoding="utf-8"), "# Generated\n")
            self.assertEqual(reads, [])

            # Direct control: the requested brief itself aliased into the domain is
            # refused before any read, generation or canonical write-back.
            (status_root / requested).unlink()
            (workspace / requested).unlink()
            (briefs / "seed_brief_4.md").symlink_to("../../vault/copies/empty.md")
            with (
                mock.patch.object(Path, "read_text", autospec=True, side_effect=guarded_read_text),
                mock.patch.object(supervisor, "_file_or_dir_hash") as hashed,
                mock.patch.object(supervisor, "_atomic_copy_context_file") as copied,
                mock.patch.object(supervisor, "_generated_worker_task_brief") as generated,
                self.assertRaisesRegex(ValueError, "protected body domain"),
            ):
                supervisor.materialize_worker_context_files(config, request, workspace)
            self.assertEqual(reads, [])
            hashed.assert_not_called()
            copied.assert_not_called()
            generated.assert_not_called()
            self.assertFalse(os.path.lexists(workspace / requested))

    def test_directory_child_metadata_uses_the_filesystem_spelling_that_is_copied(self) -> None:
        """A literal-backslash child name is judged as the entry rglob yields and the copy opens.

        Generic domain ``guarded/zone`` and empty files only; real hash/copy run
        behind interceptors that refuse the denied body before it is opened.
        """

        class DeniedSink(Exception):
            pass

        def run_case(
            name: str,
            *,
            source_child: str | None = None,
            source_alias: bool = False,
            workspace_child: str | None = None,
            workspace_dir_alias: str | None = None,
            requested: str = "docs/context",
            phase: str = "Unassigned",
        ) -> tuple[object, list[tuple[str, str]], Path, Path]:
            holder = tempfile.TemporaryDirectory(prefix=f"context-spelling-{name}-")
            self.addCleanup(holder.cleanup)
            root = Path(holder.name)
            status_root = root / "status"
            context = status_root / "docs" / "context"
            context.mkdir(parents=True)
            (status_root / "guarded" / "zone").mkdir(parents=True)
            (status_root / "guarded" / "zone" / "empty.md").touch()
            (context / "manifest.json").write_text("{}\n", encoding="utf-8")
            if source_child is not None:
                if source_alias:
                    (context / source_child).symlink_to("../../guarded/zone/empty.md")
                else:
                    (context / source_child).write_text("ordinary\n", encoding="utf-8")
            task = {"id": "SEED-SPELL-5", "phase": phase, "source_docs": ["docs/context"]}
            (status_root / "ai-status.json").write_text(json.dumps({"tasks": [task]}), encoding="utf-8")
            workspace = root / "workspace"
            workspace.mkdir()
            subprocess.run(["git", "init", "--quiet"], cwd=workspace, check=True)
            if workspace_child is not None or workspace_dir_alias is not None:
                (workspace / "guarded" / "zone").mkdir(parents=True)
                (workspace / "guarded" / "zone" / "empty.md").touch()
                (workspace / "docs" / "other").mkdir(parents=True)
                (workspace / "docs" / "context").mkdir()
                if workspace_child is not None:
                    (workspace / "docs" / "context" / workspace_child).symlink_to("../../guarded/zone/empty.md")
                if workspace_dir_alias is not None:
                    (workspace / "docs" / "context" / workspace_dir_alias).symlink_to(
                        "../other", target_is_directory=True
                    )
            denied = {
                (status_root / "guarded" / "zone" / "empty.md").resolve(),
                (workspace / "guarded" / "zone" / "empty.md").resolve(),
            }
            sinks: list[tuple[str, str]] = []
            real_copy = supervisor._atomic_copy_context_file
            real_hash = supervisor._file_or_dir_hash

            def copy(source: Path, destination: Path):
                if Path(source).resolve() in denied or Path(destination).resolve() in denied:
                    sinks.append(("copy", str(source)))
                    raise DeniedSink(str(source))
                return real_copy(source, destination)

            def hashed(path: Path):
                target = Path(path)
                walked = [target, *target.rglob("*")] if target.is_dir() else [target]
                if any(item.resolve() in denied for item in walked):
                    sinks.append(("hash", str(path)))
                    raise DeniedSink(str(path))
                return real_hash(path)

            request = supervisor.DeliveryRequest(
                agent_id="claude",
                provider="claude",
                delivery_mode="claude",
                message="wake",
                task_id=task["id"],
                context_files=[requested],
                metadata={"protected_paths": []},
            )
            config = {"paths": {"status_file": str(status_root / "ai-status.json")}}
            with (
                mock.patch.object(worktree_cleanliness, "PROTECTED_BODY_PREFIXES", ("guarded/zone",)),
                mock.patch.object(supervisor, "_atomic_copy_context_file", side_effect=copy),
                mock.patch.object(supervisor, "_file_or_dir_hash", side_effect=hashed),
            ):
                try:
                    outcome: object = supervisor.materialize_worker_context_files(config, request, workspace)
                except (ValueError, DeniedSink) as error:
                    outcome = error
            return outcome, sinks, status_root, workspace

        # Source child spelled with a literal backslash, aliasing the domain.
        for child in ("alias\\leaf.md", "alias.md"):
            with self.subTest(source_alias=child):
                outcome, sinks, _, workspace = run_case("source", source_child=child, source_alias=True)
                self.assertIsInstance(outcome, ValueError)
                self.assertIn("symlink alias into the protected body domain", str(outcome))
                self.assertEqual(sinks, [])
                self.assertFalse(os.path.lexists(workspace / "docs"))

        # Existing destination child spelled with a literal backslash, aliasing
        # the domain: refused before the destination directory is hashed.
        outcome, sinks, _, _ = run_case("destination", source_child="plain.md", workspace_child="alias\\leaf.md")
        self.assertIsInstance(outcome, ValueError)
        self.assertIn("symlink alias into the protected body domain", str(outcome))
        self.assertEqual(sinks, [])

        # Legitimate control: a logical Windows-style request still materializes
        # an ordinary directory child, also on the strict (mutating) path.
        for phase in ("Unassigned", "Build"):
            with self.subTest(phase=phase):
                outcome, sinks, _, workspace = run_case(
                    "positive", source_child="plain.md", requested="docs\\context", phase=phase
                )
                self.assertEqual(outcome, ["docs/context"])
                self.assertEqual(sinks, [])
                self.assertEqual(
                    (workspace / "docs" / "context" / "plain.md").read_text(encoding="utf-8"), "ordinary\n"
                )

        # The projected (slash-normalized) destination through an existing
        # workspace directory alias stays rejected by the destination validator.
        outcome, sinks, _, workspace = run_case(
            "projected", source_child="alias\\leaf.md", workspace_dir_alias="alias", phase="Build"
        )
        self.assertIsInstance(outcome, ValueError)
        self.assertIn("is a symlink", str(outcome))
        self.assertEqual(sinks, [])
        self.assertFalse(os.path.lexists(workspace / "docs" / "other" / "leaf.md"))


class WorktreeAuthorityShapeTests(unittest.TestCase):
    def test_clone_fallback_and_reason_allowlist_are_absent(self) -> None:
        self.assertFalse(hasattr(supervisor, "_create_worker_worktree_fallback"))
        settings = supervisor.worker_worktree_settings({"worker_worktrees": {"root": "/tmp/leased"}})
        self.assertEqual(set(settings), {"root", "root_configured", "git_network_timeout_seconds"})

    def test_archive_script_requires_a_supervisor_lease(self) -> None:
        import auto_commit_archive

        # Refused before any process starts, so the result cannot depend on
        # whether gh is installed, signed in, or which PRs happen to be open.
        for workspace_path, task_id in ((None, None), (None, "OPS-X"), (Path("/nonexistent"), None)):
            with (
                self.subTest(workspace_path=workspace_path, task_id=task_id),
                mock.patch.object(subprocess, "run", side_effect=AssertionError("process started")),
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("process started")),
                mock.patch.object(auto_commit_archive.shutil, "copy2", side_effect=AssertionError("file written")),
            ):
                ok, message = auto_commit_archive.run_backfill_pr(
                    {"briefs": [".orchestrator/task-briefs/a.md"], "archives": [], "index_modified": False},
                    workspace_path=workspace_path,
                    task_id=task_id,
                )
                self.assertFalse(ok)
                self.assertIn("supervisor-leased", message)

    ARCHIVE_BRANCH = "task/OPS-ARCHIVE-AUTO-COMMIT-20261227T000010Z"

    def _archive_decisions(self, answer: object) -> tuple[str, str, dict, str]:
        """Feed one synthetic ``gh pr list`` answer to both archive entry points.

        ``answer`` is an exception to raise, a ``(returncode, stdout, stderr)``
        tuple, or PR rows that are cut at the requested ``--limit`` as gh does.
        The lease is always declined, and no file, process or remote is touched.
        """
        import auto_commit_archive as archive

        def query(cmd: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(cmd[:3], ["gh", "pr", "list"])
            self.assertEqual(cmd[cmd.index("--state") + 1], "open")
            self.assertNotIn("--search", cmd)
            self.assertGreater(options["timeout"], 0)
            if isinstance(answer, BaseException):
                raise answer
            if isinstance(answer, tuple):
                return subprocess.CompletedProcess(cmd, *answer)
            limit = int(cmd[cmd.index("--limit") + 1])
            return subprocess.CompletedProcess(cmd, 0, json.dumps(answer[:limit]), "")

        pending = {"briefs": [f"brief-{n}.md" for n in range(5)], "archives": [], "index_modified": False}
        config = {"paths": {"status_file": str(THIS_DIR.parent / "ai-status.json")}}
        state: dict = {}
        with (
            mock.patch.object(archive, "_run", side_effect=query),
            mock.patch.object(archive, "detect_pending", return_value=pending),
            mock.patch.object(archive.shutil, "copy2", side_effect=AssertionError("file written")),
            mock.patch.object(subprocess, "run", side_effect=AssertionError("process started")),
            mock.patch.object(supervisor, "prepare_worker_workspace", return_value=(False, "declined")) as lease,
        ):
            self.assertFalse(supervisor.maybe_auto_commit_archive(config, state))
            ok, message = archive.run_backfill_pr(pending, workspace_path=None, task_id=None, dry_run=True)
        bucket = state["auto_commit_archive"]
        if lease.called:
            scheduled = "proceed"
            # The branch really leased must be one the lookup recognises.
            self.assertTrue(archive._is_archive_branch(lease.call_args.args[2].metadata["task"]["branch"]))
        else:
            scheduled = {"existing archive PR": "skip", "archive PR lookup unknown": "unknown"}[bucket["last_result"]]
        if ok:
            direct = "skip" if message.startswith("skip: existing") else "proceed"
        else:
            direct = "unknown"
        return scheduled, direct, bucket, message

    def test_archive_entry_points_agree_on_open_archive_prs(self) -> None:
        def pr(branch: object, **fields: object) -> dict[str, object]:
            return {"number": 1, "headRefName": branch, "isCrossRepository": False, **fields}

        hit = pr(self.ARCHIVE_BRANCH)
        unrelated = pr(
            "task/ODP-SUPERVISOR-REVIEW-RECOVERY-261214", title=self.ARCHIVE_BRANCH, body=self.ARCHIVE_BRANCH
        )
        others = [pr(f"task/OTHER-{n}") for n in range(1000)]
        cases: list[tuple[str, object, str]] = [
            ("none open", [], "proceed"),
            ("only #1950, which mentions the archive id", [unrelated], "proceed"),
            ("archive", [hit], "skip"),
            ("mixed", [unrelated, hit], "skip"),
            ("no task/ prefix", [pr(self.ARCHIVE_BRANCH.removeprefix("task/"))], "proceed"),
            ("suffix", [pr(self.ARCHIVE_BRANCH + "-fix")], "proceed"),
            ("trailing newline", [pr(self.ARCHIVE_BRANCH + "\n")], "proceed"),
            ("outer prefix", [pr("feature/" + self.ARCHIVE_BRANCH)], "proceed"),
            ("lower case", [pr(self.ARCHIVE_BRANCH.lower())], "proceed"),
            ("wrong separator", [pr(self.ARCHIVE_BRANCH.replace("27T", "27-"))], "proceed"),
            ("no timestamp", [pr("task/OPS-ARCHIVE-AUTO-COMMIT")], "proceed"),
            ("impossible date", [pr(self.ARCHIVE_BRANCH.replace("1227", "0230"))], "proceed"),
            ("shortened time", [pr(self.ARCHIVE_BRANCH.replace("T000010Z", "T00010Z"))], "proceed"),
            ("same name in a fork", [pr(self.ARCHIVE_BRANCH, isCrossRepository=True)], "proceed"),
            ("31st result", [*others[:30], hit], "skip"),
            ("101st result", [*others[:100], hit], "skip"),
            ("999 others", others[:999], "proceed"),
            ("last of a full result", [*others[:999], hit], "skip"),
            ("full result without a hit", others, "unknown"),
            ("cut off before the hit", [*others, hit], "unknown"),
            ("gh missing", FileNotFoundError("gh"), "unknown"),
            ("gh not executable", PermissionError("gh"), "unknown"),
            ("timed out", subprocess.TimeoutExpired("gh", 30), "unknown"),
            ("signed out", (4, "", "To get started,\nplease run: gh auth login"), "unknown"),
            ("failed with an empty list", (1, "[]", ""), "unknown"),
            ("empty output", (0, "", ""), "unknown"),
            ("truncated", (0, "[", ""), "unknown"),
            ("object", (0, "{}", ""), "unknown"),
            ("null", (0, "null", ""), "unknown"),
            ("row is not an object", [None], "unknown"),
            ("row without a branch", [{"number": 1}], "unknown"),
            ("branch is not text", [pr(18)], "unknown"),
            ("blank branch", [pr(" ")], "unknown"),
            ("damaged row before a hit", [None, hit], "unknown"),
            ("damaged row after a hit", [hit, None], "unknown"),
            ("mixed fork and own archive", [pr(self.ARCHIVE_BRANCH, isCrossRepository=True), hit], "skip"),
        ]
        # Only a real boolean says where a PR comes from; anything else is unknown.
        no_origin = {"number": 1, "headRefName": self.ARCHIVE_BRANCH}
        for label, damaged in (
            ("missing", no_origin),
            *((repr(value), pr(self.ARCHIVE_BRANCH, isCrossRepository=value))
              for value in (None, "true", "false", "", 0, 1, [], {})),
        ):
            cases += [
                (f"origin {label}", [damaged], "unknown"),
                (f"origin {label}, before a hit", [damaged, hit], "unknown"),
                (f"origin {label}, after a hit", [hit, damaged], "unknown"),
                (f"origin {label}, among unrelated", [unrelated, damaged], "unknown"),
            ]
        cases.append(("unrelated branch without an origin", [{"number": 1, "headRefName": "task/OTHER"}], "unknown"))
        for label, answer, expected in cases:
            with self.subTest(label):
                scheduled, direct, bucket, message = self._archive_decisions(answer)
                self.assertEqual((scheduled, direct), (expected, expected))
                if expected == "unknown":
                    # Both name the same cause, on the single line the supervisor keeps.
                    reason = bucket["last_error"].partition(": ")[2]
                    self.assertTrue(reason.startswith("gh pr list "), reason)
                    self.assertEqual(message.partition(": ")[2], reason)
                    self.assertNotIn("\n", message)

    def test_archive_run_with_a_lease_asks_again_before_writing(self) -> None:
        import auto_commit_archive as archive

        hit = json.dumps([{"number": 1, "headRefName": self.ARCHIVE_BRANCH, "isCrossRepository": False}])
        with tempfile.TemporaryDirectory() as raw:
            root, workspace = Path(raw) / "root", Path(raw) / "workspace"
            root.mkdir()
            workspace.mkdir()
            (root / "brief.md").write_text("brief\n", encoding="utf-8")
            pending = {"briefs": ["brief.md"], "archives": [], "index_modified": False}
            for label, answer, expected_ok, expected_commands in (
                ("opened since the lease", (0, hit, ""), True, ["gh"]),
                ("unknown", (1, "", "HTTP 502"), False, ["gh"]),
                ("unknown origin", (0, hit.replace("false", "null"), ""), False, ["gh"]),
                ("none open", (0, "[]", ""), True, ["gh", "python3", "bash"]),
            ):
                commands: list[str] = []

                def run(
                    cmd: list[str],
                    commands: list[str] = commands,
                    answer: tuple[int, str, str] = answer,
                    **_options: object,
                ) -> subprocess.CompletedProcess[str]:
                    commands.append(cmd[0])
                    return subprocess.CompletedProcess(cmd, *(answer if cmd[0] == "gh" else (0, "", "")))

                with (
                    self.subTest(label),
                    mock.patch.object(archive, "ROOT", root),
                    mock.patch.object(archive, "_run", side_effect=run),
                ):
                    ok, message = archive.run_backfill_pr(
                        pending, workspace_path=workspace, task_id=f"OPS-TEST-{Path(raw).name}"
                    )
                    self.assertEqual((ok, commands), (expected_ok, expected_commands), message)
                    self.assertEqual((workspace / "brief.md").exists(), label == "none open")

    def test_config_migration_removes_only_retired_switches(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "config.json"
            path.write_text(
                '{"worker_worktrees":{"root":"/tmp/leased","enabled":true,'
                '"base_ref":"origin/dev","reuse_existing":false,'
                '"execution_reasons":["x"],"recover_clean_diverged_worktrees":true}}',
                encoding="utf-8",
            )
            config = migration.load_object(path)
            settings = config["worker_worktrees"]
            for key in migration.RETIRED_KEYS:
                settings.pop(key, None)
            migration.write_atomically(path, config)
            self.assertEqual(migration.load_object(path)["worker_worktrees"], {"root": "/tmp/leased"})


class SparseDriftRebuildTests(unittest.TestCase):
    """A checkout whose sparse patterns drifted is rebuilt only when nothing in it can be lost.

    Real Git in a temporary repository with an origin; the domain body is a
    synthetic file under the real ``tests/sources`` prefix.
    """

    TASK = "DRIFT-001"
    BRANCH = "task/DRIFT-001"
    BODY = "tests/sources/synthetic_case.txt"
    # The standard six patterns, then one that expands the domain again.
    EXPANDING_PATTERN = "/tests/sources/**"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sparse-drift-")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / "gitconfig").write_text(
            "[user]\n\tname = Test\n\temail = test@example.invalid\n", encoding="utf-8"
        )
        env = mock.patch.dict(
            os.environ, {"GIT_CONFIG_GLOBAL": str(root / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"}
        )
        env.start()
        self.addCleanup(env.stop)
        self.origin, seed, self.checkout = root / "origin.git", root / "seed", root / "checkout"
        self._git(root, "init", "--bare", str(self.origin))
        self._git(root, "init", "-b", "dev", str(seed))
        (seed / "README.md").write_text("one\n", encoding="utf-8")
        (seed / ".gitignore").write_text(
            "__pycache__/\n.pytest_cache/\n.ruff_cache/\n*.json.lock\n.odp_data/\n*.sqlite3\n.env\n", encoding="utf-8"
        )
        (seed / "pkg").mkdir()
        (seed / "pkg" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
        (seed / self.BODY).parent.mkdir(parents=True)
        (seed / self.BODY).write_text("synthetic body\n", encoding="utf-8")
        self._git(seed, "add", ".")
        self._git(seed, "commit", "-m", "base")
        self._git(seed, "remote", "add", "origin", str(self.origin))
        self._git(seed, "push", "-u", "origin", "dev")
        self.base = self._out(seed, "rev-parse", "HEAD")
        self._git(root, "clone", "--branch", "dev", str(self.origin), str(self.checkout))
        self.state: dict = {}
        self.logs: list[dict] = []
        self.record_fields: dict = {}
        self.config_fields: dict = {}
        #: Context the lease really materializes; None leaves the seeding out.
        self.seeds: tuple[str, ...] | None = None

    @staticmethod
    def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, check=True)

    def _out(self, cwd: Path, *args: str) -> str:
        return self._git(cwd, *args).stdout.strip()

    def _config(self) -> dict:
        root = Path(self.tmp.name)
        return {
            "paths": {"status_file": str(root / "ai-status.json"), "activity_log": str(root / "activity.jsonl")},
            "branch_workflow": {"task_branch_prefix": "task/", "dev_branch": "dev"},
            "coordination": {
                "repositories": {
                    "pantheon": {"repo": None, "local_path": str(self.checkout), "default_branch": "dev"}
                }
            },
            "worker_worktrees": {"root": str(root / "worktrees")},
            **self.config_fields,
        }

    def _lease(
        self,
        task_id: str | None = None,
        *,
        board: str | None = None,
        reason: str = "owned_in_progress_dispatch",
        ask: bool = True,
        take: bool = True,
        **fields: object,
    ) -> tuple[str | None, bool, str | None]:
        """The read-only question, then the real lease, for one task.

        ``board`` replaces the status file's text; ``fields`` extend the canonical record.
        ``ask`` and ``take`` leave out the question or the lease.
        """
        task_id = task_id or self.TASK
        record = {"id": task_id, "owner": "Claude", **self.record_fields, **fields}
        config = self._config()
        Path(config["paths"]["status_file"]).write_text(
            json.dumps({"tasks": [record]}) if board is None else board, encoding="utf-8"
        )
        request = supervisor.DeliveryRequest(
            agent_id="claude",
            provider="claude",
            delivery_mode="claude",
            message="wake",
            task_id=task_id,
            reason=reason,
            context_files=list(self.seeds or ()),
            metadata={"task": record},
        )
        asked, ok, message = None, False, None
        with (
            mock.patch.object(supervisor, "materialize_worker_context_files", return_value=[])
            if self.seeds is None
            else contextlib.nullcontext(),
            mock.patch.object(supervisor, "write_activity_log", side_effect=lambda _c, event: self.logs.append(event)),
        ):
            if ask:
                before, state_before = self._footprint(task_id), json.dumps(self.state, sort_keys=True)
                asked = worker_workspace.worker_workspace_lease_refusal(
                    config, self.state, request, target_agent="Claude"
                )
                # Asking moves, removes and records nothing, whatever the answer.
                self.assertEqual(self._footprint(task_id), before)
                self.assertEqual(json.dumps(self.state, sort_keys=True), state_before)
            if take:
                ok, message = supervisor.prepare_worker_workspace(
                    config, self.state, request, queue_event_id="event", target_agent="Claude", base_cache={}
                )
        return asked, ok, message

    def _footprint(self, task_id: str) -> tuple:
        """Registrations, refs and the task checkout's metadata and sparse rules, as bytes."""
        records = self._out(self.checkout, "worktree", "list", "--porcelain")
        refs = self._out(self.checkout, "for-each-ref")
        worktree = Path(self.tmp.name) / "worktrees" / "pantheon" / task_id.lower()
        if not (worktree / ".git").exists():
            return records, refs, None
        git_dir = Path(self._out(worktree, "rev-parse", "--path-format=absolute", "--git-dir"))
        files = sorted(
            (str(path.relative_to(git_dir)), path.read_bytes())
            for path in git_dir.rglob("*")
            if path.is_file() and not path.is_symlink()
        )
        on_disk = sorted(str(path.relative_to(worktree)) for path in worktree.rglob("*"))
        return records, refs, files, on_disk

    def _sparse_file(self, worktree: Path) -> Path:
        return Path(self._out(worktree, "rev-parse", "--path-format=absolute", "--git-path", "info/sparse-checkout"))

    def _pushed_task_checkout(self) -> Path:
        """The task's managed checkout, made by the native lease and pushed."""
        asked, ok, message = self._lease()
        self.assertIsNone(asked)
        self.assertTrue(ok, message)
        worktree = Path(self.state["worker_worktrees"]["leases"][self.TASK]["path"])
        (worktree / "work.txt").write_text("task work\n", encoding="utf-8")
        self._git(worktree, "add", "work.txt")
        self._git(worktree, "commit", "-m", "task work")
        self._git(worktree, "push", "-u", "origin", self.BRANCH)
        self.assertFalse(os.path.lexists(worktree / self.BODY))
        return worktree

    def _drift(self, worktree: Path) -> None:
        """Append an expanding rule to the standard six and let Git apply it."""
        sparse = self._sparse_file(worktree)
        standard = list(worktree_cleanliness.protected_body_sparse_patterns())
        self.assertEqual(len(standard), 6)
        self.assertEqual(sparse.read_text(encoding="utf-8").split(), standard)
        sparse.write_text("\n".join([*standard, self.EXPANDING_PATTERN]) + "\n", encoding="utf-8")
        self._git(worktree, "sparse-checkout", "reapply")
        self.assertTrue((worktree / self.BODY).is_file(), "the drifted rule materialized the domain body")
        # Later Git activity rewrites the index after the files it recorded.
        time.sleep(0.05)
        self._git(worktree, "update-index", "--really-refresh")
        self.assertEqual(
            worktree_cleanliness.protected_body_checkout_refusal(worktree),
            worktree_cleanliness.SPARSE_PATTERN_DRIFT,
        )

    def _assert_lstat_proves_the_index(self, worktree: Path) -> None:
        """Every tracked file on disk is what the index recorded by ``lstat`` alone, as a rebuild requires.

        A precondition of every drifted checkout these tests build; when it
        does not hold, the numbers that differ are named.
        """
        index = Path(self._out(worktree, "rev-parse", "--path-format=absolute", "--git-path", "index"))
        index_mtime = index.stat().st_mtime_ns
        entries = worktree_cleanliness._index_entries_with_stat(worktree)
        self.assertIsNotNone(entries)
        for tag, mode, _object, _stage, path, recorded in entries or ():
            if tag == "S" or not os.path.lexists(worktree / path):
                continue
            found = (worktree / path).lstat()
            self.assertTrue(
                worktree_cleanliness._stat_matches_index(found, mode, recorded, index_mtime),
                f"{path}: the index records {recorded} and was written at {index_mtime}; "
                f"lstat reads mtime {found.st_mtime_ns} ctime {found.st_ctime_ns} ino {found.st_ino} "
                f"size {found.st_size} mode {found.st_mode:o} nlink {found.st_nlink}",
            )

    def _assert_rebuilt(self, worktree: Path, head: str) -> None:
        self.assertEqual(self._out(worktree, "symbolic-ref", "HEAD"), f"refs/heads/{self.BRANCH}")
        self.assertEqual(self._out(worktree, "rev-parse", "HEAD"), head)
        self.assertEqual(self._out(self.checkout, "rev-parse", f"refs/heads/{self.BRANCH}"), head)
        self.assertEqual(
            self._sparse_file(worktree).read_text(encoding="utf-8").split(),
            list(worktree_cleanliness.protected_body_sparse_patterns()),
        )
        self.assertFalse(os.path.lexists(worktree / self.BODY))
        self.assertEqual(self._out(worktree, "ls-files", "-t", "--", self.BODY).split()[0], "S")
        self.assertIsNone(worktree_cleanliness.protected_body_checkout_refusal(worktree, require_sparse=True))
        self.assertEqual((worktree / "work.txt").read_text(encoding="utf-8"), "task work\n")

    def _registrations(self, branch: str) -> list[str]:
        records = worker_workspace._git_worktree_records(self.checkout)
        return [r["worktree"] for r in records if r.get("branch") == f"refs/heads/{branch}"]

    def _retained(self) -> list[Path]:
        """Checkouts a rebuild moved aside, all in the managed directory they were in."""
        return sorted((Path(self.tmp.name) / "worktrees" / "pantheon").glob("*.retained_*"))

    @contextlib.contextmanager
    def _recorded_opens(self):
        opened: list[str] = []
        real_open = open

        def recording_open(file, *a, **kw):
            opened.append(str(file))
            return real_open(file, *a, **kw)

        # ``pathlib`` opens through ``io``, everything else through ``builtins``.
        with (
            mock.patch("builtins.open", side_effect=recording_open),
            mock.patch("io.open", side_effect=recording_open),
        ):
            yield opened

    def _assert_kept(self, worktree: Path, refusal: str, asked: str | None, ok: bool, message: str | None) -> None:
        """Refused with the concrete reason, by the question and the lease alike, and left as it was."""
        self.assertIn(worktree_cleanliness.SPARSE_PATTERN_DRIFT, asked or "")
        self.assertIn(refusal, asked or "")
        self.assertFalse(ok)
        self.assertIn(refusal, message or "")
        self.assertEqual(self._registrations(self.BRANCH), [str(worktree)])
        self.assertIn(self.EXPANDING_PATTERN, self._sparse_file(worktree).read_text(encoding="utf-8").split())
        self.assertEqual((worktree / self.BODY).read_text(encoding="utf-8"), self.body_text)
        self.assertNotIn("worker_worktree_rebuilt", [event.get("type") for event in self.logs])
        self.assertEqual(self._retained(), [], "nothing was moved")

    body_text = "synthetic body\n"

    def test_drifted_rules_refuse_every_reader_and_the_lease_streak_grows(self) -> None:
        worktree = self._pushed_task_checkout()
        (worktree / "wip.txt").write_text("unfinished\n", encoding="utf-8")
        self._drift(worktree)
        for round_number in (1, 2, 3):
            asked, ok, message = self._lease()
            self.assertFalse(ok)
            self.assertIn(worktree_cleanliness.SPARSE_PATTERN_DRIFT, message or "")
            (block,) = self.state["worker_worktree_lease_blocks"].values()
            self.assertEqual(block["count"], round_number)
            self.assertIn("rebuild_refused: untracked content wip.txt", block["refresh_status"])
        self.assertEqual((worktree / "wip.txt").read_text(encoding="utf-8"), "unfinished\n")

    def test_clean_pushed_checkout_is_rebuilt_at_the_same_branch_and_commit(self) -> None:
        worktree = self._pushed_task_checkout()
        head = self._out(worktree, "rev-parse", "HEAD")
        planted = {path.relative_to(worktree): path.read_bytes() for path in self._plant_reproducible(worktree)}
        self._drift(worktree)
        inode = worktree.stat().st_ino
        before = worktree_cleanliness.protected_body_sparse_patterns()

        asked, ok, message = self._lease()

        self.assertIsNone(asked)
        self.assertTrue(ok, message)
        self.assertEqual(Path(self.state["worker_worktrees"]["leases"][self.TASK]["path"]), worktree)
        self._assert_rebuilt(worktree, head)
        self.assertEqual(self._registrations(self.BRANCH), [str(worktree)])
        rebuilt = [event for event in self.logs if event.get("type") == "worker_worktree_rebuilt"]
        (retained,) = self._retained()
        self.assertEqual(
            [event["message"] for event in rebuilt],
            # The empty status lock is ignored too: it stays with the old checkout and is counted.
            [f"rebuilt_at_{head[:12]}; the old checkout is kept at {retained} with 1 ignored file(s): ai-status.json.lock (1)"],
        )
        self.assertEqual(worktree_cleanliness.protected_body_sparse_patterns(), before, "the rule is not relaxed")
        # The old checkout was renamed, not copied or deleted: same directory,
        # every file still in it, detached at its commit.
        self.assertEqual(retained.stat().st_ino, inode)
        self.assertEqual({name: (retained / name).read_bytes() for name in planted}, planted)
        self.assertTrue((retained / self.BODY).is_file())
        self.assertIsNone(worker_workspace._attached_branch(retained))
        self.assertEqual(self._out(retained, "rev-parse", "HEAD"), head)

    def test_rebuild_proof_reads_no_tracked_file_and_no_domain_body(self) -> None:
        worktree = self._pushed_task_checkout()
        self._plant_reproducible(worktree)
        self._drift(worktree)
        commands: list[list[str]] = []
        stdin: list[bytes] = []
        real_run = subprocess.run

        def recording_run(args, *a, **kw):
            commands.append([str(arg) for arg in args])
            if isinstance(kw.get("input"), bytes | str):
                stdin.append(kw["input"] if isinstance(kw["input"], bytes) else kw["input"].encode())
            return real_run(args, *a, **kw)

        with mock.patch("subprocess.run", side_effect=recording_run), self._recorded_opens() as opened:
            refusal, head, _ignored = worker_workspace._drift_rebuild_refusal(
                self._config(),
                self.state,
                worker_workspace._resolve_worker_lease_target(
                    self._config(),
                    supervisor.DeliveryRequest(
                        agent_id="claude", provider="claude", delivery_mode="claude", message="wake",
                        task_id=self.TASK, reason="owned_in_progress_dispatch",
                        metadata={"task": {"id": self.TASK}},
                    ),
                    worker_workspace.worker_worktree_settings(self._config()),
                )[0],
                worktree,
                worker_workspace._orchestrator_materialized_paths(self.state, None, self.TASK),
            )

        self.assertIsNone(refusal)
        self.assertEqual(head, self._out(worktree, "rev-parse", "HEAD"))
        readers = {"status", "diff", "diff-files", "diff-index", "cat-file", "show", "update-index", "add", "grep", "hash-object"}
        self.assertEqual([c for c in commands if c[:1] == ["git"] and readers & set(c[1:3])], [])
        self.assertTrue(all(b"tests/sources" not in data for data in stdin), stdin)
        inside = [path for path in opened if path.startswith(f"{worktree}/") and not path.startswith(f"{worktree}/.git")]
        # An older lease's seed is known by its recorded hash, the guide by the generator's bytes.
        self.assertEqual(
            sorted(inside), [str(worktree / name) for name in (self.BRIEF, "AI_COLLABORATION_GUIDE.md")]
        )
        self.assertTrue((worktree / self.BODY).is_file(), "the proof itself removes nothing")

    BRIEF = ".orchestrator/task-briefs/drift_001.md"

    def _plant_reproducible(self, worktree: Path) -> list[Path]:
        """One entry on every ground that proves the orchestrator wrote it, or that it is empty."""
        planted = {
            "ai-status.json.lock": b"",
            "AI_COLLABORATION_GUIDE.md": worker_workspace._generated_collaboration_guide({}).encode("utf-8"),
            self.BRIEF: b"# Task Brief\n",
        }
        for name, body in planted.items():
            (worktree / name).parent.mkdir(parents=True, exist_ok=True)
            (worktree / name).write_bytes(body)
        # An older lease, which recorded the hash of the brief it wrote. The
        # guide is not among its seeds: a second lease finds it in place and
        # leaves it out.
        self.state["worker_worktrees"]["leases"][self.TASK].update(
            materialized_context_files=[self.BRIEF],
            materialized_source_manifest=[
                {"relative_path": self.BRIEF, "sha256": hashlib.sha256(planted[self.BRIEF]).hexdigest()}
            ],
        )
        self.state["worker_worktrees"]["leases"][self.TASK].pop("materialized_file_metadata", None)
        return [worktree / name for name in planted]

    def _refused_case(self, refusal: str, plant) -> None:
        worktree = self._pushed_task_checkout()
        self._drift(worktree)
        plant(worktree)
        asked, ok, message = self._lease()
        self._assert_kept(worktree, refusal, asked, ok, message)

    def test_unpushed_commit_keeps_the_checkout(self) -> None:
        def plant(worktree: Path) -> None:
            (worktree / "later.txt").write_text("later\n", encoding="utf-8")
            self._git(worktree, "add", "later.txt")
            self._git(worktree, "commit", "-m", "not pushed")
            time.sleep(0.05)
            self._git(worktree, "update-index", "--really-refresh")

        self._refused_case("is not the pushed origin/task/DRIFT-001", plant)

    def test_branch_that_was_never_pushed_keeps_the_checkout(self) -> None:
        def plant(_worktree: Path) -> None:
            self._git(self.checkout, "update-ref", "-d", f"refs/remotes/origin/{self.BRANCH}")

        self._refused_case("has never been pushed", plant)

    def test_dirty_tracked_file_keeps_the_checkout(self) -> None:
        self._refused_case(
            "tracked file README.md cannot be proven unchanged without reading it",
            lambda worktree: (worktree / "README.md").write_text("changed\n", encoding="utf-8"),
        )

    def test_unproven_tracked_file_keeps_the_checkout_even_with_identical_bytes(self) -> None:
        # Same bytes, newer mtime: only a content read could settle it, so it is not settled.
        self._refused_case(
            "tracked file README.md cannot be proven unchanged without reading it",
            lambda worktree: os.utime(worktree / "README.md"),
        )

    def test_hard_linked_collaboration_guide_is_refused_unopened(self) -> None:
        worktree = self._pushed_task_checkout()
        self._plant_reproducible(worktree)
        self._drift(worktree)
        guide = worktree / "AI_COLLABORATION_GUIDE.md"
        # The same inode as a protected body, holding exactly the generated bytes.
        body = Path(self.tmp.name) / "protected-body"
        os.link(guide, body)
        with self._recorded_opens() as opened:
            asked, ok, message = self._lease()
        self._assert_kept(worktree, "untracked content AI_COLLABORATION_GUIDE.md", asked, ok, message)
        self.assertNotIn(str(guide), opened)
        self.assertEqual(guide.stat().st_nlink, 2)

    def test_protected_path_of_an_unfrozen_task_is_refused_unopened(self) -> None:
        worktree = self._pushed_task_checkout()
        self._drift(worktree)
        # Each sits under a name the allowlist takes, or once took.
        for name, body in (("pkg/__pycache__/mod.cpython-312.pyc", b"protected"), (".orchestrator/held.lock", b"")):
            with self.subTest(name):
                path = worktree / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(body)
                self.record_fields = {"protected_paths": [name]}
                with self._recorded_opens() as opened:
                    asked, ok, message = self._lease()
                self._assert_kept(worktree, f"untracked protected entry {name}", asked, ok, message)
                self.assertNotIn(str(path), opened)
                path.unlink()
        # The same protected task is rebuilt once nothing protected is there.
        asked, ok, message = self._lease()
        self.assertIsNone(asked)
        self.assertTrue(ok, message)

    def test_review_head_is_judged_before_anything_moves(self) -> None:
        worktree = self._pushed_task_checkout()
        head = self._out(worktree, "rev-parse", "HEAD")
        diverged = self._out(self.checkout, "commit-tree", f"{self.base}^{{tree}}", "-p", self.base, "-m", "other line")
        self._drift(worktree)
        reviews = {
            "review_head_unavailable: the canonical task names no submitted head": {},
            "review_head_unavailable": {"review_submission": {"remote_sha": "f" * 40}},
            f"review_head_mismatch: local={head}, expected={diverged}": {"review_submission": {"remote_sha": diverged}},
        }
        for refusal, fields in reviews.items():
            with self.subTest(refusal):
                before = self._footprint(self.TASK)
                asked, ok, message = self._lease(reason=supervisor.REASON_REVIEW_READY, **fields)
                self._assert_kept(worktree, f"rebuild_refused: {refusal}", asked, ok, message)
                self.assertEqual(self._footprint(self.TASK), before)
        asked, ok, message = self._lease(
            reason=supervisor.REASON_REVIEW_READY, review_submission={"remote_sha": head}
        )
        self.assertIsNone(asked)
        self.assertTrue(ok, message)
        self._assert_rebuilt(worktree, head)

    def test_lock_the_rebuild_needs_refuses_before_anything_moves(self) -> None:
        def plant(worktree: Path) -> None:
            Path(self._out(worktree, "rev-parse", "--path-format=absolute", "--git-path", "HEAD.lock")).touch()

        self._refused_case("rebuild_refused: git_lock_held: HEAD.lock", plant)

    def test_unwritable_retained_location_refuses_before_anything_moves(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root writes every directory")

        def plant(worktree: Path) -> None:
            worktree.parent.chmod(0o500)
            self.addCleanup(worktree.parent.chmod, 0o700)

        self._refused_case("rebuild_refused: the old checkout cannot be renamed into", plant)

    def test_edited_collaboration_guide_keeps_the_checkout(self) -> None:
        def edited_guide(worktree: Path) -> None:
            self._plant_reproducible(worktree)
            guide = worktree / "AI_COLLABORATION_GUIDE.md"
            guide.write_bytes(guide.read_bytes()[:-1] + b"!")

        self._refused_case("untracked content AI_COLLABORATION_GUIDE.md", edited_guide)

    def test_unignored_symlink_or_lock_with_content_keeps_the_checkout(self) -> None:
        for name in ("pkg/mod.cpython-312.pyc", ".orchestrator/worker.lock"):
            with self.subTest(name):
                self.setUp()

                def plant(worktree: Path, name=name) -> None:
                    (worktree / name).parent.mkdir(parents=True, exist_ok=True)
                    if name.endswith(".lock"):
                        (worktree / name).write_bytes(b"held content")
                    else:
                        (worktree / name).symlink_to("elsewhere")

                self._refused_case(f"untracked content {name}", plant)

    def test_directory_git_cannot_list_keeps_the_checkout(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root lists every directory")

        def plant(worktree: Path) -> None:
            hidden = worktree / "hidden"
            hidden.mkdir()
            (hidden / "data.txt").write_text("unseen\n", encoding="utf-8")
            hidden.chmod(0)
            self.addCleanup(hidden.chmod, 0o700)

        self._refused_case("unreadable_metadata: untracked entries", plant)

    def test_unreadable_canonical_task_refuses_the_question_and_the_lease(self) -> None:
        worktree = self._pushed_task_checkout()
        self._drift(worktree)
        for board in ("{ not json", json.dumps({"tasks": []})):
            with self.subTest(board):
                before = self._footprint(self.TASK)
                # The request still carries a full snapshot of the task.
                asked, ok, message = self._lease(board=board)
                refusal = f"canonical task record for {self.TASK} is unavailable"
                self.assertIn(refusal, asked or "")
                self.assertFalse(ok)
                self.assertIn(f"{worktree_cleanliness.SPARSE_PATTERN_DRIFT}; rebuild_refused: {refusal}", message or "")
                self.assertEqual(self._footprint(self.TASK), before)
        self.assertNotIn("worker_worktree_rebuilt", [event.get("type") for event in self.logs])
        # The same checkout is rebuilt once the board can be read again.
        asked, ok, message = self._lease()
        self.assertIsNone(asked)
        self.assertTrue(ok, message)

    def test_staged_change_keeps_the_checkout(self) -> None:
        def plant(worktree: Path) -> None:
            (worktree / "staged.txt").write_text("staged\n", encoding="utf-8")
            self._git(worktree, "add", "staged.txt")

        self._refused_case("uncommitted index change at staged.txt", plant)

    def test_untracked_file_keeps_the_checkout(self) -> None:
        self._refused_case(
            "untracked content notes.txt",
            lambda worktree: (worktree / "notes.txt").write_text("mine\n", encoding="utf-8"),
        )

    def test_untracked_domain_entry_keeps_the_checkout(self) -> None:
        def plant(worktree: Path) -> None:
            (worktree / "tests" / "sources" / "extra.txt").write_text("synthetic extra\n", encoding="utf-8")

        self._refused_case("untracked protected-domain entry tests/sources/extra.txt", plant)

    def test_changed_domain_body_is_refused_without_reading_it(self) -> None:
        def plant(worktree: Path) -> None:
            with (worktree / self.BODY).open("a", encoding="utf-8") as handle:
                handle.write("edited\n")
            self.body_text = "synthetic body\nedited\n"

        self._refused_case(f"protected body {self.BODY} cannot be proven unchanged", plant)

    def test_active_worker_lease_keeps_the_checkout(self) -> None:
        def plant(worktree: Path) -> None:
            self.state["workers"] = {"claude-1": {"status": "running", "workspace_path": str(worktree)}}

        self._refused_case("active worker claude-1 holds this checkout", plant)

    def test_locked_index_keeps_the_checkout(self) -> None:
        def plant(worktree: Path) -> None:
            Path(self._out(worktree, "rev-parse", "--path-format=absolute", "--git-path", "index.lock")).touch()

        self._refused_case("the index is locked", plant)

    def test_unreadable_index_metadata_keeps_the_checkout(self) -> None:
        worktree = self._pushed_task_checkout()
        self._drift(worktree)
        with mock.patch.object(worktree_cleanliness, "_index_entries_with_stat", return_value=None):
            asked, ok, message = self._lease()
        self._assert_kept(worktree, "rebuild_refused: unreadable_metadata: index", asked, ok, message)

    @staticmethod
    def _failing_git(*command: str):
        """The operating system refuses to run exactly this Git command; every other one runs."""
        real_run = subprocess.run

        def run(args, *a, **kw):
            if list(args[: len(command)]) == list(command):
                raise OSError("injected")
            return real_run(args, *a, **kw)

        return mock.patch("subprocess.run", side_effect=run)

    def _assert_put_back(self, worktree: Path, head: str, before: tuple, message: str | None) -> None:
        """A failed rebuild: the old checkout, whole and attached, and no other registration."""
        self.assertIn("rebuild_failed", message or "")
        self.assertIn(f"{self.BRANCH} kept at {head}", message or "")
        self.assertIn("the old checkout is back in place", message or "")
        self.assertEqual(self._out(worktree, "symbolic-ref", "HEAD"), f"refs/heads/{self.BRANCH}")
        records, refs, files, on_disk = self._footprint(self.TASK)
        moved = {"logs/HEAD"}  # detaching and reattaching are logged
        self.assertEqual((records, refs, on_disk), (before[0], before[1], before[3]))
        self.assertEqual([f for f in files if f[0] not in moved], [f for f in before[2] if f[0] not in moved])
        self.assertEqual(self._retained(), [])

    def test_failed_recreation_puts_the_old_checkout_back(self) -> None:
        worktree = self._pushed_task_checkout()
        head = self._out(worktree, "rev-parse", "HEAD")
        self._drift(worktree)
        before = self._footprint(self.TASK)
        real_create = worker_workspace._create_worker_worktree

        def created_then_refused(*args, **kwargs):
            self.assertTrue(real_create(*args, **kwargs)[0])
            return False, "injected refusal after registration"

        def created_then_raised(*args, **kwargs):
            self.assertTrue(real_create(*args, **kwargs)[0])
            raise RuntimeError("injected failure after registration")

        failures = {
            "OSError: injected": self._failing_git("git", "read-tree", "--reset"),
            "FileNotFoundError": mock.patch.object(
                supervisor, "_create_worker_worktree", side_effect=FileNotFoundError("git")
            ),
            "injected refusal after registration": mock.patch.object(
                supervisor, "_create_worker_worktree", side_effect=created_then_refused
            ),
            "injected failure after registration": mock.patch.object(
                supervisor, "_create_worker_worktree", side_effect=created_then_raised
            ),
        }
        for error, failure in failures.items():
            with self.subTest(error):
                with failure:
                    _asked, ok, message = self._lease()
                self.assertFalse(ok)
                self.assertIn(error, message or "")
                self._assert_put_back(worktree, head, before, message)

        asked, ok, message = self._lease()
        self.assertIsNone(asked)
        self.assertTrue(ok, message)
        self._assert_rebuilt(worktree, head)

    def test_failed_move_leaves_the_checkout_where_it_was(self) -> None:
        worktree = self._pushed_task_checkout()
        head = self._out(worktree, "rev-parse", "HEAD")
        self._drift(worktree)
        before = self._footprint(self.TASK)
        real_run = subprocess.run

        def renamed_without_a_record(args, *a, **kw):
            if list(args[:3]) == ["git", "worktree", "move"]:
                os.rename(args[3], args[4])
                return subprocess.CompletedProcess(args, 128, "", "fatal: injected after the rename")
            return real_run(args, *a, **kw)

        for error, failure in {
            "injected after the rename": mock.patch("subprocess.run", side_effect=renamed_without_a_record),
            "OSError: injected": self._failing_git("git", "worktree", "move"),
        }.items():
            with self.subTest(error):
                with failure:
                    _asked, ok, message = self._lease()
                self.assertFalse(ok)
                self.assertIn(f"moving the drifted checkout aside: {error}", (message or "").replace("fatal: ", ""))
                self.assertIn(f"{self.BRANCH} kept at {head}", message or "")
                self.assertEqual(self._footprint(self.TASK), before)
                self.assertEqual(self._retained(), [])

    def test_creation_interrupted_after_registration_leaves_no_registration(self) -> None:
        path = Path(self.tmp.name) / "worktrees" / "pantheon" / "new-001"
        with self._failing_git("git", "read-tree", "--reset"):
            created, error = worker_workspace._create_worker_worktree(self.checkout, path, "task/NEW-001", self.base)
        self.assertFalse(created)
        self.assertIn("OSError: injected", error or "")
        self.assertEqual(self._registrations("task/NEW-001"), [])
        self.assertFalse(os.path.lexists(path))
        self.assertEqual(self._out(self.checkout, "rev-parse", "refs/heads/task/NEW-001"), self.base)
        # The branch it left is checked out by the next attempt.
        self.assertEqual(
            worker_workspace._create_worker_worktree(self.checkout, path, "task/NEW-001", self.base), (True, None)
        )

    def test_housekeeping_never_reclaims_the_retained_checkout(self) -> None:
        worktree = self._pushed_task_checkout()
        # Landed on the base and settled: everything that makes a checkout reclaimable.
        self._git(worktree, "push", "origin", f"{self.BRANCH}:dev")
        self._drift(worktree)
        asked, ok, message = self._lease()
        self.assertTrue(ok, message)
        (retained,) = self._retained()
        config = {**self._config(), "worker_worktree_housekeeping": {"tick_interval_seconds": 0}}
        Path(config["paths"]["status_file"]).write_text(
            json.dumps({"tasks": [{"id": self.TASK, "status": "done"}]}), encoding="utf-8"
        )
        with mock.patch.object(supervisor, "write_activity_log"):
            for _tick in range(2):
                worker_workspace.prune_orphan_worktrees(config, self.state)
        self.assertFalse(worktree.exists(), "housekeeping reclaimed the settled task's own checkout")
        self.assertTrue((retained / self.BODY).is_file())
        self.assertEqual(self._registrations_at(retained), 1)
        skipped = self.state["worker_worktree_housekeeping"]["last_scan"]["skipped"]
        self.assertEqual(skipped, {"retained_after_rebuild": 1})

    def _registrations_at(self, path: Path) -> int:
        return [r["worktree"] for r in worker_workspace._git_worktree_records(self.checkout)].count(str(path))

    #: Lists what it can see under the given root, once per line on stdin.
    WATCHER = (
        "import json, os, sys\n"
        "for _line in sys.stdin:\n"
        "    names = [os.path.join(d, f) for d, _, files in os.walk(sys.argv[1]) for f in files]\n"
        "    print(json.dumps(names), flush=True)\n"
    )

    def _protected_worker(self, workspace: Path):
        """A running worker behind the real launch boundary; call it for the files it sees now."""
        argv = worktree_cleanliness.protected_execution_argv(
            [sys.executable, "-I", "-c", self.WATCHER, str(Path(self.tmp.name).resolve())],
            cwd=workspace,
            protected_paths=[self.BODY],
        )
        process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

        def stop() -> None:
            process.stdin.close()
            process.wait(timeout=30)
            process.stdout.close()

        self.addCleanup(stop)

        def seen() -> list[str]:
            process.stdin.write("\n")
            process.stdin.flush()
            return json.loads(process.stdout.readline())

        seen()  # the sandbox is up: its mounts are made
        return seen

    def test_protected_worker_already_running_never_sees_the_retained_checkout(self) -> None:
        _asked, ok, message = self._lease("GUARD-001")
        self.assertTrue(ok, message)
        guard = Path(self.state["worker_worktrees"]["leases"]["GUARD-001"]["path"])
        # Launched before the other checkout exists: its launch could not name it.
        seen = self._protected_worker(guard)
        worktree = self._pushed_task_checkout()
        head = self._out(worktree, "rev-parse", "HEAD")
        self._drift(worktree)

        def drifted_files() -> list[str]:
            """Files of the drifted checkout this worker sees, wherever that checkout is now."""
            checkouts = [name for name in seen() if not name.startswith(f"{self.checkout}/")]
            return [name for name in checkouts if f"/{worktree.name}" in name]

        self.assertEqual(drifted_files(), [])

        asked, ok, message = self._lease()

        self.assertIsNone(asked)
        self.assertTrue(ok, message)
        self._assert_rebuilt(worktree, head)
        self.assertEqual(drifted_files(), [], "neither the rebuilt nor the retained checkout is visible")
        self.assertIn(str(guard / "README.md"), seen(), "the worker still sees its own checkout")
        (retained,) = self._retained()
        self.assertTrue((retained / self.BODY).is_file())
        # The same launch does see a checkout outside the directory it froze.
        beside = Path(self.tmp.name) / "worktrees-retained"
        beside.mkdir()
        (beside / "canary.txt").write_text("synthetic\n", encoding="utf-8")
        self.assertIn(str(beside / "canary.txt"), seen())

    def test_protected_worker_that_did_not_freeze_the_directory_keeps_the_checkout(self) -> None:
        elsewhere = Path(self.tmp.name) / "elsewhere" / "guard"
        self.assertEqual(
            worker_workspace._create_worker_worktree(self.checkout, elsewhere, "task/GUARD-002", self.base), (True, None)
        )
        self._protected_worker(elsewhere)
        self._refused_case("rebuild_refused: the old checkout would not stay masked: protected launch pid", lambda _w: None)

    def test_protected_worker_whose_launch_names_the_checkout_keeps_it(self) -> None:
        _asked, ok, message = self._lease("GUARD-003")
        self.assertTrue(ok, message)
        worktree = self._pushed_task_checkout()
        self._drift(worktree)
        # Launched after it was registered: the launch hides this very checkout.
        self._protected_worker(Path(self.state["worker_worktrees"]["leases"]["GUARD-003"]["path"]))
        asked, ok, message = self._lease()
        self._assert_kept(worktree, "rebuild_refused: checkout in use", asked, ok, message)

    def test_unreadable_mount_table_keeps_the_checkout(self) -> None:
        worktree = self._pushed_task_checkout()
        self._drift(worktree)
        real_read = Path.read_bytes

        def read(path: Path) -> bytes:
            if path.name == "mountinfo" and path.parent.name != "self":
                raise PermissionError("injected")
            return real_read(path)

        with mock.patch.object(Path, "read_bytes", read):
            asked, ok, message = self._lease()
        self._assert_kept(worktree, "rebuild_refused: the old checkout would not stay masked", asked, ok, message)

    def _raced_creation(self, race, *, after: bool):
        """The real creation, with another process acting right before or right after it."""
        real_create = worker_workspace._create_worker_worktree

        def create(*args, **kwargs):
            if not after:
                race()
                return real_create(*args, **kwargs)
            self.assertTrue(real_create(*args, **kwargs)[0])
            race()
            return False, "injected refusal after the race"

        return mock.patch.object(supervisor, "_create_worker_worktree", side_effect=create)

    def test_path_taken_by_another_process_survives_the_rollback(self) -> None:
        worktree = self._pushed_task_checkout()
        head = self._out(worktree, "rev-parse", "HEAD")
        self._drift(worktree)
        root = Path(self.tmp.name)

        def other_checkout() -> None:
            self._git(self.checkout, "worktree", "add", "-b", "other/LINE", str(worktree), self.base)
            (worktree / "theirs.txt").write_text("only copy\n", encoding="utf-8")

        def same_branch() -> None:
            self._git(self.checkout, "worktree", "add", str(worktree), self.BRANCH)
            (worktree / "theirs.txt").write_text("only copy\n", encoding="utf-8")

        def replaced() -> None:
            # Still locked by its creation nonce: one --force is refused, so
            # whoever replaces it insists.
            with self.assertRaises(subprocess.CalledProcessError):
                self._git(self.checkout, "worktree", "remove", "--force", str(worktree))
            self._git(self.checkout, "worktree", "remove", "--force", "--force", str(worktree))
            same_branch()

        def plain_directory() -> None:
            worktree.mkdir()
            (worktree / "theirs.txt").write_text("only copy\n", encoding="utf-8")

        def empty_directory_beside_a_taken_branch() -> None:
            worktree.mkdir()
            self._git(self.checkout, "worktree", "add", str(root / "their-checkout"), self.BRANCH)

        for name, race, after in (
            ("another branch registered before", other_checkout, False),
            ("the task branch registered before", same_branch, False),
            ("the made checkout replaced after", replaced, True),
            ("an unregistered directory before", plain_directory, False),
            ("an empty directory before", empty_directory_beside_a_taken_branch, False),
        ):
            with self.subTest(name):
                with self._raced_creation(race, after=after):
                    _asked, ok, message = self._lease()
                self.assertFalse(ok)
                self.assertIn("rebuild_failed", message or "")
                (retained,) = self._retained()
                # Both are named, and both are whole.
                self.assertIn(
                    f"the old checkout is at {retained}, detached at {head}, and could not be moved back", message or ""
                )
                self.assertIn(f"{worktree} is held by something this attempt did not create", message or "")
                self.assertTrue(worktree.is_dir())
                if race is not empty_directory_beside_a_taken_branch:
                    self.assertEqual((worktree / "theirs.txt").read_text(encoding="utf-8"), "only copy\n")
                if race in (other_checkout, same_branch, replaced):
                    self.assertEqual(self._registrations_at(worktree), 1)
                self.assertEqual(self._registrations_at(retained), 1)
                self.assertEqual((retained / self.BODY).read_text(encoding="utf-8"), self.body_text)
                self.assertEqual(self._out(retained, "rev-parse", "HEAD"), head)
                self.assertEqual(self._out(self.checkout, "rev-parse", f"refs/heads/{self.BRANCH}"), head)
                # Clear the way as a person would, for the next case.
                if race in (other_checkout, same_branch, replaced):
                    self._git(self.checkout, "worktree", "remove", "--force", str(worktree))
                else:
                    shutil.rmtree(worktree)
                if (root / "their-checkout").exists():
                    self._git(self.checkout, "worktree", "remove", "--force", str(root / "their-checkout"))
                self._git(self.checkout, "worktree", "move", str(retained), str(worktree))
                self._git(worktree, "symbolic-ref", "HEAD", f"refs/heads/{self.BRANCH}")

    def test_branch_taken_elsewhere_is_not_checked_out_twice_by_the_rollback(self) -> None:
        worktree = self._pushed_task_checkout()
        head = self._out(worktree, "rev-parse", "HEAD")
        self._drift(worktree)
        theirs = Path(self.tmp.name) / "their-checkout"

        def race() -> None:
            self._git(self.checkout, "worktree", "add", str(theirs), self.BRANCH)

        with self._raced_creation(race, after=False):
            _asked, ok, message = self._lease()
        self.assertFalse(ok)
        self.assertIn(f"checked out at {theirs}, left untouched", message or "")
        self.assertIn(f"the old checkout is back at {worktree}, detached", message or "")
        self.assertEqual(self._registrations(self.BRANCH), [str(theirs)])
        self.assertIsNone(worker_workspace._attached_branch(worktree))
        self.assertEqual(self._out(worktree, "rev-parse", "HEAD"), head)
        self.assertEqual((worktree / self.BODY).read_text(encoding="utf-8"), self.body_text)
        self.assertEqual(self._retained(), [])

    def test_repeated_dispatch_after_rebuild_keeps_one_lease_and_leaves_other_checkouts_alone(self) -> None:
        asked, ok, message = self._lease("NORMAL-001")
        self.assertTrue(ok, message)
        normal = Path(self.state["worker_worktrees"]["leases"]["NORMAL-001"]["path"])
        normal_index = Path(self._out(normal, "rev-parse", "--path-format=absolute", "--git-path", "index"))
        normal_before = (
            self._out(normal, "rev-parse", "HEAD"),
            self._sparse_file(normal).read_bytes(),
            normal_index.read_bytes(),
            (normal / ".git").stat().st_ino,
        )
        worktree = self._pushed_task_checkout()
        head = self._out(worktree, "rev-parse", "HEAD")
        self._drift(worktree)

        for _round in range(4):
            asked, ok, message = self._lease()
            self.assertIsNone(asked)
            self.assertTrue(ok, message)

        types = [event.get("type") for event in self.logs]
        self.assertEqual(types.count("worker_worktree_rebuilt"), 1)
        self.assertEqual(types.count("worker_worktree_rebuild_refused"), 0)
        self.assertEqual(sorted(self.state["worker_worktrees"]["leases"]), ["DRIFT-001", "NORMAL-001"])
        self.assertEqual(self._registrations(self.BRANCH), [str(worktree)])
        self._assert_rebuilt(worktree, head)
        self.assertEqual(len(self._retained()), 1)
        self.assertEqual(
            (
                self._out(normal, "rev-parse", "HEAD"),
                self._sparse_file(normal).read_bytes(),
                normal_index.read_bytes(),
                (normal / ".git").stat().st_ino,
            ),
            normal_before,
        )
        self.assertEqual(self._registrations("task/NORMAL-001"), [str(normal)])

    # --- the commit, the registry and a stop in the middle -----------------

    def _index(self, checkout: Path) -> bytes:
        return Path(self._out(checkout, "rev-parse", "--path-format=absolute", "--git-path", "index")).read_bytes()

    @staticmethod
    def _hashes(root: Path) -> dict[str, str]:
        """Every file under ``root`` by its content hash, whatever Git thinks of it."""
        return {
            str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*")
            if path.is_file() and path != root / ".git"
        }

    def _rebuilds(self) -> int:
        return [event.get("type") for event in self.logs].count("worker_worktree_rebuilt")

    def _assert_detached_at(self, checkout: Path, head: str, index: bytes) -> None:
        self.assertIsNone(worker_workspace._attached_branch(checkout))
        self.assertEqual(self._out(checkout, "rev-parse", "HEAD"), head)
        self.assertEqual(self._index(checkout), index)
        self.assertEqual(self._out(checkout, "diff-index", "--cached", "--name-only", "HEAD"), "")

    def test_branch_moved_after_the_detach_leaves_the_old_checkout_at_its_own_commit(self) -> None:
        worktree = self._pushed_task_checkout()
        head = self._out(worktree, "rev-parse", "HEAD")
        self._drift(worktree)
        index, ref = self._index(worktree), f"refs/heads/{self.BRANCH}"
        # Another file, so an index read against the wrong commit would show it.
        later = self._out(self.checkout, "commit-tree", f"{self.base}^{{tree}}", "-p", head, "-m", "someone else's")

        def advanced() -> None:
            self._git(self.checkout, "update-ref", ref, later)

        def deleted() -> None:
            self._git(self.checkout, "update-ref", "-d", ref)

        for name, race, after, tip in (
            ("advanced before the creation", advanced, False, later),
            ("advanced after the creation", advanced, True, later),
            ("deleted before the creation", deleted, False, None),
        ):
            with self.subTest(name):
                with self._raced_creation(race, after=after):
                    _asked, ok, message = self._lease()
                self.assertFalse(ok)
                self.assertIn("rebuild_failed", message or "")
                self.assertIn(f"the old checkout is back at {worktree}, detached at {head}", message or "")
                self.assertIn(f"{self.BRANCH} is now at {tip or 'no commit'}", message or "")
                self.assertNotIn(f"{self.BRANCH} kept at", message or "")
                self._assert_detached_at(worktree, head, index)
                self.assertEqual(self._registrations(self.BRANCH), [])
                self.assertEqual(self._retained(), [])
                # The other process's ref is what it left: not moved, not made again.
                self.assertEqual(self._out(self.checkout, "for-each-ref", "--format=%(objectname)", ref), tip or "")
                self._git(self.checkout, "update-ref", ref, head)
                self._git(worktree, "symbolic-ref", "HEAD", ref)

    def test_creation_for_a_rebuild_refuses_any_commit_but_the_proven_one(self) -> None:
        path = Path(self.tmp.name) / "worktrees" / "pantheon" / "new-002"
        self._git(self.checkout, "update-ref", "refs/heads/task/NEW-002", self.base)
        later = self._out(self.checkout, "commit-tree", f"{self.base}^{{tree}}", "-p", self.base, "-m", "later")
        for branch, expected in (("task/NEW-002", later), ("task/NEVER-MADE", self.base)):
            with self.subTest(branch):
                created, error = worker_workspace._create_worker_worktree(
                    self.checkout, path, branch, expected, expected_head=expected
                )
                self.assertFalse(created)
                self.assertIn(f"not the proven {expected}", error or "")
                self.assertFalse(os.path.lexists(path))
                self.assertEqual(self._registrations(branch), [])
        self.assertEqual(self._out(self.checkout, "for-each-ref", "refs/heads/task/NEVER-MADE"), "")

    def _registry(self, fails):
        """The registered worktrees as Git lists them, except the calls ``fails(n)`` names: those fail."""
        # The supervisor's name is restored after every patch; the workspace
        # module's may still hold the previous case's stand-in until its next sync.
        real_records, calls = supervisor._git_worktree_records, []

        def records(repo_root):
            calls.append(repo_root)
            return [] if fails(len(calls)) else real_records(repo_root)

        return calls, mock.patch.object(supervisor, "_git_worktree_records", side_effect=records)

    def test_one_failed_registry_query_never_counts_as_nothing_registered(self) -> None:
        worktree = self._pushed_task_checkout()
        head = self._out(worktree, "rev-parse", "HEAD")
        self._drift(worktree)
        before = self._footprint(self.TASK)
        for part in ("question", "lease"):
            for number in range(1, 12):
                with self.subTest(part, failed_query=number):
                    calls, registry = self._registry(lambda n, number=number: n == number)
                    with registry:
                        asked, ok, message = self._lease(ask=part == "question", take=part == "lease")
                    if len(calls) < number:
                        break  # every query of this part has failed once
                    self.assertIsNotNone(asked if part == "question" else message)
                    self.assertFalse(ok)
                    self.assertEqual(self._rebuilds(), 0)
                    self.assertEqual(self._out(worktree, "symbolic-ref", "HEAD"), f"refs/heads/{self.BRANCH}")
                    after = self._footprint(self.TASK)
                    self.assertEqual((after[0], after[1], after[3]), (before[0], before[1], before[3]))
                    self.assertEqual(self._out(worktree, "rev-parse", "HEAD"), head)
                    self.assertEqual(self._retained(), [])
            self.assertGreater(number, 2, "the queries were reached")
        asked, ok, message = self._lease()
        self.assertIsNone(asked)
        self.assertTrue(ok, message)
        self._assert_rebuilt(worktree, head)

    def test_unreadable_registry_during_the_rollback_never_reattaches(self) -> None:
        worktree = self._pushed_task_checkout()
        head = self._out(worktree, "rev-parse", "HEAD")
        self._drift(worktree)
        index = self._index(worktree)
        theirs = Path(self.tmp.name) / "their-checkout"
        for readable in range(4):
            with self.subTest(readable_queries_after_the_race=readable):
                since: list[int] = []
                calls, registry = self._registry(lambda n, r=readable, s=since: bool(s) and n > s[0] + r)

                def race(calls=calls, since=since) -> None:
                    self._git(self.checkout, "worktree", "add", str(theirs), self.BRANCH)
                    since.append(len(calls))

                with registry, self._raced_creation(race, after=False):
                    _asked, ok, message = self._lease()
                self.assertFalse(ok)
                self.assertIn("rebuild_failed", message or "")
                old = (self._retained() or [worktree])[0]
                self.assertIn(str(old), message or "")
                self._assert_detached_at(old, head, index)
                self.assertEqual(self._registrations(self.BRANCH), [str(theirs)])
                self._git(self.checkout, "worktree", "remove", "--force", str(theirs))
                if old != worktree:
                    self._git(self.checkout, "worktree", "move", str(old), str(worktree))
                self._git(worktree, "symbolic-ref", "HEAD", f"refs/heads/{self.BRANCH}")

    def _assert_recovered(self, worktree: Path, head: str, index: bytes) -> None:
        """The next round finishes the interrupted rebuild: once, one lease, nothing lost."""
        for _round in range(2):
            asked, ok, message = self._lease()
            self.assertIsNone(asked)
            self.assertTrue(ok, message)
        self.assertEqual(self._rebuilds(), 1)
        self.assertEqual(list(self.state["worker_worktrees"]["leases"]), [self.TASK])
        self.assertEqual(Path(self.state["worker_worktrees"]["leases"][self.TASK]["path"]), worktree)
        self.assertEqual(self._registrations(self.BRANCH), [str(worktree)])
        self._assert_rebuilt(worktree, head)
        (retained,) = self._retained()
        self._assert_detached_at(retained, head, index)
        self.assertEqual((retained / self.BODY).read_text(encoding="utf-8"), self.body_text)

    def test_supervisor_stopped_between_move_and_detach_recovers_next_round(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            self.skipTest("signal handlers belong to the main thread")
        worktree = self._pushed_task_checkout()
        head = self._out(worktree, "rev-parse", "HEAD")
        self._drift(worktree)
        index, real_run = self._index(worktree), subprocess.run

        def stopped_after_the_move(args, *a, **kw):
            done = real_run(args, *a, **kw)
            if list(args[:3]) == ["git", "worktree", "move"] and str(args[3]) == str(worktree):
                os.kill(os.getpid(), signal.SIGTERM)
            return done

        # The supervisor's own handler, exactly as it runs in production.
        handlers = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        try:
            supervisor.install_termination_logging(self._config())
            with (
                mock.patch("subprocess.run", side_effect=stopped_after_the_move),
                mock.patch.object(supervisor, "console_log"),
                self.assertRaises(SystemExit) as stopped,
            ):
                self._lease()
        finally:
            for number, handler in handlers.items():
                signal.signal(number, handler)
        self.assertEqual(stopped.exception.code, 128 + signal.SIGTERM)
        self.assertEqual(self._rebuilds(), 0)
        (registered,) = self._registrations(self.BRANCH)
        self.assertEqual(self._out(Path(registered), "rev-parse", "HEAD"), head)
        self.assertEqual(self._index(Path(registered)), index)
        self._assert_recovered(worktree, head, index)

    def _interrupted(self, worktree: Path, *, recorded: bool) -> Path:
        """What a stop leaves when nothing could be put back: moved aside, still attached.

        ``recorded`` is whether Git got to rewrite its own record of the move.
        """
        aside = worktree.with_name(f"{worktree.name}.retained_20261221T000000000000Z")
        if recorded:
            self._git(self.checkout, "worktree", "move", str(worktree), str(aside))
        else:
            os.rename(worktree, aside)
        return aside

    def test_checkout_left_aside_and_attached_is_finished_next_round(self) -> None:
        for recorded in (True, False):
            with self.subTest(recorded=recorded):
                self.setUp()
                worktree = self._pushed_task_checkout()
                head = self._out(worktree, "rev-parse", "HEAD")
                self._drift(worktree)
                index = self._index(worktree)
                self._interrupted(worktree, recorded=recorded)
                self._assert_recovered(worktree, head, index)

    def test_checkout_left_aside_is_judged_like_any_other_before_it_is_finished(self) -> None:
        def unfinished(aside: Path, _worktree: Path) -> str:
            (aside / "notes.txt").write_text("mine\n", encoding="utf-8")
            return "rebuild_refused: untracked content notes.txt"

        def held(aside: Path, _worktree: Path) -> str:
            self.state["workers"] = {"claude-9": {"status": "running", "workspace_path": str(aside)}}
            return "rebuild_refused: active worker claude-9 holds this checkout"

        def occupied(_aside: Path, worktree: Path) -> str:
            worktree.mkdir()
            (worktree / "theirs.txt").write_text("only copy\n", encoding="utf-8")
            return f"rebuild_refused: {worktree} is occupied"

        for plant in (unfinished, held, occupied):
            for recorded in (True, False):
                with self.subTest(plant.__name__, recorded=recorded):
                    self.setUp()
                    worktree = self._pushed_task_checkout()
                    head = self._out(worktree, "rev-parse", "HEAD")
                    self._drift(worktree)
                    aside = self._interrupted(worktree, recorded=recorded)
                    refusal, files, index = plant(aside, worktree), self._hashes(aside), self._index(aside)
                    asked, ok, message = self._lease()
                    self.assertIn(refusal, asked or "")
                    self.assertFalse(ok)
                    self.assertIn(refusal, message or "")
                    self.assertEqual(self._rebuilds(), 0)
                    self.assertEqual(self._retained(), [aside])
                    self.assertEqual((self._hashes(aside), self._index(aside)), (files, index))
                    self.assertEqual(self._out(aside, "symbolic-ref", "HEAD"), f"refs/heads/{self.BRANCH}")
                    self.assertEqual(self._out(aside, "rev-parse", "HEAD"), head)

    # --- which checkout, and who holds it ----------------------------------

    def test_managed_path_that_leads_outside_the_root_keeps_the_checkout(self) -> None:
        worktree = self._pushed_task_checkout()
        self._drift(worktree)
        managed, outside = worktree.parent, Path(self.tmp.name) / "outside"
        outside.mkdir()
        for name in ("the repository directory", "the task directory"):
            with self.subTest(name):
                link = managed if name == "the repository directory" else worktree
                actual = outside / link.name
                os.rename(link, actual)
                link.symlink_to(actual)
                checkout = actual if link == worktree else actual / worktree.name
                self._git(self.checkout, "worktree", "repair", str(checkout))
                self.assertEqual(self._registrations(self.BRANCH), [str(checkout)])
                before = self._hashes(checkout)
                asked, ok, message = self._lease()
                refusal = f"rebuild_refused: {checkout} is not this task's managed checkout {worktree}"
                self.assertIn(refusal, asked or "")
                self.assertFalse(ok)
                self.assertIn(refusal, message or "")
                self.assertEqual(self._registrations(self.BRANCH), [str(checkout)])
                self.assertEqual(self._hashes(checkout), before)
                link.unlink()
                os.rename(actual, link)
                self._git(self.checkout, "worktree", "repair", str(worktree))

    def test_configured_root_behind_a_symlink_is_rebuilt_where_it_really_is(self) -> None:
        root = Path(self.tmp.name)
        (root / "real-root").mkdir()
        (root / "worktrees").symlink_to(root / "real-root")
        worktree = self._pushed_task_checkout()
        self.assertEqual(worktree, root / "real-root" / "pantheon" / worktree.name)
        head = self._out(worktree, "rev-parse", "HEAD")
        self._drift(worktree)
        asked, ok, message = self._lease()
        self.assertIsNone(asked)
        self.assertTrue(ok, message)
        self._assert_rebuilt(worktree, head)
        self.assertEqual(self._rebuilds(), 1)

    def test_configured_active_status_without_a_local_process_keeps_the_checkout(self) -> None:
        worktree = self._pushed_task_checkout()
        self._drift(worktree)
        self.config_fields = {"ready_dispatcher": {"active_worker_statuses": ["Parked"]}}
        self.state["workers"] = {"remote-1": {"status": "Parked", "pid": None, "workspace_path": str(worktree)}}
        asked, ok, message = self._lease()
        self._assert_kept(
            worktree, "rebuild_refused: active worker remote-1 holds this checkout", asked, ok, message
        )
        # The same record means nothing where the configuration does not name it.
        self.config_fields = {}
        asked, ok, message = self._lease()
        self.assertIsNone(asked)
        self.assertTrue(ok, message)

    # --- what may be in the checkout ---------------------------------------

    SEEDS = (".orchestrator/task-briefs/drift_001.md", "AI_COLLABORATION_GUIDE.md", "ai-status.json")

    def test_dispatch_seed_drift_and_redispatch_rebuild_exactly_once(self) -> None:
        self.seeds = self.SEEDS  # the real materialization, in the lease's own second
        worktree = self._pushed_task_checkout()
        head = self._out(worktree, "rev-parse", "HEAD")
        _asked, ok, message = self._lease()  # an ordinary second dispatch before the drift
        self.assertTrue(ok, message)
        self.assertTrue(all((worktree / seed).is_file() for seed in self.SEEDS))
        self._drift(worktree)
        index = self._index(worktree)
        for _round in range(3):
            asked, ok, message = self._lease()
            self.assertIsNone(asked)
            self.assertTrue(ok, message)
        self.assertEqual(self._rebuilds(), 1)
        self.assertEqual(list(self.state["worker_worktrees"]["leases"]), [self.TASK])
        self.assertEqual(self._registrations(self.BRANCH), [str(worktree)])
        self._assert_rebuilt(worktree, head)
        self.assertTrue(all((worktree / seed).is_file() for seed in self.SEEDS), "seeded again")
        (retained,) = self._retained()
        self._assert_detached_at(retained, head, index)

    def test_seed_rewritten_in_the_lease_second_keeps_the_checkout(self) -> None:
        self.seeds = self.SEEDS
        worktree = self._pushed_task_checkout()
        self._drift(worktree)
        brief = worktree / self.SEEDS[0]
        original = brief.read_bytes()
        lease = self.state["worker_worktrees"]["leases"][self.TASK]
        leased, recorded = dict(lease), brief.lstat()

        def rewritten() -> None:
            # Same length and the old mtime: only ``ctime`` or the bytes can tell.
            brief.write_bytes(original[:-2] + b"!\n")
            os.utime(brief, ns=(recorded.st_atime_ns, recorded.st_mtime_ns))

        manifest = [dict(entry) for entry in lease["materialized_source_manifest"]]
        others = [entry for entry in manifest if entry["relative_path"] != self.SEEDS[0]]
        wrong = [*others, {"relative_path": self.SEEDS[0], "sha256": "0" * 64}]
        for name, fields, change in (
            ("a new lease", {}, rewritten),
            ("an older lease", {"materialized_file_metadata": None}, rewritten),
            ("another hash", {"materialized_file_metadata": None, "materialized_source_manifest": wrong}, None),
            ("no record", {"materialized_file_metadata": None, "materialized_source_manifest": others}, None),
        ):
            with self.subTest(name):
                lease.clear()
                lease.update({key: value for key, value in {**leased, **fields}.items() if value is not None})
                if change:
                    change()
                body = brief.read_bytes()
                asked, ok, message = self._lease()
                self._assert_kept(worktree, f"untracked content {self.SEEDS[0]}", asked, ok, message)
                self.assertEqual(brief.read_bytes(), body)
                brief.write_bytes(original)
        # An older lease is proven by the hashes it did record.
        lease.clear()
        lease.update({key: value for key, value in leased.items() if key != "materialized_file_metadata"})
        asked, ok, message = self._lease()
        self.assertIsNone(asked)
        self.assertTrue(ok, message)
        self.assertEqual(self._rebuilds(), 1)

    def test_ignored_local_data_goes_with_the_retained_checkout_file_by_file(self) -> None:
        self.seeds = self.SEEDS
        worktree = self._pushed_task_checkout()
        head = self._out(worktree, "rev-parse", "HEAD")
        self._git(worktree, "push", "origin", f"{self.BRANCH}:dev")  # landed: housekeeping would take it
        self._drift(worktree)
        only_copies = {
            ".odp_data/product.sqlite3": b"SQLite format 3\0only copy",
            ".odp_data/exports/run.json": b'{"only": "copy"}',
            ".odp_data/exports/.gitignore": b"!run.json\n",
            "pkg/local.sqlite3": b"SQLite format 3\0another only copy",
            "pkg/__pycache__/mod.cpython-312.pyc": b"any bytes at all",
            ".env": b"LOCAL=1\n",
        }
        for name, body in only_copies.items():
            (worktree / name).parent.mkdir(parents=True, exist_ok=True)
            (worktree / name).write_bytes(body)
        before = self._hashes(worktree)

        asked, ok, message = self._lease()

        self.assertIsNone(asked)
        self.assertTrue(ok, message)
        self._assert_rebuilt(worktree, head)
        (retained,) = self._retained()
        self.assertEqual(self._hashes(retained), before)
        self.assertEqual([name for name in only_copies if os.path.lexists(worktree / name)], [])
        (event,) = [event for event in self.logs if event.get("type") == "worker_worktree_rebuilt"]
        self.assertEqual(
            event["retained_ignored"],
            {".env": 1, ".odp_data": 3, "pkg/__pycache__": 1, "pkg/local.sqlite3": 1},
        )
        self.assertEqual(event["retained_path"], str(retained))
        self.assertIn(f"the old checkout is kept at {retained} with 6 ignored file(s)", event["message"])
        self.assertIn(".odp_data (3)", event["message"])

        config = {**self._config(), "worker_worktree_housekeeping": {"tick_interval_seconds": 0}}
        Path(config["paths"]["status_file"]).write_text(
            json.dumps({"tasks": [{"id": self.TASK, "status": "done"}]}), encoding="utf-8"
        )
        with mock.patch.object(supervisor, "write_activity_log"):
            worker_workspace.prune_orphan_worktrees(config, self.state)
        self.assertEqual(self._hashes(retained), before)

    def test_ignored_content_excuses_nothing_else(self) -> None:
        worktree = self._pushed_task_checkout()
        self._drift(worktree)
        (worktree / ".odp_data").mkdir()
        (worktree / ".odp_data" / "product.sqlite3").write_bytes(b"only copy")
        cases = {
            "pkg/notes.txt": "untracked content pkg/notes.txt",
            "tests/sources/__pycache__/case.pyc": "untracked protected-domain entry tests/sources/__pycache__/case.pyc",
            ".odp_data/tests/sources/case.txt": "untracked protected-domain entry .odp_data/tests/sources/case.txt",
            ".odp_data/guarded.json": "untracked protected entry .odp_data/guarded.json",
        }
        self.record_fields = {"protected_paths": [".odp_data/guarded.json"]}
        for name, refusal in cases.items():
            with self.subTest(name):
                path = worktree / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"synthetic\n")
                with self._recorded_opens() as opened:
                    asked, ok, message = self._lease()
                self._assert_kept(worktree, f"rebuild_refused: {refusal}", asked, ok, message)
                self.assertNotIn(str(path), opened)
                path.unlink()
        with self.subTest("a nested repository under an ignored directory"):
            nested = worktree / ".odp_data" / "vendor"
            self._git(worktree, "init", "-q", str(nested))
            (nested / "tests" / "sources").mkdir(parents=True)
            (nested / "tests" / "sources" / "case.txt").write_bytes(b"synthetic\n")
            asked, ok, message = self._lease()
            self._assert_kept(
                worktree, "rebuild_refused: nested repository .odp_data/vendor/ is not listed", asked, ok, message
            )
            shutil.rmtree(nested)
        with self.subTest("the ignore rules themselves are protected"):
            self.record_fields = {"protected_paths": [".gitignore"]}
            asked, ok, message = self._lease()
            self._assert_kept(
                worktree, "rebuild_refused: ignore rules .gitignore may not be read", asked, ok, message
            )

    # --- round 6: who made a registration, what the rollback reads back, -----
    # --- which repository a checkout is of, and which rules Git opens -------

    #: How a supervisor stop lands: its own SIGTERM handler raising ``SystemExit``, or Ctrl-C.
    STOPS = ("SystemExit", "KeyboardInterrupt")

    @staticmethod
    def _stop(kind: str) -> None:
        if kind == "KeyboardInterrupt":
            raise KeyboardInterrupt
        os.kill(os.getpid(), signal.SIGTERM)

    def _stopped_lease(self, patcher, kind: str = "SystemExit") -> None:
        """One lease under the supervisor's own SIGTERM handler, stopped where ``patcher`` sends it."""
        handlers = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        expected = KeyboardInterrupt if kind == "KeyboardInterrupt" else SystemExit
        try:
            supervisor.install_termination_logging(self._config())
            with patcher, mock.patch.object(supervisor, "console_log"), self.assertRaises(expected) as stopped:
                self._lease()
        finally:
            for number, handler in handlers.items():
                signal.signal(number, handler)
        if expected is SystemExit:
            self.assertEqual(stopped.exception.code, 128 + signal.SIGTERM)

    def test_registration_locked_by_another_attempt_is_never_taken_for_this_one(self) -> None:
        path = Path(self.tmp.name) / "worktrees" / "pantheon" / "new-003"
        self._git(self.checkout, "worktree", "add", "--lock", "--reason", "orchestrator-creating-1-other", str(path), "-b", "task/NEW-003", self.base)
        mine = worker_workspace._NewRegistration(self.checkout, path)
        self.assertIn("held by something this attempt did not create", mine.identity_refusal() or "")
        self.assertIn(
            "held by something this attempt did not create",
            worker_workspace._discard_new_worktree(self.checkout, path, mine) or "",
        )
        self.assertIn("held by something this attempt did not create", mine.discard() or "")
        self.assertIsNone(mine.release())
        self.assertEqual(self._registrations("task/NEW-003"), [str(path)])
        self.assertEqual(self._locks()[str(path)], "orchestrator-creating-1-other")

    def _scripted_git(self, script):
        """Every Git command runs, except that ``script(args)`` may answer one in its place."""
        real_run = subprocess.run

        def run(args, *a, **kw):
            answer = script(list(args)) if isinstance(args, (list, tuple)) else None
            return answer if answer is not None else real_run(args, *a, **kw)

        return mock.patch("subprocess.run", side_effect=run)

    def test_old_checkout_goes_back_only_as_git_reads_it_back(self) -> None:
        worktree = self._pushed_task_checkout()
        head = self._out(worktree, "rev-parse", "HEAD")
        self._drift(worktree)
        index, ref = self._index(worktree), f"refs/heads/{self.BRANCH}"
        later = self._out(self.checkout, "commit-tree", f"{self.base}^{{tree}}", "-p", head, "-m", "someone else's")
        detach = ["git", "update-ref", "--no-deref", "HEAD", head]

        with self.subTest("never detached, and the branch moved meanwhile"):

            def moved_instead_of_detached(args):
                if args == detach:
                    self._git(self.checkout, "update-ref", ref, later)
                    return subprocess.CompletedProcess(args, 1, "", "injected")
                return None

            with self._scripted_git(moved_instead_of_detached):
                _asked, ok, message = self._lease()
            self.assertFalse(ok)
            (retained,) = self._retained()
            self.assertIn(f"the old checkout could not be detached at {head}", message or "")
            self.assertIn(
                f"the old checkout is at {retained}, attached to {self.BRANCH} at {later}, and could not be moved back",
                message or "",
            )
            self.assertIn(f"{self.BRANCH} is now at {later}", message or "")
            self.assertNotIn("back in place", message or "")
            self.assertNotIn(f"kept at {head}", message or "")
            self.assertEqual(self._registrations(self.BRANCH), [str(retained)])
            self.assertFalse(os.path.lexists(worktree))
            self.assertEqual(self._index(retained), index)
            self.assertEqual((retained / self.BODY).read_text(encoding="utf-8"), self.body_text)
            # As a person would: the branch back, the checkout back.
            self._git(self.checkout, "update-ref", ref, head)
            self._git(self.checkout, "worktree", "move", str(retained), str(worktree))

        with self.subTest("reattached, then the branch moved, and the detach back failed"):
            calls: list[int] = []
            attached: list[int] = []
            real_run = subprocess.run

            def moved_once_attached(args):
                if attached == [1]:  # the first Git command after the attach
                    attached.append(2)
                    real_run(["git", "update-ref", ref, later], cwd=self.checkout, check=True)
                if args == ["git", "symbolic-ref", "HEAD", ref]:
                    attached.append(1)
                if args == detach:
                    calls.append(1)
                    if len(calls) == 2:
                        return subprocess.CompletedProcess(args, 1, "", "injected")
                return None

            with self._scripted_git(moved_once_attached), self._raced_creation(lambda: None, after=True):
                _asked, ok, message = self._lease()
            self.assertFalse(ok)
            (retained,) = self._retained()
            self.assertIn(
                f"{self.BRANCH} is now at {later}; it could not be detached again and is attached to {self.BRANCH} at {later}",
                message or "",
            )
            self.assertIn(
                f"the old checkout is at {retained}, attached to {self.BRANCH} at {later}, "
                f"and could not be moved back: it is not at {head}",
                message or "",
            )
            self.assertNotIn(f"detached at {head}", message or "")
            self.assertNotIn("back in place", message or "")
            self.assertEqual(self._registrations(self.BRANCH), [str(retained)])
            self.assertFalse(os.path.lexists(worktree))
            self.assertEqual(self._index(retained), index)

    def test_clone_beside_the_checkout_is_never_taken_for_it(self) -> None:
        worktree = self._pushed_task_checkout()
        head = self._out(worktree, "rev-parse", "HEAD")
        self._drift(worktree)
        clone = worktree.with_name(f"{worktree.name}.retained_20261221T000000000000Z")
        self._git(Path(self.tmp.name), "clone", "--branch", self.BRANCH, str(self.origin), str(clone))
        self.assertEqual(self._out(clone, "rev-parse", "HEAD"), head)
        self.assertEqual(self._out(clone, "symbolic-ref", "--short", "HEAD"), self.BRANCH)
        before = self._hashes(clone)
        records = worker_workspace._git_worktree_records(self.checkout)
        self.assertIn(
            f"{clone} is not a proven worktree of this repository ({clone} is a repository of its own)",
            worker_workspace._sole_registration_refusal(self.checkout, clone, worktree, self.BRANCH, records) or "",
        )

        asked, ok, message = self._lease()

        self.assertIsNone(asked)
        self.assertTrue(ok, message)
        self._assert_rebuilt(worktree, head)
        self.assertEqual(self._hashes(clone), before)
        self.assertEqual(self._out(clone, "symbolic-ref", "--short", "HEAD"), self.BRANCH)
        self.assertEqual(self._rebuilds(), 1)
        self.assertNotIn(str(clone), [r["worktree"] for r in worker_workspace._git_worktree_records(self.checkout)])

    def test_branch_registered_twice_refuses_before_anything_moves(self) -> None:
        for recorded in (True, False):
            with self.subTest(recorded=recorded):
                self.setUp()
                theirs = Path(self.tmp.name) / "their-checkout"
                worktree = self._pushed_task_checkout()
                self._drift(worktree)
                aside = self._interrupted(worktree, recorded=recorded)
                # A second checkout holding the same branch, made the way Git cannot refuse.
                self._git(self.checkout, "worktree", "add", "--detach", str(theirs), self.base)
                self._git(theirs, "symbolic-ref", "HEAD", f"refs/heads/{self.BRANCH}")
                before = (self._out(self.checkout, "worktree", "list", "--porcelain"), self._hashes(aside), self._index(aside))
                asked, ok, message = self._lease()
                refusal = f"rebuild_refused: {self.BRANCH} is checked out at {theirs}, left untouched"
                self.assertIn(refusal, asked or "")
                self.assertFalse(ok)
                self.assertIn(refusal, message or "")
                self.assertEqual(self._rebuilds(), 0)
                self.assertEqual(self._retained(), [aside])
                self.assertFalse(os.path.lexists(worktree))
                self.assertEqual(
                    (self._out(self.checkout, "worktree", "list", "--porcelain"), self._hashes(aside), self._index(aside)),
                    before,
                )
                self.assertEqual(self._out(aside, "symbolic-ref", "--short", "HEAD"), self.BRANCH)

    def test_protected_launch_hides_a_checkout_git_still_records_where_it_was(self) -> None:
        _asked, ok, message = self._lease("GUARD-004")
        self.assertTrue(ok, message)
        guard = Path(self.state["worker_worktrees"]["leases"]["GUARD-004"]["path"])
        worktree = self._pushed_task_checkout()
        self._drift(worktree)
        aside = self._interrupted(worktree, recorded=False)
        self.assertNotIn(str(aside), [r["worktree"] for r in worker_workspace._git_worktree_records(self.checkout)])

        plan = worktree_cleanliness.plan_protected_execution(guard, [self.BODY])
        self.assertIn(("hide", aside), plan.operations)
        # Launched while Git still records the checkout where it was.
        seen = self._protected_worker(guard)
        self.assertEqual([name for name in seen() if aside.name in name], [])
        self.assertIn(str(guard / "README.md"), seen())

    def test_hard_linked_ignore_rules_are_never_opened(self) -> None:
        worktree = self._pushed_task_checkout()
        (worktree / "pkg" / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
        # Linked before Git records it, so the index's stat data matches the file.
        os.link(worktree / "pkg" / ".gitignore", Path(self.tmp.name) / "second-name-of-the-rules")
        self._git(worktree, "add", "pkg/.gitignore")
        self._git(worktree, "commit", "-m", "nested rules")
        self._git(worktree, "push", "origin", self.BRANCH)
        (worktree / "pkg" / "__pycache__").mkdir()
        (worktree / "pkg" / "__pycache__" / "mod.pyc").write_bytes(b"synthetic")
        self._drift(worktree)
        self._assert_lstat_proves_the_index(worktree)
        asked, ok, message = self._lease()
        self._assert_kept(
            worktree,
            "rebuild_refused: ignore rules pkg/.gitignore may not be read: it is not a regular file of its own",
            asked,
            ok,
            message,
        )

    def test_every_rule_file_git_would_open_is_judged_first(self) -> None:
        # Committed as any file is: no file is rewritten and recorded again
        # later, so the index stays what Git wrote when it last refreshed.
        worktree = self._pushed_task_checkout()
        (worktree / "pkg" / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
        self._git(worktree, "add", "pkg/.gitignore")
        self._git(worktree, "commit", "-m", "nested rules")
        self._git(worktree, "push", "origin", self.BRANCH)
        (worktree / "pkg" / "__pycache__").mkdir()
        (worktree / "pkg" / "__pycache__" / "mod.pyc").write_bytes(b"synthetic")
        self._drift(worktree)
        self._assert_lstat_proves_the_index(worktree)
        exclude = Path(self._out(self.checkout, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"))
        exclude.parent.mkdir(parents=True, exist_ok=True)

        cases = {
            "core.excludesFile naming a domain body": (
                lambda: self._git(self.checkout, "config", "core.excludesFile", str(worktree / self.BODY)),
                f"rebuild_refused: exclude rules {worktree / self.BODY} may not be read: it names protected content",
                lambda: self._git(self.checkout, "config", "--unset", "core.excludesFile"),
            ),
        }
        for name, (plant, refusal, clear) in cases.items():
            with self.subTest(name):
                plant()
                asked, ok, message = self._lease()
                self._assert_kept(worktree, refusal, asked, ok, message)
                clear()

        with self.subTest("info/exclude as a symlink to a domain body: any status opens it, so no lease gets that far"):
            exclude.unlink(missing_ok=True)
            exclude.symlink_to(worktree / self.BODY)
            inode = worktree.stat().st_ino
            asked, ok, message = self._lease()
            exclude.unlink()
            refusal = f"registration_unproven: {self.checkout}: unreadable_metadata: info/exclude"
            self.assertIn(refusal, asked or "")
            self.assertFalse(ok)
            self.assertIn(refusal, message or "")
            self.assertEqual((worktree.stat().st_ino, self._retained()), (inode, []))

        with self.subTest("ordinary exclude rules still count"):
            exclude.write_text("scratch/\n", encoding="utf-8")
            (worktree / "scratch").mkdir()
            (worktree / "scratch" / "local.dat").write_bytes(b"only copy")
            asked, ok, message = self._lease()
            self.assertIsNone(asked)
            self.assertTrue(ok, message)
            (retained,) = self._retained()
            (event,) = [e for e in self.logs if e.get("type") == "worker_worktree_rebuilt"]
            self.assertEqual(event["retained_ignored"].get("scratch"), 1)
            self.assertEqual((retained / "scratch" / "local.dat").read_bytes(), b"only copy")

    # -- One creation entry, guarded from Git's answer to the recorded lease --

    #: A creation another, still running attempt holds by its nonce (pid 1 never exits).
    OTHERS_NONCE = "orchestrator-creating-1-" + "0" * 32

    def _plant_foreign_locks(self) -> dict[Path, str]:
        """Registrations this dispatch never made: one another attempt holds, one a person locked."""
        managed = Path(self.tmp.name) / "worktrees" / "pantheon"
        theirs, person = managed / "other-attempt-001", managed / "person-001"
        self._git(
            self.checkout, "worktree", "add", "--no-checkout", "--lock", "--reason", self.OTHERS_NONCE,
            "-b", "task/OTHER-ATTEMPT-001", str(theirs), self.base,
        )
        self._git(
            self.checkout, "worktree", "add", "--lock", "--reason", "kept by a person",
            "-b", "task/PERSON-001", str(person), self.base,
        )
        return {theirs: self.OTHERS_NONCE, person: "kept by a person"}

    def _locks(self) -> dict[str, str]:
        return {
            record["worktree"]: record["locked"]
            for record in worker_workspace._git_worktree_records(self.checkout)
            if "locked" in record
        }

    def _assert_nothing_half_made(self, foreign: dict[Path, str]) -> None:
        """No registration of this dispatch is left locked or unmaterialized; the others are untouched."""
        self.assertEqual(self._locks(), {str(path): reason for path, reason in foreign.items()})
        for record in worker_workspace._git_worktree_records(self.checkout):
            path = Path(record["worktree"])
            if path in foreign or path == self.checkout:
                continue
            self.assertTrue(path.is_dir(), f"{path} is registered without its files")
            self.assertTrue(Path(self._out(path, "rev-parse", "--path-format=absolute", "--git-path", "index")).is_file())

    def _stop_at(
        self, *command: str, after: bool, occurrence: int = 1, fail: tuple[str, ...] = (), kind: str = "SystemExit"
    ):
        """Stop this process right before (or right after) the ``occurrence``-th run of Git ``command``.

        ``fail`` names one Git command the operating system refuses to run.
        """
        real_run, seen = subprocess.run, []

        def run(args, *a, **kw):
            listed = list(args) if isinstance(args, (list, tuple)) else []
            if fail and listed[: len(fail)] == list(fail):
                raise OSError("injected")
            hit = listed[: len(command)] == list(command) and (seen.append(1) or len(seen) == occurrence)
            if hit and not after:
                self._stop(kind)
            done = real_run(args, *a, **kw)
            if hit and after:
                self._stop(kind)
            return done

        return mock.patch("subprocess.run", side_effect=run)

    def _stopped_around(self, owner, name: str, *, after: bool, kind: str, fail: tuple[str, ...] = ()):
        """Stop this process right before (or right after) the first call of ``owner.name``."""
        real, seen = getattr(owner, name), []

        def stopped(*args, **kwargs):
            seen.append(1)
            if len(seen) == 1 and not after:
                self._stop(kind)
            done = real(*args, **kwargs)
            if len(seen) == 1 and after:
                self._stop(kind)
            return done

        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(owner, name, side_effect=stopped, **({"autospec": True} if isinstance(owner, type) else {})))
        if fail:
            stack.enter_context(self._stop_at("no-such-command", after=False, fail=fail))
        return stack

    def _stopped_when_git_registered(self, kind: str):
        real_add = worker_workspace._run_git_letting_it_undo

        def stopped_when_git_returned(command, cwd):
            done = real_add(command, cwd)
            self._stop(kind)
            return done

        return mock.patch.object(worker_workspace, "_run_git_letting_it_undo", side_effect=stopped_when_git_returned)

    def _stopped_while_seeding(self, kind: str):
        def stopped(*_args, **_kwargs):
            self._stop(kind)
            return []

        return mock.patch.object(supervisor, "materialize_worker_context_files", side_effect=stopped)

    def _creation_windows(self, kind: str) -> dict[str, object]:
        """Every step of the one creation entry, from Git's answer up to the lease handed back."""
        registration = worker_workspace._NewRegistration
        return {
            "git returned, identity not yet proven": lambda: self._stopped_when_git_registered(kind),
            "proving the identity": lambda: self._stopped_around(registration, "identity_refusal", after=False, kind=kind),
            "identity proven, nothing materialized": lambda: self._stop_at("git", "read-tree", "--reset", after=False, kind=kind),
            "materialized, sparse rules being judged": lambda: self._stopped_around(
                worker_workspace, "protected_body_checkout_refusal", after=True, kind=kind
            ),
            "seeding the lease's context": lambda: self._stopped_while_seeding(kind),
            "lease recorded, not yet unlocked": lambda: self._stopped_around(registration, "release", after=False, kind=kind),
            "unlocked, lease not yet handed back": lambda: self._stopped_around(registration, "release", after=True, kind=kind),
        }

    def _assert_one_lease_next_round(self, task_id: str, branch: str, foreign: dict[Path, str]) -> Path:
        # On a host where every process can be read, so a creation left behind is reclaimed.
        for _round in range(2):
            with self._proc_view({}):
                asked, ok, message = self._lease(task_id)
            self.assertIsNone(asked)
            self.assertTrue(ok, message)
        self.assertEqual(list(self.state["worker_worktrees"]["leases"]), [task_id])
        home = Path(self.tmp.name) / "worktrees" / "pantheon" / task_id.lower()
        self.assertEqual(Path(self.state["worker_worktrees"]["leases"][task_id]["path"]), home)
        self.assertEqual(self._registrations(branch), [str(home)])
        self.assertEqual(self._out(home, "symbolic-ref", "HEAD"), f"refs/heads/{branch}")
        self.assertIsNone(worktree_cleanliness.protected_body_checkout_refusal(home, require_sparse=True))
        self._assert_nothing_half_made(foreign)
        return home

    def test_first_dispatch_stopped_at_every_creation_step_leaves_nothing_half_made(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            self.skipTest("signal handlers belong to the main thread")
        for existing_branch, kind in [(e, k) for e in (False, True) for k in self.STOPS]:
            for window, stop in self._creation_windows(kind).items():
                with self.subTest(window, existing_branch=existing_branch, kind=kind):
                    self.setUp()
                    if existing_branch:
                        # Pushed, then its checkout removed: the next lease creates one again.
                        worktree = self._pushed_task_checkout()
                        self._git(self.checkout, "worktree", "remove", "--force", str(worktree))
                        self.state = {}
                    tip = self._out(self.checkout, "for-each-ref", f"refs/heads/{self.BRANCH}")
                    main = (self._out(self.checkout, "rev-parse", "HEAD"), self._index(self.checkout))
                    foreign = self._plant_foreign_locks()
                    self.seeds = ()
                    self._stopped_lease(stop(), kind)
                    self.seeds = None
                    self._assert_nothing_half_made(foreign)
                    # The original commit and index are untouched; a branch Git made goes nowhere else.
                    self.assertEqual((self._out(self.checkout, "rev-parse", "HEAD"), self._index(self.checkout)), main)
                    now = self._out(self.checkout, "for-each-ref", f"refs/heads/{self.BRANCH}")
                    self.assertIn(now, {tip} if existing_branch else {"", f"{self.base} commit\trefs/heads/{self.BRANCH}"})
                    self._assert_one_lease_next_round(self.TASK, self.BRANCH, foreign)

    def _old_checkout(self, inode: int) -> Path:
        """Wherever the drifted checkout is now: renamed, never copied, so its directory is the same."""
        (found,) = [
            path for path in [Path(self.tmp.name) / "worktrees" / "pantheon" / self.TASK.lower(), *self._retained()]
            if path.is_dir() and path.stat().st_ino == inode
        ]
        return found

    def _rebuild_windows(self, kind: str) -> dict[str, object]:
        """Every step of a rebuild and of its rollback, the creation entry's included."""
        windows = {
            "moved aside, not yet detached": lambda: self._stop_at("git", "worktree", "move", after=True, kind=kind),
            "detached, nothing created": lambda: self._stop_at(
                "git", "update-ref", "--no-deref", "HEAD", after=True, kind=kind
            ),
            **{f"creating: {name}": stop for name, stop in self._creation_windows(kind).items()},
        }
        broken = ("git", "read-tree", "--reset")
        for after in (False, True):
            when = "after" if after else "before"
            windows[f"rollback {when} discarding the new checkout"] = (
                lambda after=after: self._stopped_around(
                    worker_workspace, "_remove_registration", after=after, kind=kind, fail=broken
                )
            )
            for step, command, occurrence in (
                ("reattaching the old checkout", ("git", "symbolic-ref", "HEAD"), 1),
                ("moving the old checkout back", ("git", "worktree", "move"), 2),
            ):
                windows[f"rollback {when} {step}"] = (
                    lambda command=command, after=after, occurrence=occurrence: self._stop_at(
                        *command, after=after, occurrence=occurrence, fail=broken, kind=kind
                    )
                )
        return windows

    def test_rebuild_stopped_at_every_step_and_rollback_step_recovers_with_one_lease(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            self.skipTest("signal handlers belong to the main thread")
        for kind in self.STOPS:
            for window, stop in self._rebuild_windows(kind).items():
                with self.subTest(window, kind=kind):
                    self.setUp()
                    worktree = self._pushed_task_checkout()
                    head = self._out(worktree, "rev-parse", "HEAD")
                    self._drift(worktree)
                    index, inode = self._index(worktree), worktree.stat().st_ino
                    foreign = self._plant_foreign_locks()
                    self.seeds = ()
                    self._stopped_lease(stop(), kind)
                    self.seeds = None
                    self._assert_nothing_half_made(foreign)
                    # The branch keeps its commit; the old checkout keeps its commit and its index.
                    self.assertEqual(self._out(self.checkout, "rev-parse", f"refs/heads/{self.BRANCH}"), head)
                    old = self._old_checkout(inode)
                    self.assertEqual(self._out(old, "rev-parse", "HEAD"), head)
                    self.assertEqual(self._index(old), index)
                    self.assertEqual((old / self.BODY).read_text(encoding="utf-8"), self.body_text)
                    home = self._assert_one_lease_next_round(self.TASK, self.BRANCH, foreign)
                    self._assert_rebuilt(home, head)
                    self.assertLessEqual(self._rebuilds(), 1)

    def _abandoned_creation(self, nonce: str) -> Path:
        """What a creation killed outright (no handler ran) leaves: locked by its nonce at the task's path."""
        home = Path(self.tmp.name) / "worktrees" / "pantheon" / self.TASK.lower()
        branch = ["-b", self.BRANCH] if not self._out(self.checkout, "branch", "--list", self.BRANCH) else []
        self._git(
            self.checkout, "worktree", "add", "--no-checkout",
            "--lock", "--reason", nonce, *branch, str(home), *([self.BRANCH] if not branch else [self.base]),
        )
        return home

    @staticmethod
    def _dead_pid() -> int:
        process = subprocess.Popen([sys.executable, "-c", "pass"])
        process.wait()
        return process.pid

    def test_creation_killed_outright_is_reclaimed_before_the_next_dispatch(self) -> None:
        for existing_branch in (False, True):
            with self.subTest(existing_branch=existing_branch):
                self.setUp()
                if existing_branch:
                    worktree = self._pushed_task_checkout()
                    self._git(self.checkout, "worktree", "remove", "--force", str(worktree))
                    self.state = {}
                tip = self._out(self.checkout, "for-each-ref", f"refs/heads/{self.BRANCH}")
                foreign = self._plant_foreign_locks()
                self._abandoned_creation(f"orchestrator-creating-{self._dead_pid()}-{'ab' * 16}")
                self._assert_one_lease_next_round(self.TASK, self.BRANCH, foreign)
                if existing_branch:
                    self.assertEqual(self._out(self.checkout, "for-each-ref", f"refs/heads/{self.BRANCH}"), tip)

    def test_abandoned_creation_is_kept_unless_every_reclaim_condition_holds(self) -> None:
        dead = lambda: f"orchestrator-creating-{self._dead_pid()}-{'cd' * 16}"  # noqa: E731
        cases = {
            "a creator still running": (lambda: self._abandoned_creation(self.OTHERS_NONCE), "still being created"),
            "a lock that is not a creation nonce": (lambda: self._abandoned_creation("kept by a person"), ""),
            "an active worker's checkout": (
                lambda: (
                    self._abandoned_creation(dead()),
                    self.state.setdefault("workers", {}).update(
                        {"claude": {"status": "running", "workspace_path": str(
                            Path(self.tmp.name) / "worktrees" / "pantheon" / self.TASK.lower()
                        )}}
                    ),
                ),
                "active worker claude",
            ),
        }
        for name, (plant, refusal) in cases.items():
            with self.subTest(name):
                self.setUp()
                plant()
                home = Path(self.tmp.name) / "worktrees" / "pantheon" / self.TASK.lower()
                locked = self._locks()
                with self._proc_view({}):
                    asked, ok, message = self._lease()
                self.assertFalse(ok)
                self.assertIn(refusal, asked or "")
                self.assertIn(refusal, message or "")
                self.assertEqual(self._locks(), locked, "nothing reclaimed")
                self.assertTrue(os.path.lexists(home / ".git"))
                self.assertNotIn(self.TASK, (self.state.get("worker_worktrees") or {}).get("leases") or {})

    def test_identity_is_taken_only_from_the_registration_holding_this_nonce(self) -> None:
        """A registration swapped in at the path before the identity is read is never adopted or removed."""
        path = Path(self.tmp.name) / "worktrees" / "pantheon" / "new-004"
        real_add = worker_workspace._run_git_letting_it_undo

        def replaced_before_the_identity(command, cwd):
            done = real_add(command, cwd)
            subprocess.run(["git", "worktree", "remove", "--force", "--force", str(path)], cwd=cwd, check=True)
            subprocess.run(
                ["git", "worktree", "add", "-b", "their/LINE", str(path), self.base], cwd=cwd, check=True,
                capture_output=True,
            )
            (path / "theirs.txt").write_text("only copy\n", encoding="utf-8")
            return done

        with mock.patch.object(worker_workspace, "_run_git_letting_it_undo", side_effect=replaced_before_the_identity):
            created, error = worker_workspace._create_worker_worktree(self.checkout, path, "task/NEW-004", self.base)
        self.assertFalse(created)
        self.assertIn("did not create", error or "")
        self.assertEqual(self._registrations("their/LINE"), [str(path)])
        self.assertEqual((path / "theirs.txt").read_text(encoding="utf-8"), "only copy\n")

    def test_protected_launch_hides_a_moved_checkout_whose_old_path_is_taken(self) -> None:
        _asked, ok, message = self._lease("GUARD-005")
        self.assertTrue(ok, message)
        guard = Path(self.state["worker_worktrees"]["leases"]["GUARD-005"]["path"])
        worktree = self._pushed_task_checkout()
        self._drift(worktree)
        aside = self._interrupted(worktree, recorded=False)
        worktree.mkdir()
        (worktree / "unrelated.txt").write_text("someone else's\n", encoding="utf-8")
        self.assertIn(str(worktree), [r["worktree"] for r in worker_workspace._git_worktree_records(self.checkout)])

        plan = worktree_cleanliness.plan_protected_execution(guard, [self.BODY])
        self.assertIn(("hide", aside), plan.operations)
        seen = self._protected_worker(guard)
        self.assertEqual([name for name in seen() if aside.name in name], [])

        # A link beside it that cannot be read refuses the launch instead of leaving a checkout out.
        unknown = worktree.with_name("unknown-001")
        unknown.mkdir()
        (unknown / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
        (unknown / ".git").chmod(0)
        self.addCleanup((unknown / ".git").chmod, 0o644)
        if os.access(unknown / ".git", os.R_OK):
            self.skipTest("running with privileges that read any file")
        with self.assertRaises(worktree_cleanliness.ProtectedExecutionUnavailable):
            worktree_cleanliness.plan_protected_execution(guard, [self.BODY])

    def test_index_without_nanoseconds_never_proves_a_same_second_file(self) -> None:
        worktree = self._pushed_task_checkout()
        metadata = (worktree / "work.txt").lstat()
        recorded = {
            "mtime": (metadata.st_mtime_ns // 1_000_000_000) % (1 << 32),
            "mtime_ns": 0,
            "ctime": (metadata.st_ctime_ns // 1_000_000_000) % (1 << 32),
            "ctime_ns": 0,
            "size": metadata.st_size,
            "ino": metadata.st_ino % (1 << 32),
            "uid": metadata.st_uid,
            "gid": metadata.st_gid,
        }
        # Written in the same second as the index entry, and the index a moment later:
        # without nanoseconds nothing excludes a same-size change in that second.
        self.assertFalse(
            worktree_cleanliness._stat_matches_index(metadata, "100644", recorded, metadata.st_mtime_ns + 1)
        )
        precise = {**recorded, "mtime_ns": metadata.st_mtime_ns % 1_000_000_000, "ctime_ns": metadata.st_ctime_ns % 1_000_000_000}
        self.assertTrue(worktree_cleanliness._stat_matches_index(metadata, "100644", precise, metadata.st_mtime_ns + 1))

    def test_ignore_rules_are_asked_about_the_very_paths_that_were_judged(self) -> None:
        worktree = self._pushed_task_checkout()
        (worktree / "pkg" / ".gitignore").write_text("stray\n", encoding="utf-8")
        self._git(worktree, "add", "pkg/.gitignore")
        self._git(worktree, "commit", "-m", "nested rules")
        self._git(worktree, "push", "origin", self.BRANCH)
        # Read as a pathspec, this name means pkg/stray, which pkg/.gitignore ignores.
        (worktree / ":(top)pkg").mkdir()
        (worktree / ":(top)pkg" / "stray").write_text("only copy\n", encoding="utf-8")
        self._drift(worktree)
        asked, ok, message = self._lease()
        self._assert_kept(worktree, "rebuild_refused: untracked content :(top)pkg/stray", asked, ok, message)

    # --- round 7: Git still at work, links never opened, the last check, ----
    # --- the canonical task and the registration the lease hands out --------

    def test_reclaim_waits_while_git_may_still_be_working_in_the_creation(self) -> None:
        """A killed supervisor's Git child may still hold the creation: neither entry reclaims it."""

        def held_index() -> None:
            registration = Path(self._out(home, "rev-parse", "--path-format=absolute", "--git-dir"))
            (registration / "index.lock").write_bytes(b"")

        def working_inside() -> None:
            process = subprocess.Popen(["sleep", "60"], cwd=home)
            self.addCleanup(process.wait)
            self.addCleanup(process.kill)

        for name, (plant, refusal) in {
            "Git's index lock is held": (held_index, "a Git operation is under way: index.lock"),
            "a process works inside it": (working_inside, "still in use"),
        }.items():
            with self.subTest(name):
                self.setUp()
                home = self._abandoned_creation(f"orchestrator-creating-{self._dead_pid()}-{'a1' * 16}")
                plant()
                locked = self._locks()
                with self._proc_view({}):
                    asked, ok, message = self._lease()
                self.assertIn(refusal, asked or "")
                self.assertFalse(ok)
                self.assertIn(refusal, message or "")
                self.assertEqual(self._locks(), locked, "nothing reclaimed while Git may be at work")
                self.assertTrue(os.path.lexists(home / ".git"))
                self.assertNotIn(self.TASK, (self.state.get("worker_worktrees") or {}).get("leases") or {})

    def test_protected_launch_never_opens_a_hard_linked_git_link(self) -> None:
        _asked, ok, message = self._lease("GUARD-007")
        self.assertTrue(ok, message)
        guard = Path(self.state["worker_worktrees"]["leases"]["GUARD-007"]["path"])
        secret = Path(self.tmp.name) / "protected-body.txt"
        secret.write_text("gitdir: protected content\n", encoding="utf-8")
        linked = guard.with_name("linked-001")
        linked.mkdir()
        os.link(secret, linked / ".git")
        with self._recorded_opens() as opened, self.assertRaises(worktree_cleanliness.ProtectedExecutionUnavailable) as refused:
            worktree_cleanliness.plan_protected_execution(guard, [self.BODY])
        self.assertIn("linked-001", str(refused.exception))
        self.assertNotIn(str(linked / ".git"), opened)
        self.assertNotIn(str(secret), opened)

    def _refused_by_the_last_protection_check(self):
        """The final body check refuses exactly the checkout a creation still holds locked by its nonce."""
        real = worktree_cleanliness.protected_body_checkout_refusal

        common_dir = Path(self._out(self.checkout, "rev-parse", "--path-format=absolute", "--git-common-dir"))

        def refused(path, *args, **kwargs):
            registration = worker_workspace._proven_registration(common_dir, Path(path)).registration
            locked = (registration.locked or "") if registration else ""
            if kwargs.get("require_sparse") and locked.startswith("orchestrator-creating-"):
                return "injected: protected body present"
            return real(path, *args, **kwargs)

        return mock.patch.object(worker_workspace, "protected_body_checkout_refusal", side_effect=refused)

    def test_rebuilt_checkout_refused_by_the_last_protection_check_puts_the_old_one_back(self) -> None:
        worktree = self._pushed_task_checkout()
        head = self._out(worktree, "rev-parse", "HEAD")
        self._drift(worktree)
        before = self._footprint(self.TASK)
        with self._refused_by_the_last_protection_check():
            _asked, ok, message = self._lease(ask=False)
        self.assertFalse(ok)
        self.assertIn("injected: protected body present", message or "")
        self._assert_put_back(worktree, head, before, message)
        self.assertEqual(self._locks(), {}, "no registration of the refused rebuild is left")
        # The original index and commit come back whole; the next round rebuilds once.
        asked, ok, message = self._lease()
        self.assertIsNone(asked)
        self.assertTrue(ok, message)
        self._assert_rebuilt(worktree, head)
        self.assertEqual(self._rebuilds(), 1)

    def test_first_creation_refused_by_the_last_protection_check_stays_whole_and_unlocked(self) -> None:
        home = Path(self.tmp.name) / "worktrees" / "pantheon" / self.TASK.lower()
        with self._refused_by_the_last_protection_check():
            _asked, ok, message = self._lease(ask=False)
        self.assertFalse(ok)
        self.assertIn("protected_metadata_refused: injected: protected body present", message or "")
        # The existing contract: left in place, unlocked, never leased.
        self.assertEqual(self._registrations(self.BRANCH), [str(home)])
        self.assertEqual(self._locks(), {})
        self.assertNotIn(self.TASK, (self.state.get("worker_worktrees") or {}).get("leases") or {})

    def test_reclaim_requires_the_canonical_task_for_the_question_and_the_lease(self) -> None:
        home = self._abandoned_creation(f"orchestrator-creating-{self._dead_pid()}-{'c4' * 16}")
        refusal = f"canonical task record for {self.TASK} is unavailable"
        for board in ("{ not json", json.dumps({"tasks": []})):
            with self.subTest(board):
                locked = self._locks()
                # The request still carries a full snapshot of the task.
                asked, ok, message = self._lease(board=board)
                self.assertIn(refusal, asked or "")
                self.assertFalse(ok)
                self.assertIn(refusal, message or "")
                self.assertEqual(self._locks(), locked, "nothing reclaimed on a snapshot")
                self.assertTrue(os.path.lexists(home / ".git"))
                self.assertNotIn(self.TASK, (self.state.get("worker_worktrees") or {}).get("leases") or {})
        self._assert_one_lease_next_round(self.TASK, self.BRANCH, {})

    def test_lease_is_revoked_when_its_registration_changed_before_the_release(self) -> None:
        """A registration swapped in after the identity was read is neither handed out nor removed."""

        def replace(lock: tuple[str, ...], add: bool):
            def seeding(*_args, **_kwargs):
                home = Path(self.tmp.name) / "worktrees" / "pantheon" / self.TASK.lower()
                subprocess.run(["git", "worktree", "remove", "--force", "--force", str(home)], cwd=self.checkout, check=True)
                if add:
                    self._git(self.checkout, "worktree", "add", *lock, "-b", "their/LINE", str(home), self.base)
                    (home / "theirs.txt").write_text("only copy\n", encoding="utf-8")
                return []

            return mock.patch.object(supervisor, "materialize_worker_context_files", side_effect=seeding)

        for name, (lock, add) in {
            "another checkout": ((), True),
            "a checkout a person locked": (("--lock", "--reason", "kept by a person"), True),
            "nothing at all": ((), False),
        }.items():
            with self.subTest(name):
                self.setUp()
                home = Path(self.tmp.name) / "worktrees" / "pantheon" / self.TASK.lower()
                self.seeds = ()
                with replace(lock, add):
                    _asked, ok, message = self._lease(ask=False)
                self.seeds = None
                self.assertFalse(ok)
                self.assertIn("is no longer the registration this lease created", message or "")
                self.assertNotIn(self.TASK, (self.state.get("worker_worktrees") or {}).get("leases") or {})
                if add:
                    self.assertEqual(self._registrations("their/LINE"), [str(home)])
                    self.assertEqual((home / "theirs.txt").read_text(encoding="utf-8"), "only copy\n")
                    self.assertEqual(self._locks(), {str(home): "kept by a person"} if lock else {})
                else:
                    self.assertFalse(os.path.lexists(home))


    # --- round 8: one registration identity, one verdict, links proven first ---

    def _swap_before_the_unlock(self, home: Path):
        """Right before whatever unlocks the lease's registration, a person's takes its path and its name.

        Git names a registration after its checkout's directory, so the one
        swapped in reuses the very registration directory name.
        """
        swapped: list[str] = []
        real_run, real_unlink = subprocess.run, os.unlink

        def swap() -> None:
            if swapped:
                return
            admin = self._out(home, "rev-parse", "--path-format=absolute", "--git-dir")
            swapped.append(admin)
            real_run(
                ["git", "worktree", "remove", "--force", "--force", str(home)],
                cwd=self.checkout, check=True, capture_output=True,
            )
            real_run(
                ["git", "worktree", "add", "--lock", "--reason", "kept by a person", "-b", "their/LINE", str(home), self.base],
                cwd=self.checkout, check=True, capture_output=True,
            )
            (home / "theirs.txt").write_text("only copy\n", encoding="utf-8")
            self.assertEqual(self._out(home, "rev-parse", "--path-format=absolute", "--git-dir"), admin)

        def run(args, *a, **kw):
            if isinstance(args, (list, tuple)) and list(args)[:3] == ["git", "worktree", "unlock"]:
                swap()
            return real_run(args, *a, **kw)

        def unlink(path, *a, **kw):
            if os.path.basename(os.fsdecode(path)) == "locked":
                swap()
            return real_unlink(path, *a, **kw)

        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch("subprocess.run", side_effect=run))
        stack.enter_context(mock.patch("os.unlink", side_effect=unlink))
        return stack, swapped

    def test_release_never_unlocks_or_hands_out_a_registration_swapped_in_under_its_name(self) -> None:
        for kind in ("first creation", "rebuild"):
            with self.subTest(kind):
                self.setUp()
                home = Path(self.tmp.name) / "worktrees" / "pantheon" / self.TASK.lower()
                if kind == "rebuild":
                    self._drift(self._pushed_task_checkout())
                leases = lambda: (self.state.get("worker_worktrees") or {}).get("leases") or {}  # noqa: E731
                before = json.dumps(leases().get(self.TASK), sort_keys=True)
                patches, swapped = self._swap_before_the_unlock(home)
                with patches:
                    _asked, ok, message = self._lease(ask=False)
                self.assertTrue(swapped, "the swap ran right before the unlock")
                self.assertFalse(ok, message)
                self.assertIn("is no longer the registration this lease created", message or "")
                # This dispatch's lease is withdrawn: what was recorded before it stays as it was.
                self.assertEqual(json.dumps(leases().get(self.TASK), sort_keys=True), before)
                # The person's registration keeps its lock, its branch and its files.
                self.assertEqual(self._locks(), {str(home): "kept by a person"})
                self.assertEqual(self._registrations("their/LINE"), [str(home)])
                self.assertEqual((home / "theirs.txt").read_text(encoding="utf-8"), "only copy\n")

    @contextlib.contextmanager
    def _proc_view(self, hidden: dict[int, tuple[str, int]]):
        """``/proc`` as on a host where every process can be read, except each ``hidden`` pid's one entry.

        That entry fails with the given errno.  Any other entry the real host
        refuses (another user's process) reads as a process that has exited.
        """
        pattern = re.compile(r"/proc/([0-9]+)/(cwd|cmdline|status)")
        real_readlink, real_bytes, real_text = os.readlink, Path.read_bytes, Path.read_text

        def judged(real, path, *a, **kw):
            match = pattern.fullmatch(os.fsdecode(path))
            if match is None:
                return real(path, *a, **kw)
            pid, entry = int(match[1]), match[2]
            if pid in hidden and hidden[pid][0] == entry:
                code = hidden[pid][1]
                raise OSError(code, os.strerror(code), os.fsdecode(path))
            try:
                return real(path, *a, **kw)
            except OSError as error:
                if error.errno in {errno.ENOENT, errno.ESRCH}:
                    raise
                raise FileNotFoundError(errno.ENOENT, "exited", os.fsdecode(path)) from None

        with (
            mock.patch("os.readlink", side_effect=lambda path, *a, **kw: judged(real_readlink, path, *a, **kw)),
            mock.patch.object(Path, "read_bytes", autospec=True, side_effect=lambda path, *a, **kw: judged(real_bytes, path, *a, **kw)),
            mock.patch.object(Path, "read_text", autospec=True, side_effect=lambda path, *a, **kw: judged(real_text, path, *a, **kw)),
        ):
            yield

    def test_abandoned_creation_whose_use_cannot_be_read_is_kept_by_the_question_and_the_lease(self) -> None:
        for name, (entry, code, named) in {
            "its working directory is refused (EACCES)": ("cwd", errno.EACCES, False),
            "its working directory is refused (EPERM)": ("cwd", errno.EPERM, False),
            "its command line is refused (EACCES)": ("cmdline", errno.EACCES, True),
        }.items():
            with self.subTest(name):
                self.setUp()
                home = self._abandoned_creation(f"orchestrator-creating-{self._dead_pid()}-{'b2' * 16}")
                argv = [sys.executable, "-c", "import time; time.sleep(60)", *([str(home)] if named else [])]
                process = subprocess.Popen(argv, cwd=self.tmp.name if named else home)
                self.addCleanup(process.wait)
                self.addCleanup(process.kill)
                locked = self._locks()
                with self._proc_view({process.pid: (entry, code)}):
                    asked, ok, message = self._lease()
                self.assertIn("abandoned_creation_kept", asked or "")
                self.assertFalse(ok)
                self.assertIn("abandoned_creation_kept", message or "")
                self.assertEqual(self._locks(), locked, "nothing reclaimed while its use is unknown")
                self.assertTrue(os.path.lexists(home / ".git"))
                self.assertNotIn(self.TASK, (self.state.get("worker_worktrees") or {}).get("leases") or {})
        with self.subTest("every process readable and the one inside it exited"):
            self.setUp()
            home = self._abandoned_creation(f"orchestrator-creating-{self._dead_pid()}-{'b3' * 16}")
            process = subprocess.Popen([sys.executable, "-c", "pass"], cwd=home)
            process.wait()
            self._assert_one_lease_next_round(self.TASK, self.BRANCH, {})

    @contextlib.contextmanager
    def _git_runs(self):
        """Every process started meanwhile: its arguments and the directory it started in."""
        ran: list[tuple[list[str], str]] = []
        real_init = subprocess.Popen.__init__

        def init(process, args, *a, **kw):
            listed = [os.fsdecode(arg) for arg in args] if isinstance(args, (list, tuple)) else [os.fsdecode(args)]
            ran.append((listed, os.fsdecode(kw.get("cwd") or os.getcwd())))
            return real_init(process, args, *a, **kw)

        with mock.patch.object(subprocess.Popen, "__init__", init):
            yield ran

    def test_no_git_runs_in_a_checkout_left_aside_before_its_link_is_proven(self) -> None:
        plants = {
            "a hard-linked link file": lambda link, secret: os.link(secret, link),
            "a link file that is a symlink": lambda link, secret: link.symlink_to(secret),
        }
        for name, plant in plants.items():
            for entry in ("question", "lease"):
                with self.subTest(name, entry=entry):
                    self.setUp()
                    worktree = self._pushed_task_checkout()
                    self._drift(worktree)
                    admin = self._out(worktree, "rev-parse", "--path-format=absolute", "--git-dir")
                    # Protected content that happens to read as a link into this very repository.
                    secret = Path(self.tmp.name) / "protected-body.txt"
                    secret.write_text(f"gitdir: {admin}\n", encoding="utf-8")
                    aside = worktree.with_name(f"{worktree.name}.retained_20261222T000000000000Z")
                    aside.mkdir()
                    plant(aside / ".git", secret)
                    with self._git_runs() as ran, self._recorded_opens() as opened:
                        asked, ok, message = self._lease(ask=entry == "question", take=entry == "lease")
                    inside = [
                        args for args, cwd in ran
                        if Path(cwd) == aside or any(arg == str(aside) or arg.startswith(f"{aside}/") for arg in args)
                    ]
                    self.assertEqual(inside, [], "Git never starts in, or on, an unproven checkout")
                    self.assertNotIn(str(aside / ".git"), opened)
                    self.assertNotIn(str(secret), opened)
                    refused = asked if entry == "question" else message
                    self.assertIn(aside.name, refused or "")
                    if entry == "lease":
                        self.assertFalse(ok)
                    self.assertEqual(self._registrations(self.BRANCH), [str(worktree)])
                    self.assertIn(self.EXPANDING_PATTERN, self._sparse_file(worktree).read_text(encoding="utf-8").split())
                    self.assertNotIn("worker_worktree_rebuilt", [event.get("type") for event in self.logs])


    def test_no_git_runs_at_the_task_path_before_its_link_is_proven(self) -> None:
        for entry in ("question", "lease"):
            with self.subTest(entry=entry):
                self.setUp()
                home = Path(self.tmp.name) / "worktrees" / "pantheon" / self.TASK.lower()
                secret = Path(self.tmp.name) / "protected-body.txt"
                admin = Path(self._out(self.checkout, "rev-parse", "--path-format=absolute", "--git-common-dir"))
                secret.write_text(f"gitdir: {admin / 'worktrees' / home.name}\n", encoding="utf-8")
                home.mkdir(parents=True)
                os.link(secret, home / ".git")
                # What the question leaves alone, read without Git, which may not open this link either.
                footprint = mock.patch.object(self, "_footprint", side_effect=lambda _task, home=home: sorted(os.listdir(home)))
                with footprint, self._git_runs() as ran, self._recorded_opens() as opened:
                    asked, ok, message = self._lease(ask=entry == "question", take=entry == "lease")
                inside = [args for args, cwd in ran if Path(cwd) == home or str(home) in args]
                self.assertEqual(inside, [], "Git never starts in, or on, an unproven checkout")
                self.assertNotIn(str(home / ".git"), opened)
                self.assertNotIn(str(secret), opened)
                refused = asked if entry == "question" else message
                self.assertIn(f"registration_unproven: {home}", refused or "")
                if entry == "lease":
                    self.assertFalse(ok)
                self.assertEqual(sorted(path.name for path in home.iterdir()), [".git"])
                self.assertEqual(self._registrations(self.BRANCH), [])


class CrossRepoSparseDisabledRecoveryTests(unittest.TestCase):
    """Cross-repo review handoff recovery when ``core.sparseCheckout`` is disabled.

    Mirrors ``SparseDriftRebuildTests`` across a primary ``pantheon`` checkout
    and a separate ``oday_data_platform`` repository whose tracked tree holds
    protected-domain entries under ``tests/sources/``.
    """

    TASK = "XREPO-SPARSE-001"
    BRANCH = "task/XREPO-SPARSE-001"
    REPO_ID = "oday_data_platform"
    REPO_SLUG = "oday-data-platform"
    REPO_NAME = "alfloop-dev/oday-data-platform"
    BODY = "tests/sources/test_source_acquisition_status.py"
    ASSET = "tests/sources/test_listing_production_asset.py"
    DISABLED_REFUSAL = worktree_cleanliness.SPARSE_CHECKOUT_DISABLED
    body_text = "synthetic source test\n"
    asset_text = "synthetic production asset test\n"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="xrepo-sparse-disabled-")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / "gitconfig").write_text(
            "[user]\n\tname = Test\n\temail = test@example.invalid\n", encoding="utf-8"
        )
        env = mock.patch.dict(
            os.environ, {"GIT_CONFIG_GLOBAL": str(root / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"}
        )
        env.start()
        self.addCleanup(env.stop)

        self.primary_origin, primary_seed, self.primary_checkout = (
            root / "pantheon-origin.git",
            root / "pantheon-seed",
            root / "pantheon-checkout",
        )
        self._init_repo(
            self.primary_origin,
            primary_seed,
            self.primary_checkout,
            {"README.md": "primary\n"},
        )
        self.origin, xrepo_seed, self.checkout = (
            root / "alfloop-dev" / "oday-data-platform.git",
            root / "oday-seed",
            root / "oday-checkout",
        )
        self.base = self._init_repo(
            self.origin,
            xrepo_seed,
            self.checkout,
            {
                "README.md": "data platform\n",
                ".gitignore": (
                    "__pycache__/\n.pytest_cache/\n.ruff_cache/\n"
                    "*.json.lock\n.odp_data/\n*.sqlite3\n.env\n"
                ),
                "pkg/mod.py": "VALUE = 1\n",
                self.BODY: self.body_text,
                self.ASSET: self.asset_text,
            },
        )
        self.state: dict = {}
        self.logs: list[dict] = []
        self.record_fields: dict = {
            "repository": self.REPO_NAME,
            "branch": self.BRANCH,
            "base_branch": "dev",
        }
        self.seeds: tuple[str, ...] | None = None

    @classmethod
    def _init_repo(cls, origin: Path, seed: Path, checkout: Path, files: dict[str, str]) -> str:
        parent = checkout.parent
        origin.parent.mkdir(parents=True, exist_ok=True)
        cls._git(parent, "init", "--bare", str(origin))
        cls._git(parent, "init", "-b", "dev", str(seed))
        for rel, body in files.items():
            target = seed / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body, encoding="utf-8")
        cls._git(seed, "add", ".")
        cls._git(seed, "commit", "-m", "base")
        cls._git(seed, "remote", "add", "origin", str(origin))
        cls._git(seed, "push", "-u", "origin", "dev")
        base_sha = cls._out(seed, "rev-parse", "HEAD")
        cls._git(parent, "clone", "--branch", "dev", str(origin), str(checkout))
        return base_sha

    @staticmethod
    def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, check=True)

    @classmethod
    def _out(cls, cwd: Path, *args: str) -> str:
        return cls._git(cwd, *args).stdout.strip()

    def _config(self) -> dict:
        root = Path(self.tmp.name)
        return {
            "paths": {
                "status_file": str(root / "ai-status.json"),
                "activity_log": str(root / "activity.jsonl"),
            },
            "branch_workflow": {"task_branch_prefix": "task/", "dev_branch": "dev"},
            "coordination": {
                "repositories": {
                    "pantheon": {
                        "repo": None,
                        "local_path": str(self.primary_checkout),
                        "default_branch": "dev",
                    },
                    self.REPO_ID: {
                        "repo": self.REPO_NAME,
                        "local_path": str(self.checkout),
                        "default_branch": "dev",
                    },
                }
            },
            "worker_worktrees": {"root": str(root / "worktrees")},
        }

    def _worktree_path(self, task_id: str | None = None, repo_slug: str | None = None) -> Path:
        slug = repo_slug or self.REPO_SLUG
        tid = (task_id or self.TASK).lower().replace("_", "-")
        return Path(self.tmp.name) / "worktrees" / slug / tid

    def _sparse_file(self, worktree: Path) -> Path:
        return Path(self._out(worktree, "rev-parse", "--path-format=absolute", "--git-path", "info/sparse-checkout"))

    def _config_worktree_file(self, worktree: Path) -> Path:
        return Path(self._out(worktree, "rev-parse", "--path-format=absolute", "--git-path", "config.worktree"))

    def _registrations(self, branch: str, repo_root: Path | None = None) -> list[str]:
        records = worker_workspace._git_worktree_records(repo_root or self.checkout)
        return [r["worktree"] for r in records if r.get("branch") == f"refs/heads/{branch}"]

    def _retained(self, repo_slug: str | None = None) -> list[Path]:
        return sorted((Path(self.tmp.name) / "worktrees" / (repo_slug or self.REPO_SLUG)).glob("*.retained_*"))

    def _footprint(self, task_id: str | None = None, repo_root: Path | None = None, repo_slug: str | None = None) -> tuple:
        repo = repo_root or self.checkout
        records = self._out(repo, "worktree", "list", "--porcelain")
        refs = self._out(repo, "for-each-ref")
        worktree = self._worktree_path(task_id, repo_slug)
        if not (worktree / ".git").exists():
            return records, refs, None
        git_dir = Path(self._out(worktree, "rev-parse", "--path-format=absolute", "--git-dir"))
        files = sorted(
            (str(path.relative_to(git_dir)), path.read_bytes())
            for path in git_dir.rglob("*")
            if path.is_file() and not path.is_symlink()
        )
        on_disk = sorted(str(path.relative_to(worktree)) for path in worktree.rglob("*"))
        return records, refs, files, on_disk

    def _lease(
        self,
        task_id: str | None = None,
        *,
        agent: str = "Claude",
        board: str | None = None,
        reason: str = "owned_in_progress_dispatch",
        ask: bool = True,
        take: bool = True,
        record_override: dict | None = None,
        **fields: object,
    ) -> tuple[str | None, bool, str | None]:
        task_id = task_id or self.TASK
        base_record = {"id": task_id, "owner": "Antigravity", "reviewer": "Claude", **self.record_fields}
        record = {**(record_override if record_override is not None else base_record), **fields}
        config = self._config()
        Path(config["paths"]["status_file"]).write_text(
            json.dumps({"tasks": [record]}) if board is None else board, encoding="utf-8"
        )
        request = supervisor.DeliveryRequest(
            agent_id=agent.lower(),
            provider=agent.lower(),
            delivery_mode=agent.lower(),
            message="wake",
            task_id=task_id,
            reason=reason,
            context_files=list(self.seeds or ()),
            metadata={"task": record},
        )
        asked, ok, message = None, False, None
        repo_root = (
            self.primary_checkout
            if record.get("repository") is None
            else self.checkout
        )
        repo_slug = "pantheon" if repo_root == self.primary_checkout else self.REPO_SLUG
        with (
            mock.patch.object(supervisor, "materialize_worker_context_files", return_value=[])
            if self.seeds is None
            else contextlib.nullcontext(),
            mock.patch.object(supervisor, "write_activity_log", side_effect=lambda _c, event: self.logs.append(event)),
        ):
            if ask:
                before = self._footprint(task_id, repo_root, repo_slug)
                state_before = json.dumps(self.state, sort_keys=True)
                asked = worker_workspace.worker_workspace_lease_refusal(
                    config, self.state, request, target_agent=agent
                )
                self.assertEqual(self._footprint(task_id, repo_root, repo_slug), before)
                self.assertEqual(json.dumps(self.state, sort_keys=True), state_before)
            if take:
                ok, message = supervisor.prepare_worker_workspace(
                    config, self.state, request, queue_event_id="event", target_agent=agent, base_cache={}
                )
        return asked, ok, message

    def _pushed_cross_repo_checkout(self) -> tuple[Path, str]:
        asked, ok, message = self._lease(agent="Antigravity")
        self.assertIsNone(asked)
        self.assertTrue(ok, message)
        worktree = Path(self.state["worker_worktrees"]["leases"][self.TASK]["path"])
        self.assertEqual(worktree, self._worktree_path())
        (worktree / "deliverable.txt").write_text("cross-repo readiness\n", encoding="utf-8")
        self._git(worktree, "add", "deliverable.txt")
        self._git(worktree, "commit", "-m", "cross-repo candidate")
        self._git(worktree, "push", "-u", "origin", self.BRANCH)
        head = self._out(worktree, "rev-parse", "HEAD")
        self.assertFalse(os.path.lexists(worktree / self.BODY))
        self.assertFalse(os.path.lexists(worktree / self.ASSET))
        return worktree, head

    def _disable_sparse(self, worktree: Path) -> None:
        standard = list(worktree_cleanliness.protected_body_sparse_patterns())
        self.assertEqual(self._sparse_file(worktree).read_text(encoding="utf-8").split(), standard)
        self._git(worktree, "config", "--worktree", "core.sparseCheckout", "false")
        self.assertEqual(self._out(worktree, "config", "--worktree", "core.sparseCheckout"), "false")
        self.assertEqual(self._out(worktree, "config", "--worktree", "core.sparseCheckoutCone"), "false")
        self.assertEqual(self._sparse_file(worktree).read_text(encoding="utf-8").split(), standard)
        self.assertFalse(os.path.lexists(worktree / self.BODY))
        self.assertFalse(os.path.lexists(worktree / self.ASSET))
        self.assertEqual(self._out(worktree, "ls-files", "-t", "--", self.BODY).split()[0], "S")
        self.assertEqual(self._out(worktree, "ls-files", "-t", "--", self.ASSET).split()[0], "S")
        self.assertEqual(
            worktree_cleanliness.protected_body_checkout_refusal(worktree),
            self.DISABLED_REFUSAL,
        )

    def _disable_sparse_and_materialize(self, worktree: Path) -> None:
        standard = list(worktree_cleanliness.protected_body_sparse_patterns())
        self.assertEqual(self._sparse_file(worktree).read_text(encoding="utf-8").split(), standard)
        self._git(worktree, "sparse-checkout", "disable")
        self.assertEqual(self._out(worktree, "config", "--worktree", "core.sparseCheckout"), "false")
        self.assertTrue((worktree / self.BODY).is_file())
        self.assertTrue((worktree / self.ASSET).is_file())
        # Keep the index newer than working files so index-stat proof alone would accept them.
        time.sleep(0.05)
        self._git(worktree, "update-index", "--really-refresh")
        refusal = worktree_cleanliness.protected_body_checkout_refusal(worktree)
        self.assertIsNotNone(refusal)
        self.assertIn(self.DISABLED_REFUSAL, refusal)
        self.assertIn("protected_body_materialized", refusal)
        self.assertNotIn(refusal, worktree_cleanliness.REBUILDABLE_SPARSE_REFUSALS)

    def _assert_rebuilt(self, worktree: Path, head: str) -> None:
        self.assertEqual(self._out(worktree, "symbolic-ref", "HEAD"), f"refs/heads/{self.BRANCH}")
        self.assertEqual(self._out(worktree, "rev-parse", "HEAD"), head)
        self.assertEqual(self._out(self.checkout, "rev-parse", f"refs/heads/{self.BRANCH}"), head)
        self.assertEqual(self._out(worktree, "config", "--worktree", "core.sparseCheckout"), "true")
        self.assertEqual(self._out(worktree, "config", "--worktree", "core.sparseCheckoutCone"), "false")
        self.assertEqual(
            self._sparse_file(worktree).read_text(encoding="utf-8").split(),
            list(worktree_cleanliness.protected_body_sparse_patterns()),
        )
        self.assertFalse(os.path.lexists(worktree / self.BODY))
        self.assertFalse(os.path.lexists(worktree / self.ASSET))
        self.assertEqual(self._out(worktree, "ls-files", "-t", "--", self.BODY).split()[0], "S")
        self.assertEqual(self._out(worktree, "ls-files", "-t", "--", self.ASSET).split()[0], "S")
        self.assertIsNone(worktree_cleanliness.protected_body_checkout_refusal(worktree, require_sparse=True))
        self.assertEqual((worktree / "deliverable.txt").read_text(encoding="utf-8"), "cross-repo readiness\n")

    def test_clean_pushed_cross_repo_review_recovers_once_when_sparse_disabled(self) -> None:
        worktree, head = self._pushed_cross_repo_checkout()
        self._disable_sparse(worktree)
        inode = worktree.stat().st_ino
        before_patterns = worktree_cleanliness.protected_body_sparse_patterns()

        for round_number in (1, 2, 3):
            asked, ok, message = self._lease(
                agent="Claude",
                reason=supervisor.REASON_REVIEW_READY,
                review_submission={"remote_sha": head},
            )
            self.assertIsNone(asked, f"round {round_number} preflight refused: {asked}")
            self.assertTrue(ok, f"round {round_number} lease failed: {message}")
            self._assert_rebuilt(worktree, head)

        rebuilt = [event for event in self.logs if event.get("type") == "worker_worktree_rebuilt"]
        self.assertEqual(len(rebuilt), 1)
        (retained,) = self._retained()
        self.assertEqual(retained.stat().st_ino, inode)
        self.assertIsNone(worker_workspace._attached_branch(retained))
        self.assertEqual(self._out(retained, "rev-parse", "HEAD"), head)
        self.assertEqual(self._out(retained, "config", "--worktree", "core.sparseCheckout"), "false")
        self.assertFalse(os.path.lexists(retained / self.BODY))
        self.assertFalse(os.path.lexists(retained / self.ASSET))
        self.assertEqual(worktree_cleanliness.protected_body_sparse_patterns(), before_patterns)
        self.assertEqual(self._registrations(self.BRANCH), [str(worktree)])

    @contextlib.contextmanager
    def _recorded_opens(self):
        opened: list[str] = []
        real_open = open

        def recording_open(file, *a, **kw):
            opened.append(str(file))
            return real_open(file, *a, **kw)

        with (
            mock.patch("builtins.open", side_effect=recording_open),
            mock.patch("io.open", side_effect=recording_open),
        ):
            yield opened

    def _assert_kept(
        self,
        worktree: Path,
        head: str,
        refusal: str,
        *,
        expect_disabled_prefix: bool = True,
        expect_body_present: bool = False,
        expected_body: str | None = None,
        expected_sparse_flag: str = "false",
        expected_branch: str | None = None,
    ) -> None:
        for round_number in (1, 2):
            asked, ok, message = self._lease(
                agent="Claude",
                reason=supervisor.REASON_REVIEW_READY,
                review_submission={"remote_sha": head},
            )
            if expect_disabled_prefix:
                self.assertIn(self.DISABLED_REFUSAL, asked or "", f"round {round_number}: {asked}")
            self.assertIn(refusal, asked or "", f"round {round_number}: {asked}")
            self.assertFalse(ok, f"round {round_number}: {message}")
            if expect_disabled_prefix:
                self.assertIn(self.DISABLED_REFUSAL, message or "", f"round {round_number}: {message}")
            self.assertIn(refusal, message or "", f"round {round_number}: {message}")
        self.assertEqual(self._registrations(expected_branch or self.BRANCH), [str(worktree)])
        self.assertEqual(self._retained(), [], "nothing was moved")
        self.assertNotIn("worker_worktree_rebuilt", [event.get("type") for event in self.logs])
        if expected_sparse_flag is not None:
            self.assertEqual(self._out(worktree, "config", "--worktree", "core.sparseCheckout"), expected_sparse_flag)
        if expect_body_present:
            self.assertEqual(
                (worktree / self.BODY).read_text(encoding="utf-8"),
                self.body_text if expected_body is None else expected_body,
            )

    def test_preflight_proof_reads_no_tracked_or_protected_file_when_sparse_disabled(self) -> None:
        worktree, head = self._pushed_cross_repo_checkout()
        self._disable_sparse(worktree)
        commands: list[list[str]] = []
        stdin: list[bytes] = []
        real_run = subprocess.run

        def recording_run(args, *a, **kw):
            commands.append([str(arg) for arg in args])
            if isinstance(kw.get("input"), bytes | str):
                stdin.append(kw["input"] if isinstance(kw["input"], bytes) else kw["input"].encode())
            return real_run(args, *a, **kw)

        config = self._config()
        record = {
            "id": self.TASK,
            "owner": "Antigravity",
            "reviewer": "Claude",
            **self.record_fields,
            "review_submission": {"remote_sha": head},
        }
        Path(config["paths"]["status_file"]).write_text(json.dumps({"tasks": [record]}), encoding="utf-8")
        request = supervisor.DeliveryRequest(
            agent_id="claude",
            provider="claude",
            delivery_mode="claude",
            message="wake",
            task_id=self.TASK,
            reason=supervisor.REASON_REVIEW_READY,
            metadata={"task": record},
        )
        target, refusal, _ = worker_workspace._resolve_worker_lease_target(
            config, request, worker_workspace.worker_worktree_settings(config)
        )
        self.assertIsNone(refusal)
        assert target is not None
        with mock.patch("subprocess.run", side_effect=recording_run), self._recorded_opens() as opened:
            proof = worker_workspace._drift_rebuild_preflight(
                config, self.state, target, worktree, self.base, ()
            )

        self.assertIsNone(proof.refusal)
        self.assertEqual(proof.head, head)
        readers = {
            "status", "diff", "diff-files", "diff-index", "cat-file",
            "show", "update-index", "add", "grep", "hash-object",
        }
        self.assertEqual([c for c in commands if c[:1] == ["git"] and readers & set(c[1:3])], [])
        self.assertTrue(all(b"tests/sources" not in data for data in stdin), stdin)
        inside = [p for p in opened if p.startswith(f"{worktree}/") and not p.startswith(f"{worktree}/.git")]
        self.assertEqual(inside, [])
        self.assertFalse(os.path.lexists(worktree / self.BODY))
        self.assertFalse(os.path.lexists(worktree / self.ASSET))

    def test_normal_multi_repo_dispatch_coexists_with_sparse_disabled_recovery(self) -> None:
        worktree, head = self._pushed_cross_repo_checkout()
        self._disable_sparse(worktree)

        second_xrepo = {
            "id": "XREPO-NORMAL-002",
            "owner": "Antigravity",
            "reviewer": "Claude",
            "repository": self.REPO_NAME,
            "branch": "task/XREPO-NORMAL-002",
            "base_branch": "dev",
        }
        primary_task = {
            "id": "PRIMARY-NORMAL-003",
            "owner": "Antigravity",
            "reviewer": "Claude",
            "repository": None,
            "branch": "task/PRIMARY-NORMAL-003",
            "base_branch": "dev",
        }
        first_task = {
            "id": self.TASK,
            "owner": "Antigravity",
            "reviewer": "Claude",
            **self.record_fields,
            "review_submission": {"remote_sha": head},
        }
        config = self._config()
        Path(config["paths"]["status_file"]).write_text(
            json.dumps({"tasks": [first_task, second_xrepo, primary_task]}), encoding="utf-8"
        )
        with (
            mock.patch.object(supervisor, "materialize_worker_context_files", return_value=[]),
            mock.patch.object(supervisor, "write_activity_log", side_effect=lambda _c, event: self.logs.append(event)),
        ):
            for rec, agent, reason in (
                (second_xrepo, "Antigravity", "owned_in_progress_dispatch"),
                (primary_task, "Antigravity", "owned_in_progress_dispatch"),
                (first_task, "Claude", supervisor.REASON_REVIEW_READY),
            ):
                req = supervisor.DeliveryRequest(
                    agent_id=agent.lower(),
                    provider=agent.lower(),
                    delivery_mode=agent.lower(),
                    message="wake",
                    task_id=rec["id"],
                    reason=reason,
                    metadata={"task": rec},
                )
                self.assertIsNone(
                    worker_workspace.worker_workspace_lease_refusal(config, self.state, req, target_agent=agent)
                )
                ok, msg = supervisor.prepare_worker_workspace(
                    config, self.state, req, queue_event_id="event", target_agent=agent, base_cache={}
                )
                self.assertTrue(ok, f"{rec['id']}: {msg}")

        self._assert_rebuilt(worktree, head)
        wt2 = Path(self.state["worker_worktrees"]["leases"]["XREPO-NORMAL-002"]["path"])
        wt3 = Path(self.state["worker_worktrees"]["leases"]["PRIMARY-NORMAL-003"]["path"])
        self.assertEqual(wt2, self._worktree_path("XREPO-NORMAL-002", self.REPO_SLUG))
        self.assertEqual(wt3, self._worktree_path("PRIMARY-NORMAL-003", "pantheon"))
        self.assertIsNone(worktree_cleanliness.protected_body_checkout_refusal(wt2, require_sparse=True))
        self.assertIsNone(worktree_cleanliness.protected_body_checkout_refusal(wt3, require_sparse=True))
        self.assertEqual(len(self._retained(self.REPO_SLUG)), 1)
        self.assertEqual(self._retained("pantheon"), [])

    def test_refuses_unpushed_and_never_pushed_when_sparse_disabled(self) -> None:
        with self.subTest("unpushed commit"):
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            (worktree / "later.txt").write_text("local only\n", encoding="utf-8")
            self._git(worktree, "add", "later.txt")
            self._git(worktree, "commit", "-m", "unpushed")
            time.sleep(0.05)
            self._git(worktree, "update-index", "--really-refresh")
            self._assert_kept(worktree, head, f"is not the pushed origin/{self.BRANCH}")

        with self.subTest("unpushed commit matching review sha"):
            self.setUp()
            worktree, _ = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            (worktree / "later.txt").write_text("local only\n", encoding="utf-8")
            self._git(worktree, "add", "later.txt")
            self._git(worktree, "commit", "-m", "unpushed")
            local_head = self._out(worktree, "rev-parse", "HEAD")
            time.sleep(0.05)
            self._git(worktree, "update-index", "--really-refresh")
            self._assert_kept(worktree, local_head, f"is not the pushed origin/{self.BRANCH}")

        with self.subTest("branch never pushed"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            self._git(self.checkout, "update-ref", "-d", f"refs/remotes/origin/{self.BRANCH}")
            self._assert_kept(worktree, head, "has never been pushed")

    def test_refuses_unsaved_modifications_when_sparse_disabled(self) -> None:
        cases = {
            "dirty tracked": (
                lambda w: (w / "README.md").write_text("edited\n", encoding="utf-8"),
                "tracked file README.md cannot be proven unchanged without reading it",
            ),
            "staged change": (
                lambda w: ((w / "staged.txt").write_text("staged\n", encoding="utf-8"), self._git(w, "add", "staged.txt")),
                "uncommitted index change at staged.txt",
            ),
            "untracked file": (
                lambda w: (w / "wip.txt").write_text("unsaved\n", encoding="utf-8"),
                "untracked content wip.txt",
            ),
            "racily clean tracked": (
                lambda w: os.utime(w / "README.md"),
                "tracked file README.md cannot be proven unchanged without reading it",
            ),
        }
        for label, (mutate, expected) in cases.items():
            with self.subTest(label):
                self.setUp()
                worktree, head = self._pushed_cross_repo_checkout()
                self._disable_sparse(worktree)
                mutate(worktree)
                self._assert_kept(worktree, head, expected)

    def test_refuses_protected_content_when_sparse_disabled(self) -> None:
        with self.subTest("materialized tracked domain body via git sparse-checkout disable"):
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse_and_materialize(worktree)
            with (
                mock.patch.object(worker_workspace, "_rebuild_drifted_worker_worktree") as mock_rebuild,
                self._recorded_opens() as opened,
            ):
                self._assert_kept(worktree, head, "protected_body_materialized")
                mock_rebuild.assert_not_called()
            self.assertNotIn(str(worktree / self.BODY), opened)
            self.assertNotIn(str(worktree / self.ASSET), opened)
            self.assertEqual((worktree / self.BODY).read_text(encoding="utf-8"), self.body_text)

        with self.subTest("recreated unmodified tracked domain body"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            body_path = worktree / self.BODY
            body_path.parent.mkdir(parents=True, exist_ok=True)
            body_path.write_text(self.body_text, encoding="utf-8")
            with self._recorded_opens() as opened:
                self._assert_kept(worktree, head, f"protected_body_present: {self.BODY}")
            self.assertNotIn(str(body_path), opened)
            self.assertEqual(body_path.read_text(encoding="utf-8"), self.body_text)

        with self.subTest("recreated modified tracked domain body unopened"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            edited = self.body_text + "edited\n"
            body_path = worktree / self.BODY
            body_path.parent.mkdir(parents=True, exist_ok=True)
            body_path.write_text(edited, encoding="utf-8")
            with self._recorded_opens() as opened:
                self._assert_kept(worktree, head, f"protected_body_present: {self.BODY}")
            self.assertNotIn(str(body_path), opened)
            self.assertEqual(body_path.read_text(encoding="utf-8"), edited)

        with self.subTest("untracked domain entry"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            extra = worktree / "tests" / "sources" / "extra.txt"
            extra.parent.mkdir(parents=True, exist_ok=True)
            extra.write_text("protected extra\n", encoding="utf-8")
            with self._recorded_opens() as opened:
                self._assert_kept(worktree, head, "untracked domain content")
            self.assertNotIn(str(extra), opened)

        with self.subTest("symlink ancestor above protected domain"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            outside = Path(self.tmp.name) / "outside-domain"
            outside.mkdir(exist_ok=True)
            alias = worktree / "tests" / "sources"
            alias.parent.mkdir(parents=True, exist_ok=True)
            alias.symlink_to(outside, target_is_directory=True)
            with self._recorded_opens() as opened:
                self._assert_kept(worktree, head, "symlink above")
            self.assertNotIn(str(alias), opened)

        with self.subTest("untracked task protected_paths entry unopened"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            secret_rel = ".orchestrator/held.lock"
            secret = worktree / secret_rel
            secret.parent.mkdir(parents=True, exist_ok=True)
            secret.write_bytes(b"")
            self.record_fields = {**self.record_fields, "protected_paths": [secret_rel]}
            with self._recorded_opens() as opened:
                self._assert_kept(worktree, head, f"untracked protected entry {secret_rel}")
            self.assertNotIn(str(secret), opened)

    def test_refuses_unknown_identity_when_sparse_disabled(self) -> None:
        with self.subTest("unreadable canonical board"):
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            for board in ("{ not json", json.dumps({"tasks": []})):
                asked, ok, message = self._lease(
                    agent="Claude",
                    board=board,
                    reason=supervisor.REASON_REVIEW_READY,
                    review_submission={"remote_sha": head},
                )
                expected = f"canonical task record for {self.TASK} is unavailable"
                self.assertIn(expected, asked or "")
                self.assertFalse(ok)
                self.assertIn(expected, message or "")
            self.assertEqual(self._retained(), [])

        with self.subTest("wrong branch"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            self._git(worktree, "checkout", "-b", "task/OTHER-BRANCH")
            self._assert_kept(
                worktree,
                head,
                f"rebuild_refused: HEAD is not attached to {self.BRANCH}",
                expected_branch="task/OTHER-BRANCH",
            )

        with self.subTest("non-managed path"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            stray = Path(self.tmp.name) / "stray-checkout"
            self._git(self.checkout, "worktree", "move", str(worktree), str(stray))
            asked, ok, message = self._lease(
                agent="Claude",
                reason=supervisor.REASON_REVIEW_READY,
                review_submission={"remote_sha": head},
            )
            self.assertIn(self.DISABLED_REFUSAL, asked or "")
            self.assertIn("is not this task's managed checkout", asked or "")
            self.assertFalse(ok)
            self.assertIn("is not this task's managed checkout", message or "")
            self.assertEqual(self._retained(), [])

    def test_refuses_in_flight_process_and_git_locks_when_sparse_disabled(self) -> None:
        with self.subTest("active worker"):
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            self.state["workers"] = {"claude-1": {"status": "running", "workspace_path": str(worktree)}}
            self._assert_kept(worktree, head, "active worker claude-1 holds this checkout")

        with self.subTest("live process inside checkout"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=worktree)
            self.addCleanup(proc.wait)
            self.addCleanup(proc.kill)
            self._assert_kept(worktree, head, f"checkout in use (pid {proc.pid} working inside it)")

        with self.subTest("HEAD.lock"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            Path(self._out(worktree, "rev-parse", "--path-format=absolute", "--git-path", "HEAD.lock")).touch()
            self._assert_kept(worktree, head, "git_lock_held: HEAD.lock")

        with self.subTest("index.lock"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            Path(self._out(worktree, "rev-parse", "--path-format=absolute", "--git-path", "index.lock")).touch()
            self._assert_kept(worktree, head, "the index is locked")

        with self.subTest("unresolved merge"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            Path(self._out(worktree, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD")).write_text(
                head + "\n", encoding="utf-8"
            )
            self._assert_kept(worktree, head, "unresolved_git_operation", expect_disabled_prefix=False)

    def test_refuses_unreadable_metadata_and_cone_mode_without_rebuilding(self) -> None:
        with self.subTest("corrupt core.sparseCheckout config"):
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            cfg = self._config_worktree_file(worktree)
            cfg.write_text("[core]\n\tsparseCheckout = notabool\n\tsparseCheckoutCone = false\n", encoding="utf-8")
            # Git refuses even rev-parse inside the corrupt worktree; verify both
            # preflight and lease fail closed without calling rebuild.
            config = self._config()
            record = {
                "id": self.TASK,
                "owner": "Antigravity",
                "reviewer": "Claude",
                **self.record_fields,
                "review_submission": {"remote_sha": head},
            }
            Path(config["paths"]["status_file"]).write_text(json.dumps({"tasks": [record]}), encoding="utf-8")
            req = supervisor.DeliveryRequest(
                agent_id="claude", provider="claude", delivery_mode="claude", message="wake",
                task_id=self.TASK, reason=supervisor.REASON_REVIEW_READY, metadata={"task": record},
            )
            with (
                mock.patch.object(supervisor, "materialize_worker_context_files", return_value=[]),
                mock.patch.object(supervisor, "write_activity_log", side_effect=lambda _c, event: self.logs.append(event)),
            ):
                for _ in (1, 2):
                    asked = worker_workspace.worker_workspace_lease_refusal(config, self.state, req, target_agent="Claude")
                    self.assertIn("not a registered worktree", asked or "")
                    self.assertNotIn(self.DISABLED_REFUSAL, asked or "")
                    ok, message = supervisor.prepare_worker_workspace(
                        config, self.state, req, queue_event_id="event", target_agent="Claude", base_cache={}
                    )
                    self.assertFalse(ok)
                    self.assertIn("not a registered worktree", message or "")
                    self.assertNotIn(self.DISABLED_REFUSAL, message or "")
            self.assertEqual(self._retained(), [])
            self.assertNotIn("worker_worktree_rebuilt", [event.get("type") for event in self.logs])

        with self.subTest("unreadable core.sparseCheckout flag"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            with mock.patch.object(worktree_cleanliness, "_git_flag", return_value=None):
                self._assert_kept(
                    worktree,
                    head,
                    "unreadable_metadata: core.sparseCheckout",
                    expect_disabled_prefix=False,
                    expected_sparse_flag=None,
                )

        with self.subTest("unreadable core.sparseCheckoutCone flag"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            real_flag = worktree_cleanliness._git_flag

            def failing_cone(cwd: Path, flag: str, _real=real_flag) -> str | None:
                return None if flag == "core.sparseCheckoutCone" else _real(cwd, flag)

            with mock.patch.object(worktree_cleanliness, "_git_flag", side_effect=failing_cone):
                self._assert_kept(
                    worktree,
                    head,
                    "unreadable_metadata: core.sparseCheckoutCone",
                    expect_disabled_prefix=False,
                )

        with self.subTest("cone mode with sparse disabled"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            self._git(worktree, "config", "--worktree", "core.sparseCheckoutCone", "true")
            self._assert_kept(
                worktree,
                head,
                "protected_body_not_excluded: sparse checkout is in cone mode",
                expect_disabled_prefix=False,
            )

        with self.subTest("invalid UTF-8 sparse patterns with sparse disabled"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            self._sparse_file(worktree).write_bytes(b"\xff\xfe\n")
            self._assert_kept(
                worktree,
                head,
                "unreadable_metadata: sparse patterns",
                expect_disabled_prefix=False,
            )

        with self.subTest("mocked unreadable sparse patterns with sparse disabled"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            with mock.patch.object(worktree_cleanliness, "_sparse_patterns", return_value=None):
                self._assert_kept(
                    worktree,
                    head,
                    "unreadable_metadata: sparse patterns",
                    expect_disabled_prefix=False,
                )

        with self.subTest("unreadable index metadata"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            with mock.patch.object(worktree_cleanliness, "_index_entries_with_stat", return_value=None):
                self._assert_kept(worktree, head, "rebuild_refused: unreadable_metadata: index")

        with self.subTest("unreadable directory"):
            if os.geteuid() == 0:
                self.skipTest("root lists every directory")
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            hidden = worktree / "hidden"
            hidden.mkdir()
            (hidden / "secret.txt").write_text("hidden\n", encoding="utf-8")
            hidden.chmod(0)
            self.addCleanup(hidden.chmod, 0o700)
            self._assert_kept(
                worktree,
                head,
                "unreadable_metadata: untracked entries",
                expect_disabled_prefix=False,
            )

    @contextlib.contextmanager
    def _recorded_all_opens(self):
        py_opened: list[str] = []
        os_opened: list[tuple[str, int | None]] = []
        real_open = open
        real_path_open = Path.open
        real_os_open = os.open

        def spy_open(file, *args, **kwargs):
            py_opened.append(str(file))
            return real_open(file, *args, **kwargs)

        def spy_path_open(path_obj, *args, **kwargs):
            py_opened.append(str(path_obj))
            return real_path_open(path_obj, *args, **kwargs)

        def spy_os_open(path, flags, *args, **kwargs):
            os_opened.append((os.fspath(path) if not isinstance(path, int) else str(path), kwargs.get("dir_fd")))
            return real_os_open(path, flags, *args, **kwargs)

        with (
            mock.patch("builtins.open", side_effect=spy_open),
            mock.patch("io.open", side_effect=spy_open),
            mock.patch.object(Path, "open", spy_path_open),
            mock.patch("os.open", side_effect=spy_os_open),
        ):
            yield py_opened, os_opened

    def _assert_refused_without_opening(
        self,
        worktree: Path,
        head: str,
        forbidden_tokens: tuple[str, ...],
        *,
        expect_refusal: str = "unreadable_metadata: sparse patterns",
        expected_sparse_flag: str = "false",
        check_retained: bool = True,
        expected_worktree_exists: bool = True,
    ) -> None:
        config = self._config()
        record = {
            "id": self.TASK,
            "owner": "Antigravity",
            "reviewer": "Claude",
            **self.record_fields,
            "review_submission": {"remote_sha": head},
        }
        Path(config["paths"]["status_file"]).write_text(json.dumps({"tasks": [record]}), encoding="utf-8")
        request = supervisor.DeliveryRequest(
            agent_id="claude",
            provider="claude",
            delivery_mode="claude",
            message="wake",
            task_id=self.TASK,
            reason=supervisor.REASON_REVIEW_READY,
            metadata={"task": record},
        )
        with (
            mock.patch.object(supervisor, "materialize_worker_context_files", return_value=[]),
            mock.patch.object(supervisor, "write_activity_log", side_effect=lambda _c, event: self.logs.append(event)),
        ):
            for round_number in (1, 2):
                with self._recorded_all_opens() as (py_opened, os_opened):
                    asked = worker_workspace.worker_workspace_lease_refusal(
                        config, self.state, request, target_agent="Claude"
                    )
                    ok, message = supervisor.prepare_worker_workspace(
                        config, self.state, request, queue_event_id="event", target_agent="Claude", base_cache={}
                    )
                self.assertIn(expect_refusal, asked or "", f"round {round_number}: {asked}")
                self.assertNotIn(self.DISABLED_REFUSAL, asked or "", f"round {round_number}: {asked}")
                self.assertFalse(ok, f"round {round_number}: {message}")
                self.assertIn(expect_refusal, message or "", f"round {round_number}: {message}")
                self.assertNotIn(self.DISABLED_REFUSAL, message or "", f"round {round_number}: {message}")
                for token in (*forbidden_tokens, "sparse-checkout"):
                    self.assertFalse(
                        any(token in path for path in py_opened),
                        f"round {round_number}: unexpected open() on {token!r}: {py_opened}",
                    )
                    self.assertFalse(
                        any(token in path for path, _fd in os_opened),
                        f"round {round_number}: unexpected os.open() on {token!r}: {os_opened}",
                    )
        self.assertEqual(self._registrations(self.BRANCH), [str(worktree)])
        if check_retained:
            self.assertEqual(self._retained(), [], "nothing was moved")
        self.assertEqual(worktree.exists(), expected_worktree_exists)
        self.assertNotIn("worker_worktree_rebuilt", [event.get("type") for event in self.logs])
        self.assertEqual(self._out(worktree, "config", "--worktree", "core.sparseCheckout"), expected_sparse_flag)

    def test_refuses_unsafe_sparse_pattern_file_without_reading_protected_body(self) -> None:
        with self.subTest("sparse=false: symlink to protected body"):
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            secret = Path(self.tmp.name) / "tests" / "sources" / "secret_body.py"
            secret.parent.mkdir(parents=True, exist_ok=True)
            secret.write_text("SYNTHETIC_PROTECTED_SECRET\n", encoding="utf-8")
            sparse = self._sparse_file(worktree)
            sparse.unlink()
            sparse.symlink_to(secret)
            self._assert_refused_without_opening(worktree, head, (str(secret), "secret_body.py"))

        with self.subTest("sparse=true: symlink to protected body"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            secret = Path(self.tmp.name) / "tests" / "sources" / "secret_body_true.py"
            secret.parent.mkdir(parents=True, exist_ok=True)
            secret.write_text("SYNTHETIC_PROTECTED_SECRET_TRUE\n", encoding="utf-8")
            sparse = self._sparse_file(worktree)
            sparse.unlink()
            sparse.symlink_to(secret)
            self._assert_refused_without_opening(
                worktree, head, (str(secret), "secret_body_true.py"), expected_sparse_flag="true"
            )

        with self.subTest("sparse=false: dangling symlink to absent protected body"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            absent = worktree / self.BODY
            self.assertFalse(os.path.lexists(absent))
            sparse = self._sparse_file(worktree)
            sparse.unlink()
            sparse.symlink_to(absent)
            self._assert_refused_without_opening(worktree, head, (self.BODY,))

        with self.subTest("sparse=false: info parent symlink"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            redirect = Path(self.tmp.name) / "redirect-info"
            redirect.mkdir()
            (redirect / "sparse-checkout").write_text("SYNTHETIC_REDIRECT_BODY\n", encoding="utf-8")
            info_dir = self._sparse_file(worktree).parent
            shutil.rmtree(info_dir)
            info_dir.symlink_to(redirect, target_is_directory=True)
            self._assert_refused_without_opening(worktree, head, (str(redirect), "redirect-info"))

        with self.subTest("sparse=false: hard link to protected body"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            secret = Path(self.tmp.name) / "tests" / "sources" / "hardlink_body.py"
            secret.parent.mkdir(parents=True, exist_ok=True)
            secret.write_text("SYNTHETIC_HARDLINK_SECRET\n", encoding="utf-8")
            sparse = self._sparse_file(worktree)
            sparse.unlink()
            os.link(secret, sparse)
            self._assert_refused_without_opening(worktree, head, (str(secret), "hardlink_body.py"))

        with self.subTest("sparse=false: FIFO"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            sparse = self._sparse_file(worktree)
            sparse.unlink()
            os.mkfifo(sparse)
            self._assert_refused_without_opening(worktree, head, ())

        with self.subTest("sparse=false: interrupted aside checkout symlink to protected body"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            secret = Path(self.tmp.name) / "tests" / "sources" / "aside_secret.py"
            secret.parent.mkdir(parents=True, exist_ok=True)
            secret.write_text("SYNTHETIC_ASIDE_SECRET\n", encoding="utf-8")
            sparse = self._sparse_file(worktree)
            sparse.unlink()
            sparse.symlink_to(secret)
            aside = worktree.with_name(f"{worktree.name}.retained_20261226T000000000000Z")
            self._git(self.checkout, "worktree", "move", str(worktree), str(aside))
            self._assert_refused_without_opening(
                aside,
                head,
                (str(secret), "aside_secret.py"),
                check_retained=False,
                expected_worktree_exists=True,
            )
            self.assertFalse(worktree.exists())
            self.assertEqual(self._out(aside, "symbolic-ref", "HEAD"), f"refs/heads/{self.BRANCH}")

    def test_interrupted_rebuild_on_disabled_sparse_cross_repo_checkout(self) -> None:
        with self.subTest("clean pushed recovers once"):
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            aside = worktree.with_name(f"{worktree.name}.retained_20261226T000000000000Z")
            self._git(self.checkout, "worktree", "move", str(worktree), str(aside))

            asked, ok, message = self._lease(
                agent="Claude",
                reason=supervisor.REASON_REVIEW_READY,
                review_submission={"remote_sha": head},
            )
            self.assertIsNone(asked)
            self.assertTrue(ok, message)
            self._assert_rebuilt(worktree, head)
            self.assertIsNone(worker_workspace._attached_branch(aside))
            self.assertEqual(self._out(aside, "rev-parse", "HEAD"), head)
            self.assertEqual(self._out(aside, "config", "--worktree", "core.sparseCheckout"), "false")
            self.assertFalse(os.path.lexists(aside / self.BODY))
            self.assertFalse(os.path.lexists(aside / self.ASSET))

        with self.subTest("dirty interrupted aside checkout stays refused"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            (worktree / "wip.txt").write_text("unsaved\n", encoding="utf-8")
            aside = worktree.with_name(f"{worktree.name}.retained_20261226T000000000000Z")
            self._git(self.checkout, "worktree", "move", str(worktree), str(aside))

            asked, ok, message = self._lease(
                agent="Claude",
                reason=supervisor.REASON_REVIEW_READY,
                review_submission={"remote_sha": head},
            )
            self.assertIn("untracked content wip.txt", asked or "")
            self.assertFalse(ok)
            self.assertIn("untracked content wip.txt", message or "")
            self.assertFalse(worktree.exists())
            self.assertEqual((aside / "wip.txt").read_text(encoding="utf-8"), "unsaved\n")
            self.assertEqual(self._out(aside, "symbolic-ref", "HEAD"), f"refs/heads/{self.BRANCH}")

        with self.subTest("materialized interrupted aside checkout stays refused"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse_and_materialize(worktree)
            aside = worktree.with_name(f"{worktree.name}.retained_20261226T000000000000Z")
            self._git(self.checkout, "worktree", "move", str(worktree), str(aside))

            asked, ok, message = self._lease(
                agent="Claude",
                reason=supervisor.REASON_REVIEW_READY,
                review_submission={"remote_sha": head},
            )
            self.assertIn("protected_body_materialized", asked or "")
            self.assertFalse(ok)
            self.assertIn("protected_body_materialized", message or "")
            self.assertFalse(worktree.exists())
            self.assertEqual((aside / self.BODY).read_text(encoding="utf-8"), self.body_text)
            self.assertEqual(self._out(aside, "symbolic-ref", "HEAD"), f"refs/heads/{self.BRANCH}")

    @contextlib.contextmanager
    def _watch_kernel_file_opens(self, paths: tuple[Path, ...] | list[Path]):
        """Observe kernel IN_OPEN/IN_ACCESS events across Python and child processes."""
        if sys.platform != "linux":
            self.skipTest("inotify kernel file-access checks require Linux")
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        in_access = 0x00000001
        in_open = 0x00000020
        ifd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if ifd < 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
        wd_to_path: dict[int, str] = {}
        events: list[tuple[str, int]] = []
        try:
            for path in paths:
                wd = libc.inotify_add_watch(ifd, os.fsencode(path), in_open | in_access)
                if wd < 0:
                    err = ctypes.get_errno()
                    raise OSError(err, f"inotify_add_watch failed for {path}: {os.strerror(err)}")
                wd_to_path[wd] = str(path)
            yield events
        finally:
            try:
                while True:
                    ready, _, _ = select.select([ifd], [], [], 0.0)
                    if not ready:
                        break
                    try:
                        data = os.read(ifd, 65536)
                    except BlockingIOError:
                        break
                    if not data:
                        break
                    offset = 0
                    while offset + 16 <= len(data):
                        wd, mask, _cookie, length = struct.unpack_from("iIII", data, offset)
                        offset += 16 + length
                        if wd in wd_to_path:
                            events.append((wd_to_path[wd], mask))
            finally:
                os.close(ifd)

    def _assert_refused_without_kernel_or_git_scan(
        self,
        worktree: Path,
        head: str,
        watched: list[Path],
        *,
        expect_refusal: str,
        expected_sparse_flag: str = "false",
        check_retained: bool = True,
        expected_worktree_exists: bool = True,
    ) -> None:
        config = self._config()
        record = {
            "id": self.TASK,
            "owner": "Antigravity",
            "reviewer": "Claude",
            **self.record_fields,
            "review_submission": {"remote_sha": head},
        }
        Path(config["paths"]["status_file"]).write_text(json.dumps({"tasks": [record]}), encoding="utf-8")
        request = supervisor.DeliveryRequest(
            agent_id="claude",
            provider="claude",
            delivery_mode="claude",
            message="wake",
            task_id=self.TASK,
            reason=supervisor.REASON_REVIEW_READY,
            metadata={"task": record},
        )
        commands: list[list[str]] = []
        real_run = subprocess.run

        def spy_run(args, *a, **kw):
            commands.append([str(part) for part in args])
            return real_run(args, *a, **kw)

        with (
            mock.patch.object(supervisor, "materialize_worker_context_files", return_value=[]),
            mock.patch.object(supervisor, "write_activity_log", side_effect=lambda _c, event: self.logs.append(event)),
            mock.patch.object(worktree_cleanliness.subprocess, "run", side_effect=spy_run),
        ):
            for round_number in (1, 2):
                commands.clear()
                with (
                    self._watch_kernel_file_opens(watched) as events,
                    self._recorded_all_opens() as (py_opened, os_opened),
                ):
                    asked = worker_workspace.worker_workspace_lease_refusal(
                        config, self.state, request, target_agent="Claude"
                    )
                    ok, message = supervisor.prepare_worker_workspace(
                        config, self.state, request, queue_event_id="event", target_agent="Claude", base_cache={}
                    )
                self.assertIn(expect_refusal, asked or "", f"round {round_number}: {asked}")
                self.assertFalse(ok, f"round {round_number}: {message}")
                self.assertIn(expect_refusal, message or "", f"round {round_number}: {message}")
                if expected_sparse_flag == "false":
                    self.assertNotEqual(asked, self.DISABLED_REFUSAL, f"round {round_number}: {asked}")
                self.assertEqual(events, [], f"round {round_number}: unexpected kernel opens: {events}")
                for target in watched:
                    self.assertFalse(
                        any(str(target) in path for path in py_opened),
                        f"round {round_number}: unexpected open() on {target}: {py_opened}",
                    )
                    self.assertFalse(
                        any(str(target) in path for path, _fd in os_opened),
                        f"round {round_number}: unexpected os.open() on {target}: {os_opened}",
                    )
                self.assertEqual(
                    [cmd for cmd in commands if "--others" in cmd],
                    [],
                    f"round {round_number}: unexpected git --others: {commands}",
                )
                self.assertEqual(
                    [cmd for cmd in commands if "status" in cmd],
                    [],
                    f"round {round_number}: unexpected git status: {commands}",
                )
        self.assertEqual(self._registrations(self.BRANCH), [str(worktree)])
        if check_retained:
            self.assertEqual(self._retained(), [], "nothing was moved")
        self.assertEqual(worktree.exists(), expected_worktree_exists)
        self.assertNotIn("worker_worktree_rebuilt", [event.get("type") for event in self.logs])
        self.assertEqual(self._out(worktree, "config", "--worktree", "core.sparseCheckout"), expected_sparse_flag)

    def test_refuses_untracked_nested_git_without_subprocess_or_python_opens(self) -> None:
        with self.subTest("control: raw git ls-files --others opens tests/sources/.git"):
            control = Path(self.tmp.name) / "control-git-others"
            control.mkdir()
            self._git(control, "init", "-q")
            (control / "README.md").write_text("control\n", encoding="utf-8")
            self._git(control, "add", "README.md")
            self._git(control, "commit", "-q", "-m", "init")
            dot_git = control / "tests" / "sources" / ".git"
            dot_git.parent.mkdir(parents=True, exist_ok=True)
            dot_git.write_text("SYNTHETIC_CONTROL_SECRET\n", encoding="utf-8")
            with self._watch_kernel_file_opens([dot_git]) as events:
                subprocess.run(
                    ["git", "ls-files", "-z", "--others"], cwd=control, capture_output=True, check=True
                )
            self.assertTrue(events, "expected git ls-files --others to open tests/sources/.git")

        with self.subTest("sparse=false: tests/sources/.git regular file"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            target = worktree / "tests" / "sources" / ".git"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("SYNTHETIC_PROTECTED_GITFILE\n", encoding="utf-8")
            self._assert_refused_without_kernel_or_git_scan(
                worktree, head, [target], expect_refusal="protected_body_present"
            )

        with self.subTest("sparse=false: tests/sources/.git symlink to protected body"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            secret = Path(self.tmp.name) / "nested-symlink-secret.txt"
            secret.write_text("SYNTHETIC_SYMLINK_SECRET\n", encoding="utf-8")
            target = worktree / "tests" / "sources" / ".git"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(secret)
            self._assert_refused_without_kernel_or_git_scan(
                worktree, head, [secret], expect_refusal="protected_body_present"
            )

        with self.subTest("sparse=false: tests/sources/.git hard link to protected body"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            secret = Path(self.tmp.name) / "nested-hardlink-secret.txt"
            secret.write_text("SYNTHETIC_HARDLINK_SECRET\n", encoding="utf-8")
            target = worktree / "tests" / "sources" / ".git"
            target.parent.mkdir(parents=True, exist_ok=True)
            os.link(secret, target)
            self._assert_refused_without_kernel_or_git_scan(
                worktree, head, [secret, target], expect_refusal="protected_body_present"
            )

        with self.subTest("sparse=false: tests/sources/.git FIFO"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            target = worktree / "tests" / "sources" / ".git"
            target.parent.mkdir(parents=True, exist_ok=True)
            os.mkfifo(target)
            self._assert_refused_without_kernel_or_git_scan(
                worktree, head, [target], expect_refusal="protected_body_present"
            )

        with self.subTest("sparse=false: other/tests/sources/.git regular file"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            target = worktree / "other" / "tests" / "sources" / ".git"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("SYNTHETIC_OTHER_DOMAIN_GITFILE\n", encoding="utf-8")
            self._assert_refused_without_kernel_or_git_scan(
                worktree, head, [target], expect_refusal="protected_body_present"
            )

        with self.subTest("sparse=false: other/nested/.git symlink to protected body"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            secret = Path(self.tmp.name) / "outside-symlink-secret.txt"
            secret.write_text("SYNTHETIC_OUTSIDE_SYMLINK\n", encoding="utf-8")
            target = worktree / "other" / "nested" / ".git"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(secret)
            self._assert_refused_without_kernel_or_git_scan(
                worktree, head, [secret], expect_refusal="unreadable_metadata: untracked entries"
            )

        with self.subTest("sparse=false: other/nested/.git FIFO"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            target = worktree / "other" / "nested" / ".git"
            target.parent.mkdir(parents=True, exist_ok=True)
            os.mkfifo(target)
            self._assert_refused_without_kernel_or_git_scan(
                worktree, head, [target], expect_refusal="unreadable_metadata: untracked entries"
            )

        for kind in ("regular", "fifo"):
            with self.subTest(f"SPARSE_PATTERN_DRIFT: tests/sources/.git ({kind})"):
                self.setUp()
                worktree, head = self._pushed_cross_repo_checkout()
                self._sparse_file(worktree).write_text("/*\n", encoding="utf-8")
                target = worktree / "tests" / "sources" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                if kind == "regular":
                    target.write_text("SYNTHETIC_DRIFT_GITFILE\n", encoding="utf-8")
                else:
                    os.mkfifo(target)
                self._assert_refused_without_kernel_or_git_scan(
                    worktree,
                    head,
                    [target],
                    expect_refusal="rebuild_refused: untracked protected-domain entry tests/sources/",
                    expected_sparse_flag="true",
                )

        with self.subTest("sparse=false: interrupted aside checkout tests/sources/.git"):
            self.setUp()
            worktree, head = self._pushed_cross_repo_checkout()
            self._disable_sparse(worktree)
            target = worktree / "tests" / "sources" / ".git"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("SYNTHETIC_ASIDE_GITFILE\n", encoding="utf-8")
            aside = worktree.with_name(f"{worktree.name}.retained_20261226T000000000000Z")
            self._git(self.checkout, "worktree", "move", str(worktree), str(aside))
            aside_target = aside / "tests" / "sources" / ".git"
            self._assert_refused_without_kernel_or_git_scan(
                aside,
                head,
                [aside_target],
                expect_refusal="protected_body_present",
                check_retained=False,
                expected_worktree_exists=True,
            )
            self.assertFalse(worktree.exists())
            self.assertEqual(self._out(aside, "symbolic-ref", "HEAD"), f"refs/heads/{self.BRANCH}")

    def _init_clean_cross_repo_checkout(self, *, sparse_enabled: bool) -> tuple[Path, str]:
        self.setUp()
        root = Path(self.tmp.name)
        shutil.rmtree(self.origin)
        shutil.rmtree(self.checkout)
        clean_seed = root / "clean-oday-seed"
        self.base = self._init_repo(
            self.origin,
            clean_seed,
            self.checkout,
            {
                "README.md": "clean data platform\n",
                "pkg/mod.py": "VALUE = 1\n",
            },
        )
        asked, ok, message = self._lease(agent="Antigravity")
        self.assertIsNone(asked)
        self.assertTrue(ok, message)
        worktree = Path(self.state["worker_worktrees"]["leases"][self.TASK]["path"])
        self.assertEqual(worktree, self._worktree_path())
        (worktree / "deliverable.txt").write_text("clean cross-repo candidate\n", encoding="utf-8")
        self._git(worktree, "add", "deliverable.txt")
        self._git(worktree, "commit", "-m", "clean cross-repo candidate")
        self._git(worktree, "push", "-u", "origin", self.BRANCH)
        head = self._out(worktree, "rev-parse", "HEAD")
        if not sparse_enabled:
            self._git(worktree, "config", "--worktree", "core.sparseCheckout", "false")
        head_paths = [p for p in self._out(worktree, "ls-tree", "-r", "--name-only", "HEAD").splitlines() if p]
        index_paths = [p for p in self._out(worktree, "ls-files").splitlines() if p]
        self.assertEqual([p for p in head_paths if worktree_cleanliness.in_protected_body_domain(p)], [])
        self.assertEqual([p for p in index_paths if worktree_cleanliness.in_protected_body_domain(p)], [])
        return worktree, head

    def _ask_and_lease_watched(self, head: str, watched: list[Path]) -> tuple[str | None, bool, str | None, list]:
        """Both lease entries, with every kernel open of ``watched`` by this process or any Git child."""
        config = self._config()
        record = {
            "id": self.TASK, "owner": "Antigravity", "reviewer": "Claude",
            **self.record_fields, "review_submission": {"remote_sha": head},
        }
        Path(config["paths"]["status_file"]).write_text(json.dumps({"tasks": [record]}), encoding="utf-8")
        request = supervisor.DeliveryRequest(
            agent_id="claude", provider="claude", delivery_mode="claude", message="wake",
            task_id=self.TASK, reason=supervisor.REASON_REVIEW_READY, metadata={"task": record},
        )
        with (
            mock.patch.object(supervisor, "materialize_worker_context_files", return_value=[]),
            mock.patch.object(supervisor, "write_activity_log", side_effect=lambda _c, event: self.logs.append(event)),
            self._watch_kernel_file_opens(watched) as events,
        ):
            asked = worker_workspace.worker_workspace_lease_refusal(config, self.state, request, target_agent="Claude")
            ok, message = supervisor.prepare_worker_workspace(
                config, self.state, request, queue_event_id="event", target_agent="Claude", base_cache={}
            )
        return asked, ok, message, events

    def _assert_source_refused(self, checkout: Path, head: str, secret: Path, expected: str) -> None:
        inode, names = checkout.stat().st_ino, sorted(path.name for path in checkout.parent.iterdir())
        for round_number in (1, 2):
            asked, ok, message, events = self._ask_and_lease_watched(head, [secret])
            self.assertIn(expected, asked or "", f"round {round_number}")
            self.assertFalse(ok, f"round {round_number}: {message}")
            self.assertIn(asked or "", message or "", "both entries give the same refusal")
            self.assertEqual(events, [], f"round {round_number}: the aliased body was opened")
        self.assertEqual(sorted(path.name for path in checkout.parent.iterdir()), names, "nothing was moved")
        self.assertEqual(checkout.stat().st_ino, inode)
        self.assertNotIn("worker_worktree_rebuilt", [event.get("type") for event in self.logs])

    def _secret_copy(self, source: Path) -> Path:
        """A synthetic protected body that would still parse as the Git file it stands in for."""
        secret = Path(self.tmp.name) / "tests" / "sources" / f"secret-{source.name}.py"
        secret.parent.mkdir(parents=True, exist_ok=True)
        secret.write_bytes(source.read_bytes() if source.exists() else b"0" * 40 + b"\n")
        return secret

    def test_refuses_aliased_git_sources_before_git_opens_them(self) -> None:
        """Every file Git opens before the protected-body checks is judged without Git, in both entries."""
        worktree, head = self._pushed_cross_repo_checkout()
        self._disable_sparse(worktree)
        admin = self._config_worktree_file(worktree).parent

        with self.subTest("control: Git itself follows an aliased config.worktree"):
            source = admin / "config.worktree"
            secret, kept = self._secret_copy(source), source.read_bytes()
            source.unlink()
            source.symlink_to(secret)
            with self._watch_kernel_file_opens([secret]) as events:
                self._out(worktree, "rev-parse", "--is-inside-work-tree")
            self.assertTrue(events)
            source.unlink()
            source.write_bytes(kept)

        cases = [
            *((name, "symlink") for name in (
                "commondir", "gitdir", "HEAD", "config.worktree", "index", "info/sparse-checkout",
                "MERGE_HEAD", "sharedindex." + "0" * 40,
            )),
            *((name, "hard link") for name in ("config.worktree", "HEAD", "index")),
            ("config.worktree", "fifo"),
            ("config.worktree", "include"),
            ("config.worktree", "unreadable"),
        ]
        for name, kind in cases:
            if kind == "unreadable" and os.geteuid() == 0:
                continue
            with self.subTest(source=name, kind=kind):
                source = admin / name
                secret, kept = self._secret_copy(source), source.read_bytes() if source.exists() else None
                if kind == "include":
                    source.write_bytes((kept or b"") + f"[include]\n\tpath = {secret}\n".encode())
                elif kind == "unreadable":
                    source.chmod(0)
                else:
                    source.unlink(missing_ok=True)
                    {"symlink": source.symlink_to, "hard link": source.hardlink_to}.get(
                        kind, lambda _secret, fifo=source: os.mkfifo(fifo)
                    )(secret)
                try:
                    self._assert_source_refused(worktree, head, secret, f"registration_unproven: {worktree}")
                finally:
                    source.unlink()
                    if kept is not None:
                        source.write_bytes(kept)

        with self.subTest("the info directory is a symlink"):
            elsewhere = Path(self.tmp.name) / "elsewhere-info"
            (admin / "info").rename(elsewhere)
            (admin / "info").symlink_to(elsewhere)
            self._assert_source_refused(worktree, head, elsewhere / "sparse-checkout", "sparse patterns")
            (admin / "info").unlink()
            elsewhere.rename(admin / "info")

        with self.subTest("the branch HEAD names is an alias"):
            source = self.checkout / ".git" / "refs" / "heads" / self.BRANCH
            secret, kept = self._secret_copy(source), source.read_bytes()
            source.unlink()
            source.symlink_to(secret)
            self._assert_source_refused(worktree, head, secret, f"refs/heads/{self.BRANCH}")
            source.unlink()
            source.write_bytes(kept)

        with self.subTest("every source plain again: rebuilt once at the pushed commit"):
            for _ in range(2):
                asked, ok, message, _events = self._ask_and_lease_watched(head, [])
                self.assertIsNone(asked)
                self.assertTrue(ok, message)
                self._assert_rebuilt(worktree, head)
            self.assertEqual([event["type"] for event in self.logs].count("worker_worktree_rebuilt"), 1)
            self.assertEqual(len(self._retained()), 1)

    def test_refuses_aliased_shared_sources_of_the_registry_checkout(self) -> None:
        worktree, head = self._pushed_cross_repo_checkout()
        self._disable_sparse(worktree)
        for name in ("config", "packed-refs"):
            with self.subTest(name):
                source = self.checkout / ".git" / name
                secret, kept = self._secret_copy(source), source.read_bytes() if source.exists() else None
                source.unlink(missing_ok=True)
                source.symlink_to(secret)
                try:
                    self._assert_source_refused(worktree, head, secret, f"registration_unproven: {self.checkout}")
                finally:
                    source.unlink()
                    if kept is not None:
                        source.write_bytes(kept)
        config = self.checkout / ".git" / "config"
        kept = config.read_bytes()
        secret = self._secret_copy(config)
        for header in ("[include]", '[includeIf "gitdir:/nowhere/"]'):
            with self.subTest("an include, whatever its condition, names a protected body", header=header):
                config.write_bytes(kept + f"{header}\n\tpath = {secret}\n".encode())
                self._assert_source_refused(worktree, head, secret, "unreadable_metadata: config include")
        with self.subTest("an include of an ordinary file, or of an absent one, stays usable"):
            plain = Path(self.tmp.name) / "credentials.config"
            plain.write_text("[advice]\n\tdetachedHead = false\n", encoding="utf-8")
            config.write_bytes(
                kept + f"[include]\n\tpath = {plain}\n[include]\n\tpath = {plain}.absent\n".encode()
            )
            asked, ok, message, _events = self._ask_and_lease_watched(head, [])
            self.assertIsNone(asked)
            self.assertTrue(ok, message)
            self._assert_rebuilt(worktree, head)

    def test_refuses_aliased_config_of_an_interrupted_rebuild(self) -> None:
        worktree, head = self._pushed_cross_repo_checkout()
        self._disable_sparse(worktree)
        aside = worktree.with_name(f"{worktree.name}.retained_20261226T000000000000Z")
        self._git(self.checkout, "worktree", "move", str(worktree), str(aside))
        source = self._config_worktree_file(aside)
        secret, kept = self._secret_copy(source), source.read_bytes()
        source.unlink()
        source.symlink_to(secret)
        self._assert_source_refused(aside, head, secret, f"interrupted_drift_rebuild_unproven: {aside}")
        self.assertFalse(worktree.exists())
        source.unlink()
        source.write_bytes(kept)
        asked, ok, message, _events = self._ask_and_lease_watched(head, [])
        self.assertIsNone(asked)
        self.assertTrue(ok, message)
        self._assert_rebuilt(worktree, head)

    def test_refuses_aliased_config_without_tracked_protected_entries(self) -> None:
        for sparse_enabled in (False, True):
            with self.subTest(sparse_enabled=sparse_enabled):
                worktree, head = self._init_clean_cross_repo_checkout(sparse_enabled=sparse_enabled)
                source = self._config_worktree_file(worktree)
                secret = self._secret_copy(source)
                source.unlink()
                source.symlink_to(secret)
                self._assert_source_refused(worktree, head, secret, f"registration_unproven: {worktree}")

    def test_refuses_a_source_whose_spelling_git_reads_differently(self) -> None:
        """Git follows a symlink before the ``..`` behind it and keeps a path's own spaces; the checks must mean the same file."""
        worktree, head = self._pushed_cross_repo_checkout()
        self._disable_sparse(worktree)
        root = Path(self.tmp.name)
        guarded = root / "tests" / "sources"
        (guarded / "deep").mkdir(parents=True)
        config = self.checkout / ".git" / "config"
        kept = config.read_bytes()
        (root / "policy.cfg").write_text("[advice]\n\tdetachedHead = false\n", encoding="utf-8")
        secret = self._secret_copy(root / "policy.cfg")
        (guarded / "policy.cfg").write_bytes(secret.read_bytes())
        (root / "crossing").symlink_to(guarded / "deep")
        (root / "policy.cfg ").symlink_to(secret)
        for named, opened in (
            (f"{root}/crossing/../policy.cfg", guarded / "policy.cfg"),
            (f'"{root}/policy.cfg "', secret),
        ):
            config.write_bytes(kept + f"[include]\n\tpath = {named}\n".encode())
            with self.subTest("control: Git opens the protected body", include=named):
                with self._watch_kernel_file_opens([opened]) as events:
                    self._git(self.checkout, "remote", "get-url", "origin")
                self.assertTrue(events)
            with self.subTest(include=named):
                self._assert_source_refused(
                    worktree, head, opened, f"registration_unproven: {self.checkout}: unreadable_metadata: config include"
                )
        config.write_bytes(kept)

        link, admin = worktree / ".git", self._config_worktree_file(worktree).parent
        kept = link.read_bytes()
        copied = guarded / "worktrees" / admin.name
        shutil.copytree(admin, copied)
        (copied / "commondir").write_text(f"{self.checkout / '.git'}\n", encoding="utf-8")
        (admin.parents[1] / "crossing").symlink_to(guarded / "deep")
        spaced = admin.with_name(f"{admin.name} ")
        for named in (f"{admin.parents[1]}/crossing/../worktrees/{admin.name}", str(spaced)):
            if named == str(spaced):
                spaced.symlink_to(copied)
            link.write_text(f"gitdir: {named}\n", encoding="utf-8")
            with self.subTest("control: Git opens the protected registration", link=named):
                with self._watch_kernel_file_opens([copied / "HEAD"]) as events:
                    subprocess.run(["git", "rev-parse", "--git-dir"], cwd=worktree, capture_output=True, check=False)
                self.assertTrue(events)
            with self.subTest(link=named):
                self._assert_source_refused(worktree, head, copied / "HEAD", f"registration_unproven: {worktree}")
        spaced.unlink()
        link.write_bytes(kept)

        with self.subTest("every spelling plain again: rebuilt once at the pushed commit"):
            for _ in range(2):
                asked, ok, message, _events = self._ask_and_lease_watched(head, [])
                self.assertIsNone(asked)
                self.assertTrue(ok, message)
                self._assert_rebuilt(worktree, head)
            self.assertEqual([event["type"] for event in self.logs].count("worker_worktree_rebuilt"), 1)

    def test_refuses_a_ref_head_only_reaches_through_another(self) -> None:
        """``includeIf onbranch`` resolves HEAD to the end while the first question about the origin is still being set up."""
        worktree, head = self._pushed_cross_repo_checkout()
        self._disable_sparse(worktree)
        shared = self.checkout / ".git"
        kept_config, kept_head = (shared / "config").read_bytes(), (shared / "HEAD").read_bytes()
        (shared / "config").write_bytes(kept_config + b'[includeIf "onbranch:nowhere"]\n\tpath = absent.config\n')
        heads = shared / "refs" / "heads"
        secret = self._secret_copy(heads / self.BRANCH)
        (shared / "HEAD").write_text("ref:\trefs/heads/step-one\n", encoding="utf-8")
        (heads / "step-one").write_text("ref: refs/heads/step-two\n", encoding="utf-8")
        (heads / "step-two").symlink_to(secret)
        with self.subTest("control: Git follows HEAD to the end"):
            with self._watch_kernel_file_opens([secret]) as events:
                self._git(self.checkout, "remote", "get-url", "origin")
            self.assertTrue(events)
        self._assert_source_refused(
            worktree, head, secret, f"registration_unproven: {self.checkout}: unreadable_metadata: refs/heads/step-two"
        )
        for name in ("step-one", "step-two"):
            (heads / name).unlink()
        (shared / "HEAD").write_bytes(kept_head)
        asked, ok, message, _events = self._ask_and_lease_watched(head, [])
        self.assertIsNone(asked)
        self.assertTrue(ok, message)
        self._assert_rebuilt(worktree, head)

    def test_the_supervisors_own_directory_is_never_asked(self) -> None:
        """Judging a branch name reads no configuration of the repository the supervisor happens to stand in."""
        worktree, head = self._pushed_cross_repo_checkout()
        self._disable_sparse(worktree)
        standing = Path(self.tmp.name) / "standing"
        self._git(self.checkout, "init", "-q", str(standing))
        config = standing / ".git" / "config"
        secret = self._secret_copy(config)
        config.unlink()
        config.symlink_to(secret)
        back = os.getcwd()
        os.chdir(standing)
        try:
            with self.subTest("control: --branch reads it"):
                with self._watch_kernel_file_opens([secret]) as events:
                    subprocess.run(["git", "check-ref-format", "--branch", self.BRANCH], capture_output=True, check=True)
                self.assertTrue(events)
            asked, ok, message, events = self._ask_and_lease_watched(head, [secret])
        finally:
            os.chdir(back)
        self.assertIsNone(asked)
        self.assertTrue(ok, message)
        self.assertEqual(events, [])
        self._assert_rebuilt(worktree, head)

    def test_refuses_a_checkout_inside_a_protected_location_unopened(self) -> None:
        worktree, head = self._pushed_cross_repo_checkout()
        self._disable_sparse(worktree)
        self.record_fields["protected_paths"] = [f"{worktree.parent.name}/{worktree.name}"]
        self._assert_source_refused(worktree, head, worktree / ".git", f"registration_unproven: {worktree}")

    def test_refuses_a_registration_git_would_leave_out_of_its_listing(self) -> None:
        """The branch's sole holder is counted from Git's listing, which drops an unreadable registration without a word."""
        worktree, head = self._pushed_cross_repo_checkout()
        self._disable_sparse(worktree)
        other = Path(self.tmp.name) / "also-holding"
        self._git(self.checkout, "worktree", "add", "--detach", str(other), "origin/dev")
        self._git(other, "symbolic-ref", "HEAD", f"refs/heads/{self.BRANCH}")
        admin = self.checkout / ".git" / "worktrees" / other.name
        source = admin / "gitdir"
        kept, unwatched = source.read_bytes(), self._secret_copy(source)
        for kind in ("empty", "unreadable"):  # the other shapes: ``test_a_registration_that_proves_nothing_refuses``
            if kind == "unreadable" and os.geteuid() == 0:
                continue
            with self.subTest(kind):
                if kind == "unreadable":
                    source.chmod(0)
                else:
                    source.write_bytes(b"")
                try:
                    self.assertNotIn(str(other), self._out(self.checkout, "worktree", "list", "--porcelain"))
                    self._assert_source_refused(
                        worktree, head, unwatched, f"registration_unproven: {admin}: unreadable_metadata: gitdir"
                    )
                finally:
                    source.unlink(missing_ok=True)
                    source.write_bytes(kept)
        with self.subTest("listed again, the second holder itself refuses"):
            asked, ok, message, _events = self._ask_and_lease_watched(head, [])
            self.assertTrue(asked)
            self.assertFalse(ok, message)
        self._git(self.checkout, "worktree", "remove", "--force", str(other))
        with self.subTest("the empty directory a removal left is no registration: rebuilt once"):
            admin.mkdir(parents=True)
            for _ in range(2):
                asked, ok, message, _events = self._ask_and_lease_watched(head, [])
                self.assertIsNone(asked)
                self.assertTrue(ok, message)
                self._assert_rebuilt(worktree, head)
            self.assertEqual([event["type"] for event in self.logs].count("worker_worktree_rebuilt"), 1)

    def test_refuses_a_second_registration_whose_head_tells_no_branch(self) -> None:
        """Git lists it with neither ``branch`` nor ``detached``, so it would not count as holding the task branch."""
        worktree, head = self._pushed_cross_repo_checkout()
        self._disable_sparse(worktree)
        root, shared = Path(self.tmp.name), self.checkout / ".git"
        others = {name: root / name for name in ("on-a-branch", "detached", "unborn", "packed")}
        for name, other in others.items():
            attach = ["--detach"] if name == "detached" else ["-b", f"task/{name}"]
            self._git(self.checkout, "worktree", "add", *attach, str(other), "origin/dev")
        self._git(others["unborn"], "symbolic-ref", "HEAD", "refs/heads/task/not-yet")
        self._git(self.checkout, "pack-refs", "--include", "refs/heads/task/packed")
        self.assertFalse((shared / "refs" / "heads" / "task" / "packed").exists())

        admin = shared / "worktrees" / "on-a-branch"
        source, kept = admin / "HEAD", (admin / "HEAD").read_bytes()
        held = shared / "refs" / "heads" / "task" / "on-a-branch"
        held_kept, unwatched = held.read_bytes(), self._secret_copy(source)
        refusal = f"registration_unproven: {admin}: unreadable_metadata: HEAD"
        for kind, content, branch in (
            ("empty", b"", None),
            ("damaged", b"not a commit\n", None),
            ("cut short", b"0123456789\n", None),
            ("no ref name", b"ref: refs/heads/bad name\n", None),
            ("a directory", None, None),
            ("a damaged branch", kept, b"damaged\n"),
            ("a branch naming the task's", kept, f"ref: refs/heads/{self.BRANCH}\n".encode()),
        ):
            with self.subTest(kind):
                source.unlink()
                if content is None:
                    source.mkdir()
                else:
                    source.write_bytes(content)
                if branch is not None:
                    held.write_bytes(branch)
                try:
                    if kind in {"empty", "damaged"}:
                        record = next(
                            found for found in worker_workspace._git_worktree_records(self.checkout)
                            if found["worktree"] == str(others["on-a-branch"])
                        )
                        self.assertFalse({"branch", "detached"} & set(record), "control: Git lists it regardless")
                    self._assert_source_refused(worktree, head, unwatched, refusal)
                finally:
                    source.rmdir() if content is None else source.unlink()
                    source.write_bytes(kept)
                    held.write_bytes(held_kept)

        with self.subTest("a branch, a detached, an unborn and a packed HEAD are all told apart: rebuilt once"):
            for _ in range(2):
                asked, ok, message, _events = self._ask_and_lease_watched(head, [])
                self.assertIsNone(asked)
                self.assertTrue(ok, message)
                self._assert_rebuilt(worktree, head)
            self.assertEqual([event["type"] for event in self.logs].count("worker_worktree_rebuilt"), 1)

    def test_only_the_object_format_git_uses_decides_how_long_an_id_is(self) -> None:
        """A comment or another section naming ``objectFormat`` refuses neither a new checkout nor a reused one."""
        worktree, head = self._pushed_cross_repo_checkout()
        shared = self.checkout / ".git"
        config, kept = shared / "config", (shared / "config").read_bytes()
        self._git(self.checkout, "worktree", "add", "--detach", str(Path(self.tmp.name) / "detached"), "origin/dev")
        self.assertRegex((shared / "refs" / "heads" / self.BRANCH).read_text(encoding="utf-8"), r"\A[0-9a-f]{40}\n\Z")
        unwatched = self._secret_copy(config)
        unproven = f"registration_unproven: {self.checkout}: unreadable_metadata: "
        harmless = {
            "a comment": b"# objectFormat = sha256\n",
            "another section": b"[demo]\n\tobjectformat = sha256\n",
        }

        for kind, content in (
            ("a format Git does not know", kept + b"[extensions]\n\tobjectFormat = sha512\n"),
            ("a format this version of the repository cannot have", kept + b"[extensions]\n\tobjectFormat = sha256\n"
             b"[core]\n\trepositoryformatversion = 0\n"),
            ("a configuration Git cannot parse", kept + b"# objectFormat = sha256\n[broken\n"),
        ):
            with self.subTest(kind):
                config.write_bytes(content)
                asked = subprocess.run(["git", "rev-parse", "HEAD"], cwd=worktree, capture_output=True, check=False)
                self.assertNotEqual(asked.returncode, 0, "control: Git refuses the repository")
                self._assert_source_refused(worktree, head, unwatched, unproven + "config")
        source = shared / "HEAD"
        kept_head = source.read_bytes()
        for name, text in harmless.items():
            with self.subTest("a HEAD cut short still refuses", beside=name):
                config.write_bytes(kept + text)
                source.write_text(f"{head[:39]}\n", encoding="utf-8")
                self._assert_source_refused(worktree, head, unwatched, "unreadable_metadata: HEAD")
                source.write_bytes(kept_head)

        for name, text in (*harmless.items(), ("restored", b"")):
            config.write_bytes(kept + text)
            self.assertEqual(self._out(worktree, "rev-parse", "--show-object-format"), "sha1", "control")
            for state in ("reused", "new"):
                if state == "new":
                    self._git(self.checkout, "worktree", "remove", "--force", str(worktree))
                    self.assertFalse(worktree.exists())
                inode = worktree.stat().st_ino if state == "reused" else None
                for round_number in (1, 2):
                    with self.subTest(name, state=state, round=round_number):
                        asked, ok, message, _events = self._ask_and_lease_watched(head, [])
                        self.assertIsNone(asked)
                        self.assertTrue(ok, message)
                        inode = inode or worktree.stat().st_ino
                        self.assertEqual(worktree.stat().st_ino, inode, "the same checkout is taken again")
                        self._assert_rebuilt(worktree, head)
        self.assertNotIn("worker_worktree_rebuilt", [event.get("type") for event in self.logs])

    def _assert_rebuilt_once(self, worktree: Path, head: str) -> None:
        for _ in range(2):
            asked, ok, message, _events = self._ask_and_lease_watched(head, [])
            self.assertIsNone(asked)
            self.assertTrue(ok, message)
            self._assert_rebuilt(worktree, head)
        self.assertEqual([event["type"] for event in self.logs].count("worker_worktree_rebuilt"), 1)
        self.assertEqual(len(self._retained()), 1)

    def test_a_repository_version_is_the_integer_git_reads(self) -> None:
        worktree, head = self._pushed_cross_repo_checkout()
        config = self.checkout / ".git" / "config"
        kept, unwatched = config.read_bytes(), self._secret_copy(config)
        for spelled in ("+1", "01", "0x1"):
            config.write_bytes(
                kept + f"[core]\n\trepositoryformatversion = {spelled}\n[extensions]\n\tobjectFormat = sha1\n".encode()
            )
            self.assertEqual(self._out(worktree, "rev-parse", "HEAD"), head, "control: Git accepts it")
            for round_number in (1, 2):
                with self.subTest(spelled, round=round_number):
                    asked, ok, message, _events = self._ask_and_lease_watched(head, [])
                    self.assertIsNone(asked)
                    self.assertTrue(ok, message)
                    self._assert_rebuilt(worktree, head)
        self.assertNotIn("worker_worktree_rebuilt", [event.get("type") for event in self.logs])
        self._disable_sparse(worktree)
        for version, extension in (("0x2", ""), ("one", ""), ("0x0", "[extensions]\n\tobjectFormat = sha1\n")):
            with self.subTest("Git refuses the repository", version=version):
                config.write_bytes(kept + f"[core]\n\trepositoryformatversion = {version}\n{extension}".encode())
                self._assert_source_refused(worktree, head, unwatched, f"registration_unproven: {self.checkout}")
        config.write_bytes(kept + b"[core]\n\trepositoryformatversion = 01\n[extensions]\n\tobjectFormat = sha1\n")
        self._assert_rebuilt_once(worktree, head)

    def test_an_origin_on_this_host_is_judged_where_git_goes(self) -> None:
        worktree, head = self._pushed_cross_repo_checkout()
        self._disable_sparse(worktree)
        spaced = Path(self.tmp.name) / "with space" / self.REPO_NAME
        spaced.parent.mkdir(parents=True)
        self.origin.rename(spaced)
        encoded = "file://" + str(spaced).replace(" ", "%20").replace("alfloop-dev", "alfloop%2Ddev")
        config, kept = spaced / "config", (spaced / "config").read_bytes()
        secret = self._secret_copy(config)
        unproven = f"registration_unproven: {self.checkout}: unreadable_metadata: origin"
        for url in (str(spaced), encoded):
            self._git(self.checkout, "remote", "set-url", "origin", url)
            config.write_bytes(kept + f"[include]\n\tpath = {secret}\n".encode())
            with self.subTest("control: Git opens it", url=url), self._watch_kernel_file_opens([secret]) as events:
                self._git(self.checkout, "ls-remote", "origin")
            self.assertTrue(events)
            with self.subTest("the origin includes a protected body", url=url):
                self._assert_source_refused(worktree, head, secret, unproven)
            config.write_bytes(kept)
        for url in (f"ext::cat {secret}", f"unheard://{spaced}"):
            with self.subTest("a helper decides where it leads", url=url):
                self._git(self.checkout, "remote", "set-url", "origin", url)
                self._assert_source_refused(worktree, head, secret, unproven)
        with self.subTest("a promisor on this host: Git asks it for whatever it misses"):
            self._git(self.checkout, "remote", "set-url", "origin", encoded)
            lender = Path(self.tmp.name) / "lender"
            self._git(self.checkout, "clone", "-q", "--bare", str(spaced), str(lender))
            with (lender / "config").open("a", encoding="utf-8") as text:
                text.write(f"[include]\n\tpath = {secret}\n")
            self._git(self.checkout, "config", "remote.lender.url", str(lender))
            self._git(self.checkout, "config", "remote.lender.promisor", "true")
            with self._watch_kernel_file_opens([secret]) as events:
                subprocess.run(["git", "cat-file", "-e", "1" * 40], cwd=self.checkout, capture_output=True, check=False)
            self.assertTrue(events, "control: Git opens it")
            self._assert_source_refused(worktree, head, secret, unproven.replace("origin", "remote lender"))
            self._git(self.checkout, "config", "--remove-section", "remote.lender")
        self._assert_rebuilt_once(worktree, head)

    def test_refuses_a_submodule_status_may_not_enter(self) -> None:
        """Status runs inside a populated submodule, and asks an untracked repository for its HEAD."""
        root = Path(self.tmp.name)
        library = root / "library"
        self._git(root, "init", "-q", "-b", "dev", str(library))
        self._git(library, "commit", "-q", "--allow-empty", "-m", "library")
        inner = root / "inner"
        self._git(root, "init", "-q", "-b", "dev", str(inner))
        (inner / "value.txt").write_text("one\n", encoding="utf-8")
        self._git(inner, "add", ".")
        self._git(inner, "commit", "-q", "-m", "inner")
        allow = ("-c", "protocol.file.allow=always")
        self._git(library, *allow, "submodule", "add", "-q", str(inner), "deep")
        (library / "value.txt").write_text("one\n", encoding="utf-8")
        self._git(library, "add", ".")
        self._git(library, "commit", "-q", "-m", "library with a submodule")

        asked, ok, message = self._lease(agent="Antigravity")
        self.assertTrue(ok, message)
        worktree = self._worktree_path()
        self._git(worktree, *allow, "submodule", "add", "-q", str(library), "vendored")
        self._git(worktree, *allow, "submodule", "update", "-q", "--init", "--recursive")
        self._git(worktree, "commit", "-q", "-m", "vendored library")
        self._git(worktree, "push", "-q", "-u", "origin", self.BRANCH)
        head = self._out(worktree, "rev-parse", "HEAD")
        inode = worktree.stat().st_ino

        def taken_again() -> None:
            for _ in range(2):
                asked, ok, message, _events = self._ask_and_lease_watched(head, [])
                self.assertIsNone(asked)
                self.assertTrue(ok, message)
                self.assertEqual((worktree.stat().st_ino, self._out(worktree, "rev-parse", "HEAD")), (inode, head))

        taken_again()
        # Without optional locks: status may otherwise refresh a submodule's index, replacing the planted link.
        status = ("--no-optional-locks", "status", "--porcelain", "--untracked-files=all")
        for name in ("vendored", "vendored/deep"):
            place = worktree / name
            admin = Path(self._out(place, "rev-parse", "--absolute-git-dir"))
            for source in (admin / "config", admin / "HEAD", admin / "index", place / ".git"):
                # A hard link: Git takes a HEAD that is a symlink for no repository without opening it.
                secret, kept = self._secret_copy(source), source.read_bytes()
                source.unlink()
                os.link(secret, source)
                try:
                    with self.subTest("control: status opens it", submodule=name, source=source.name):
                        with self._watch_kernel_file_opens([secret]) as events:
                            subprocess.run(["git", *status], cwd=worktree, capture_output=True, check=False)
                        self.assertTrue(events)
                        self.assertTrue(source.samefile(secret), "the control left the planted source in place")
                    with self.subTest(submodule=name, source=source.name):
                        self._assert_source_refused(worktree, head, secret, "unreadable_metadata: submodule vendored")
                finally:
                    source.unlink()
                    source.write_bytes(kept)
            unwatched = self._secret_copy(root / "absent")
            with self.subTest("its metadata cannot be told", submodule=name):
                kept = (admin / "HEAD").read_bytes()
                (admin / "HEAD").write_bytes(b"\n")
                self._assert_source_refused(worktree, head, unwatched, "unreadable_metadata: submodule vendored")
                (admin / "HEAD").write_bytes(kept)
            with self.subTest("its files are another directory's", submodule=name):
                kept = (admin / "config").read_bytes()
                self._git(admin, "config", "core.worktree", str(library))
                self._assert_source_refused(worktree, head, unwatched, "unreadable_metadata: submodule vendored")
                (admin / "config").write_bytes(kept)
            with self.subTest("it holds a protected body", submodule=name):
                body = place / self.BODY
                body.parent.mkdir(parents=True)
                body.write_text("SYNTHETIC\n", encoding="utf-8")
                self._assert_source_refused(worktree, head, body, "unreadable_metadata: submodule vendored")
                shutil.rmtree(place / "tests")
            with self.subTest("it is dirty: status itself refuses", submodule=name):
                (place / "value.txt").write_text("changed\n", encoding="utf-8")
                for _ in range(2):
                    asked, ok, message, _events = self._ask_and_lease_watched(head, [])
                    self.assertIn("skipped_dirty_worktree", asked or "")
                    self.assertIn("vendored", asked or "")
                    self.assertFalse(ok, message)
                self.assertEqual(worktree.stat().st_ino, inode)
                self.assertEqual((place / "value.txt").read_text(encoding="utf-8"), "changed\n")
                (place / "value.txt").write_text("one\n", encoding="utf-8")

        with self.subTest("an untracked repository"):
            nested = worktree / "nested"
            self._git(worktree, "init", "-q", str(nested))
            secret = self._secret_copy(nested / ".git" / "HEAD")
            (nested / ".git" / "HEAD").unlink()
            os.link(secret, nested / ".git" / "HEAD")
            with self._watch_kernel_file_opens([secret]) as events:
                subprocess.run(["git", *status], cwd=worktree, capture_output=True, check=False)
            self.assertTrue(events, "control: status opens it")
            self._assert_source_refused(worktree, head, secret, "unreadable_metadata: nested repository nested")
            shutil.rmtree(nested)

        taken_again()
        with self.subTest("without its exclusion a checkout holding a submodule is still not rebuilt"):
            self._disable_sparse(worktree)
            self._assert_source_refused(worktree, head, self._secret_copy(root / "absent"), "is a submodule")

    def test_a_review_is_dispatched_only_from_the_verified_checkout(self) -> None:
        """The range's authors are read where the registry's binding says, and nowhere once it refuses."""
        self._git(self.checkout, "fetch", "-q", "origin")
        base = self._out(self.checkout, "rev-parse", "origin/dev")
        head = self._out(
            self.checkout, "commit-tree", f"{base}^{{tree}}", "-p", base, "-m",
            f"{self.TASK}: change\n\nLLM-Agent: Codex\nTask-ID: {self.TASK}\nReviewer: Claude\n",
        )
        self._git(self.checkout, "update-ref", f"refs/heads/{self.BRANCH}", head)
        config = self._config()
        config["agents"] = {
            name.lower(): {"id": name.lower(), "display_name": name, "provider": name.lower().rstrip("2")}
            | {"account_pool": name.lower()}
            for name in ("Claude", "Codex", "Antigravity")
        }
        submission = {
            "pr_number": 1, "branch": self.BRANCH, "base_branch": "dev", "remote_sha": head, "source_head": head,
            "source_base": base, "source_authors": ["Codex"], "submitted_by": "Antigravity",
        }
        task = {
            "id": self.TASK, "status": "review", "owner": "Antigravity", "reviewer": "Claude", "priority": "P1",
            "depends_on": [], "branch": self.BRANCH, **self.record_fields, "review_submission": submission,
        }

        def ask(record: dict, watched: tuple[Path, ...] = ()) -> tuple[bool, str | None, list]:
            with (
                mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=head),
                mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
                self._watch_kernel_file_opens(list(watched)) as events,
            ):
                eligible = dispatch_engine.is_task_review_dispatch_eligible(config, record, "Claude")
                return eligible, dispatch_policy.review_source_block_reason(config, record, "Claude"), events

        self.assertEqual(ask(task)[:2], (True, None))
        self.assertIn("source author", dispatch_policy.review_source_block_reason(config, task, "Codex") or "")

        def refused(record: dict, expected: str, watched: tuple[Path, ...] = ()) -> None:
            for round_number in (1, 2):
                with mock.patch.object(dispatch_policy, "_git_output") as read, mock.patch.object(
                    dispatch_policy, "_git_succeeds"
                ) as asked, mock.patch.object(dispatch_policy, "_inspect_delivery_identity") as scanned:
                    eligible, reason, events = ask(record, watched)
                self.assertFalse(eligible, f"round {round_number}")
                self.assertIn(expected, reason or "", f"round {round_number}")
                self.assertEqual(events, [])
                for reader in (read, asked, scanned):
                    reader.assert_not_called()

        # Already answered once: neither the answer nor its cache outlives the proof.
        source, origin_config = self.checkout / ".git" / "config", self.origin / "config"
        for place, expected in (
            (source, "unreadable_metadata: config"),
            (origin_config, "unreadable_metadata: origin"),
        ):
            with self.subTest("a source is an alias", place=str(place)):
                kept, secret = place.read_bytes(), self._secret_copy(place)
                place.unlink()
                place.symlink_to(secret)
                refused(task, f"registration_unproven: {self.checkout}: {expected}", (secret,))
                place.unlink()
                place.write_bytes(kept)
        with self.subTest("another repository's checkout"):
            url = self._out(self.checkout, "remote", "get-url", "origin")
            self._git(self.checkout, "remote", "set-url", "origin", "https://github.com/alfloop-dev/other.git")
            refused(task, "repository_checkout_mismatch")
            self._git(self.checkout, "remote", "set-url", "origin", url)
        with self.subTest("a repository the registry does not know"):
            refused({**task, "repository": "alfloop-dev/unheard-of"}, "unknown_repository")
        with self.subTest("artifacts of several repositories name none"):
            record = {key: value for key, value in task.items() if key != "repository"}
            refused(
                {**record, "artifacts": ["execute-plans/a.md", "front-ai-trading-system/b.md"]}, "ambiguous_repository"
            )
        with self.subTest("protection that cannot be read"):
            refused({**task, "protected_paths": ["../escape"]}, "invalid_task_protection")

        self.assertEqual(ask(task)[:2], (True, None), "proven again: dispatched")
        for field, value in (
            ("source_authors", ["Antigravity"]), ("source_base", head), ("branch", "task/other"), ("submitted_by", ""),
        ):
            with self.subTest("the submission is still verified by itself", field=field):
                self.assertFalse(ask({**task, "review_submission": {**submission, field: value}})[0])

    def test_refuses_the_older_remote_graft_and_object_sources(self) -> None:
        """What the first origin question, a history question and an object lookup open besides refs and configuration."""
        worktree, head = self._pushed_cross_repo_checkout()
        self._disable_sparse(worktree)
        root, shared = Path(self.tmp.name), self.checkout / ".git"
        unproven = f"registration_unproven: {self.checkout}: unreadable_metadata: "
        config, kept_config = shared / "config", (shared / "config").read_bytes()

        for name, command in (
            ("remotes/origin", ("remote", "get-url", "origin")),
            ("branches/origin", ("remote", "get-url", "origin")),
            ("info/grafts", ("log", "-1")),
        ):
            source = shared / name
            secret = self._secret_copy(source)
            secret.write_text("" if name == "info/grafts" else f"URL: {self.origin}\n", encoding="utf-8")
            source.parent.mkdir(exist_ok=True)
            source.symlink_to(secret)
            if "origin" in name:  # Git turns to these when the configuration describes no origin
                self._git(self.checkout, "config", "--remove-section", "remote.origin")
            with self.subTest("control: Git opens it", source=name):
                with self._watch_kernel_file_opens([secret]) as events:
                    subprocess.run(["git", *command], cwd=self.checkout, capture_output=True, check=False)
                self.assertTrue(events)
            with self.subTest(source=name):
                self._assert_source_refused(worktree, head, secret, unproven + name)
            source.unlink()
            config.write_bytes(kept_config)

        lender = root / "lender"
        self._git(root, "clone", "-q", str(self.origin), str(lender))
        store, alternates = lender / ".git" / "objects", shared / "objects" / "info" / "alternates"
        nested = store / "info" / "alternates"
        guarded = root / "tests" / "sources" / "store" / "objects"
        shutil.copytree(store, guarded)
        plain_file = self._secret_copy(root / "absent")
        (root / "linked-store").symlink_to(guarded)

        def include_secret() -> Path:
            with (lender / ".git" / "config").open("a", encoding="utf-8") as text:
                text.write(f"[include]\n\tpath = {plain_file}\n")
            return plain_file

        def alias_nested() -> Path:
            nested.symlink_to(plain_file)
            return plain_file

        def nested_names_protected() -> Path:
            nested.write_text(f"{guarded}\n", encoding="utf-8")
            (guarded / "info" / "alternates").write_text("", encoding="utf-8")
            return guarded / "info" / "alternates"

        lender_config = (lender / ".git" / "config").read_bytes()
        for kind, named, prepare in (
            ("the store lies in the protected domain", guarded, lambda: guarded / "info" / "alternates"),
            ("the store is a symlink", root / "linked-store", lambda: guarded / "info" / "alternates"),
            ("the store's own alternates are an alias", store, alias_nested),
            ("the store's alternates lead into the protected domain", store, nested_names_protected),
            ("the store's repository includes a protected body", store, include_secret),
        ):
            with self.subTest(alternates=kind):
                (guarded / "info" / "alternates").write_text("", encoding="utf-8")
                watched = prepare()
                alternates.write_text(f"# borrowed\n{named}\n", encoding="utf-8")
                self._assert_source_refused(worktree, head, watched, unproven + "objects/info/alternates")
                alternates.unlink()
                nested.unlink(missing_ok=True)
                (lender / ".git" / "config").write_bytes(lender_config)

        with self.subTest("alternates itself is an alias"):
            alternates.symlink_to(plain_file)
            self._assert_source_refused(worktree, head, plain_file, unproven + "objects")
            alternates.unlink()

        with self.subTest("a loose object is an alias"):
            loose = shared / "objects" / "00" / ("0" * 38)
            loose.parent.mkdir(exist_ok=True)
            loose.symlink_to(plain_file)
            self._assert_source_refused(worktree, head, plain_file, unproven + "objects")
            loose.unlink()

        with self.subTest("the origin on this host includes a protected body"):
            origin_config, kept = self.origin / "config", (self.origin / "config").read_bytes()
            origin_config.write_bytes(kept + f"[include]\n\tpath = {plain_file}\n".encode())
            with self._watch_kernel_file_opens([plain_file]) as events:
                subprocess.run(["git", "ls-remote", "origin"], cwd=self.checkout, capture_output=True, check=False)
            self.assertTrue(events, "control: a fetch opens it")
            self._assert_source_refused(worktree, head, plain_file, unproven + "origin")
            origin_config.write_bytes(kept)

        with self.subTest("plain ones stay usable: rebuilt once"):
            for name in ("remotes/origin", "branches/origin"):
                (shared / name).write_text(f"URL: {self.origin}\n", encoding="utf-8")
            alternates.write_text(f"{store}\n{root / 'gone' / 'objects'}\n", encoding="utf-8")
            for _ in range(2):
                asked, ok, message, _events = self._ask_and_lease_watched(head, [])
                self.assertIsNone(asked)
                self.assertTrue(ok, message)
                self._assert_rebuilt(worktree, head)
            self.assertEqual([event["type"] for event in self.logs].count("worker_worktree_rebuilt"), 1)

    def test_refuses_an_environment_that_sends_git_elsewhere(self) -> None:
        worktree, head = self._pushed_cross_repo_checkout()
        self._disable_sparse(worktree)
        guarded = Path(self.tmp.name) / "tests" / "sources" / "shared.git"
        shutil.copytree(self.checkout / ".git", guarded)
        secret = guarded / "config"
        with self.subTest("control: Git reads the other shared directory"):
            with (
                mock.patch.dict(os.environ, {"GIT_COMMON_DIR": str(guarded)}),
                self._watch_kernel_file_opens([secret]) as events,
            ):
                self._git(self.checkout, "remote", "get-url", "origin")
            self.assertTrue(events)
        for name, value in (
            ("GIT_COMMON_DIR", str(guarded)),
            ("GIT_OBJECT_DIRECTORY", str(guarded / "objects")),
            ("GIT_ALTERNATE_OBJECT_DIRECTORIES", str(guarded / "objects")),
            ("GIT_GRAFT_FILE", str(secret)),
            ("GIT_CONFIG_PARAMETERS", f"'include.path'='{secret}'"),
        ):
            with self.subTest(name), mock.patch.dict(os.environ, {name: value}):
                self._assert_source_refused(
                    worktree, head, secret, f"registration_unproven: {self.checkout}: unreadable_metadata: environment {name}"
                )
        asked, ok, message, _events = self._ask_and_lease_watched(head, [])
        self.assertIsNone(asked)
        self.assertTrue(ok, message)
        self._assert_rebuilt(worktree, head)

    def test_the_launch_check_protects_what_the_prepared_request_does(self) -> None:
        """The record may since have lost a path the request was prepared to protect; its source is still not opened."""
        worktree, _head = self._pushed_cross_repo_checkout()
        policy = self.checkout / "docs" / "frozen" / "policy.cfg"
        policy.parent.mkdir(parents=True)
        policy.write_text("[advice]\n\tdetachedHead = false\n", encoding="utf-8")
        with (self.checkout / ".git" / "config").open("a", encoding="utf-8") as config:
            config.write(f"[include]\n\tpath = {policy}\n")
        task = {"id": self.TASK, "owner": "Antigravity", "reviewer": "Claude", **self.record_fields}
        config = self._config()
        Path(config["paths"]["status_file"]).write_text(json.dumps({"tasks": [task]}), encoding="utf-8")
        prepared = {
            "workspace_mode": "isolated_worktree", "workspace_task_id": self.TASK, "workspace_path": str(worktree),
        }
        with self._watch_kernel_file_opens([policy]) as events:
            self.assertIsNone(supervisor.launch_protection_refusal(config, task, prepared))
        self.assertTrue(events, "control: an ordinary include is read")
        with self._watch_kernel_file_opens([policy]) as events:
            refusal = supervisor.launch_protection_refusal(
                config, task, {**prepared, "protected_paths": ["docs/frozen"]}
            )
        self.assertIn(f"registration_unproven: {self.checkout}: unreadable_metadata: config include", refusal or "")
        self.assertEqual(events, [])

    #: The version this recovery was added to: both of its lease entries refuse a disabled sparse checkout for good.
    ORIGINAL = "c072343bb89c1562e6d232373e09c282e46faeed"

    #: Every file of that version the driver below imports, and nothing else of it: no test, no protected body.
    ORIGINAL_MODULES = {
        ".orchestrator": """approval_queue branch_drift_alarms capacity_controller common coordination_file_watcher
            coordination_repo_mirror cross_repo_issue_mapper dispatch dispatch_engine dispatch_policy github_bus
            github_cloud_relay github_command_parser github_reconciliation lovable_task_publisher model_rotation
            multi_repo_registry provider_permissions provider_runtime rebase_helper release_lease
            release_lease_integration runtime_state scratch_cleanup status_transition supervisor task_archive
            verification_evidence watch_events worker_failure_policy worker_lifecycle worker_workspace
            worktree_cleanliness""",
        ".orchestrator/adapters": "__init__ antigravity base claude_cli codex file_inbox pi",
        "delivery_toolchain": "__init__",
        "delivery_toolchain/e2e": "__init__ _support check_release_gate_registry",
        "delivery_toolchain/git": "check_commit_trailers check_task_delivery_identity",
        "delivery_toolchain/governance": "classify_change_review_scope",
        "delivery_toolchain/release": "__init__ check_runtime_admission release_lease release_manifest",
        "product_ops": "__init__",
        "product_ops/deployment": "egress_contract release_manifest",
        "scripts": "ai_status",
    }

    #: Both lease entries of whichever ``.orchestrator`` the import path names, asked in turn for some rounds.
    _ENTRIES_DRIVER = """
import json, sys
from unittest import mock
import supervisor, worker_workspace, worktree_cleanliness
job = json.load(sys.stdin)
events, answers = [], []
request = lambda: supervisor.DeliveryRequest(
    agent_id="claude", provider="claude", delivery_mode="claude", message="wake", task_id=job["task_id"],
    reason=supervisor.REASON_REVIEW_READY, metadata={"task": job["record"]},
)
with (
    mock.patch.object(supervisor, "materialize_worker_context_files", return_value=[]),
    mock.patch.object(supervisor, "write_activity_log", side_effect=lambda _c, event: events.append(event)),
):
    for _ in range(job["rounds"]):
        asked = worker_workspace.worker_workspace_lease_refusal(
            job["config"], job["state"], request(), target_agent="Claude")
        ok, message = supervisor.prepare_worker_workspace(
            job["config"], job["state"], request(), queue_event_id="event", target_agent="Claude", base_cache={})
        answers.append([asked, ok, message])
json.dump({"answers": answers, "events": [event.get("type") for event in events], "state": job["state"],
           "modules": [worker_workspace.__file__, worktree_cleanliness.__file__]}, sys.stdout)
"""

    def _run_entries(self, version: Path, head: str, state: dict, rounds: int) -> dict:
        config = self._config()
        record = {
            "id": self.TASK, "owner": "Antigravity", "reviewer": "Claude",
            **self.record_fields, "review_submission": {"remote_sha": head},
        }
        Path(config["paths"]["status_file"]).write_text(json.dumps({"tasks": [record]}), encoding="utf-8")
        done = subprocess.run(
            [sys.executable, "-c", self._ENTRIES_DRIVER],
            cwd=self.tmp.name,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(str(version / name) for name in (".orchestrator", "scripts", ""))},
            input=json.dumps(
                {"task_id": self.TASK, "record": record, "config": config, "state": state, "rounds": rounds}
            ),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        answer = json.loads(done.stdout)
        self.assertEqual({Path(module).parent for module in answer["modules"]}, {version / ".orchestrator"})
        return answer

    def test_the_original_refuses_every_round_what_this_version_rebuilds_once(self) -> None:
        """One pushed candidate on disk, asked of the real earlier modules and then of these, through both entries."""
        here = Path(worker_workspace.__file__).resolve().parents[1]
        known = subprocess.run(["git", "cat-file", "-e", f"{self.ORIGINAL}^{{commit}}"], cwd=here, capture_output=True)
        if known.returncode != 0:
            self.skipTest(f"needs commit {self.ORIGINAL}, which a shallow checkout does not hold")
        files = sorted(f"{place}/{name}.py" for place, names in self.ORIGINAL_MODULES.items() for name in names.split())
        self.assertEqual(
            [
                name for name in files
                if Path(name).name.startswith("test_") or worktree_cleanliness.in_protected_body_domain(name)
            ],
            [],
        )
        # Git reads the named files' objects only; a missing one fails here rather than skipping.
        archived = subprocess.run(
            ["git", "archive", "--format=tar", self.ORIGINAL, "--", *files], cwd=here, capture_output=True, check=True
        )
        original = Path(self.tmp.name).resolve() / "original"
        original.mkdir()
        subprocess.run(["tar", "-x", "-C", str(original)], input=archived.stdout, check=True)
        self.assertEqual(
            sorted(str(path.relative_to(original)) for path in original.rglob("*") if not path.is_dir()), files
        )
        self.assertNotIn(
            "SPARSE_CHECKOUT_DISABLED", (original / ".orchestrator" / "worktree_cleanliness.py").read_text("utf-8")
        )

        worktree, head = self._pushed_cross_repo_checkout()
        self._disable_sparse(worktree)
        inode, untouched = worktree.stat().st_ino, self._footprint()

        before = self._run_entries(original, head, self.state, rounds=2)
        for asked, ok, message in before["answers"]:
            self.assertIn(self.DISABLED_REFUSAL, asked or "")
            self.assertFalse(ok)
            self.assertIn(self.DISABLED_REFUSAL, message or "")
        self.assertNotIn("worker_worktree_rebuilt", before["events"])
        self.assertEqual((self._retained(), worktree.stat().st_ino), ([], inode))
        self.assertEqual(self._footprint(), untouched)

        after = self._run_entries(here, head, before["state"], rounds=3)
        for asked, ok, message in after["answers"]:
            self.assertIsNone(asked)
            self.assertTrue(ok, message)
        self.assertEqual(after["events"].count("worker_worktree_rebuilt"), 1)
        self._assert_rebuilt(worktree, head)
        (retained,) = self._retained()
        self.assertEqual(retained.stat().st_ino, inode)
        self.assertEqual(self._out(self.origin, "rev-parse", f"refs/heads/{self.BRANCH}"), head)

    def test_refuses_aliased_sources_of_another_registered_checkout(self) -> None:
        """A fetch or a listing opens every registration and every ref, not only this task's."""
        worktree, head = self._pushed_cross_repo_checkout()
        self._disable_sparse(worktree)
        other = Path(self.tmp.name) / "somebody-else"
        self._git(self.checkout, "worktree", "add", "-b", "task/SOMEBODY-ELSE", str(other), "origin/dev")
        shared = self.checkout / ".git"
        admin = shared / "worktrees" / other.name
        branch = shared / "refs" / "heads" / "task" / "SOMEBODY-ELSE"

        def alias(source: Path, kind: str) -> tuple[Path, bytes | None]:
            secret, kept = self._secret_copy(source), source.read_bytes() if source.exists() else None
            source.unlink(missing_ok=True)
            (source.symlink_to if kind == "symlink" else source.hardlink_to)(secret)
            return secret, kept

        def restore(source: Path, kept: bytes | None) -> None:
            source.unlink()
            if kept is not None:
                source.write_bytes(kept)

        for command in (("worktree", "list"), ("fetch", "origin", "dev")):
            with self.subTest("control: Git itself follows it", command=command):
                secret, kept = alias(admin / "HEAD", "symlink")
                with self._watch_kernel_file_opens([secret]) as events:
                    self._git(self.checkout, *command)
                self.assertTrue(events)
                restore(admin / "HEAD", kept)

        for source, kind, place in (
            *((admin / name, "symlink", admin) for name in ("HEAD", "commondir", "gitdir", "index")),
            (admin / "HEAD", "hard link", admin),
            (branch, "symlink", self.checkout),
            (shared / "refs" / "tags" / "v1", "symlink", self.checkout),
            (shared / "FETCH_HEAD", "symlink", self.checkout),
        ):
            with self.subTest(source=str(source.relative_to(shared)), kind=kind):
                secret, kept = alias(source, kind)
                try:
                    self._assert_source_refused(worktree, head, secret, f"registration_unproven: {place}: ")
                finally:
                    restore(source, kept)

        with self.subTest("the registration directory itself is a symlink"):
            elsewhere = Path(self.tmp.name) / "tests" / "sources" / "registration"
            admin.rename(elsewhere)
            admin.symlink_to(elsewhere)
            self._assert_source_refused(worktree, head, elsewhere / "commondir", f"registration_unproven: {admin}: ")
            admin.unlink()
            elsewhere.rename(admin)

        with self.subTest("every registration plain again: rebuilt once, the other checkout untouched"):
            inode = other.stat().st_ino
            for _ in range(2):
                asked, ok, message, _events = self._ask_and_lease_watched(head, [])
                self.assertIsNone(asked)
                self.assertTrue(ok, message)
                self._assert_rebuilt(worktree, head)
            self.assertEqual([event["type"] for event in self.logs].count("worker_worktree_rebuilt"), 1)
            self.assertEqual(self._registrations("task/SOMEBODY-ELSE"), [str(other)])
            self.assertEqual(other.stat().st_ino, inode)

    def test_linked_registry_checkout_proves_its_place_before_commondir_is_opened(self) -> None:
        worktree, head = self._pushed_cross_repo_checkout()
        self._disable_sparse(worktree)
        main, linked = self.checkout, Path(self.tmp.name) / "linked-registry"
        self._git(main, "worktree", "add", "--detach", str(linked), "origin/dev")
        self.checkout = linked  # what the registry names from here on
        registrations = main / ".git" / "worktrees"
        guarded = Path(self.tmp.name) / "tests" / "sources"
        guarded.mkdir(parents=True)

        with self.subTest("the directory above the registration is a symlink into the protected domain"):
            registrations.rename(guarded / "worktrees")
            registrations.symlink_to(guarded / "worktrees")
            self._assert_source_refused(
                worktree, head, guarded / "worktrees" / linked.name / "commondir", f"registration_unproven: {linked}: "
            )
            registrations.unlink()
            (guarded / "worktrees").rename(registrations)

        with self.subTest("the link names a repository inside the protected domain, no symlink anywhere"):
            link, moved = linked / ".git", guarded / "shared.git"
            kept = link.read_text(encoding="utf-8")
            (main / ".git").rename(moved)
            link.write_text(f"gitdir: {moved / 'worktrees' / linked.name}\n", encoding="utf-8")
            self._assert_source_refused(
                worktree, head, moved / "worktrees" / linked.name / "commondir", f"registration_unproven: {linked}: "
            )
            moved.rename(main / ".git")
            link.write_text(kept, encoding="utf-8")

        with self.subTest("the main checkout's own HEAD, which a listing opens, is an alias"):
            source = main / ".git" / "HEAD"
            secret, kept = self._secret_copy(source), source.read_bytes()
            source.unlink()
            source.symlink_to(secret)
            self._assert_source_refused(worktree, head, secret, "unreadable_metadata: HEAD")
            source.unlink()
            source.write_bytes(kept)

        with self.subTest("plain: a linked registry checkout leases as any other"):
            for _ in range(2):
                asked, ok, message, _events = self._ask_and_lease_watched(head, [])
                self.assertIsNone(asked)
                self.assertTrue(ok, message)
                self._assert_rebuilt(worktree, head)
            self.assertEqual([event["type"] for event in self.logs].count("worker_worktree_rebuilt"), 1)

    def test_an_include_only_the_task_protects_is_never_opened(self) -> None:
        self._git(self.checkout, "checkout", "-q", "-b", "frozen-seed")
        frozen = self.checkout / "docs" / "frozen" / "policy.cfg"
        frozen.parent.mkdir(parents=True)
        frozen.write_text("[advice]\n\tdetachedHead = false\n", encoding="utf-8")
        self._git(self.checkout, "add", "docs")
        self._git(self.checkout, "commit", "-q", "-m", "frozen policy")
        self._git(self.checkout, "push", "-q", "origin", "HEAD:dev")
        self._git(self.checkout, "fetch", "-q", "origin")
        base = self._out(self.checkout, "rev-parse", "HEAD")
        worktree, head = self._pushed_cross_repo_checkout()
        config = self.checkout / ".git" / "config"
        kept = config.read_bytes()
        config.write_bytes(kept + f"[include]\n\tpath = {frozen}\n".encode())
        with self.subTest("control: no task protects it, so the include is an ordinary file"):
            asked, ok, message, events = self._ask_and_lease_watched(head, [frozen])
            self.assertIsNone(asked)
            self.assertTrue(ok, message)
            self.assertTrue(events, "Git opens what the configuration includes")
        refusal = f"registration_unproven: {self.checkout}: unreadable_metadata: config include"
        with self.subTest("an ordinary protected path, no frozen base"):
            self.record_fields.update(protected_paths=["docs/frozen"])
            self._assert_source_refused(worktree, head, frozen, refusal)
        self.record_fields.update(frozen_evidence_base_sha=base)
        self._assert_source_refused(worktree, head, frozen, refusal)
        with self.subTest("the registration proof knows the frozen paths too"):
            shared = self.checkout / ".git"
            self.assertEqual(worker_workspace._proven_registration(shared, worktree).kind, "proven")
            with self._watch_kernel_file_opens([frozen]) as events:
                proof = worker_workspace._proven_registration(shared, worktree, protected_paths=("docs/frozen",))
            self.assertEqual((proof.kind, proof.detail), ("unknown", "unreadable_metadata: config include"))
            self.assertEqual(events, [])

    def test_only_the_checkout_the_registry_selects_is_judged(self) -> None:
        """An unprovable checkout the task does not resolve to neither blocks it nor is opened."""
        worktree, head = self._pushed_cross_repo_checkout()
        self._disable_sparse(worktree)
        source = self.primary_checkout / ".git" / "config"
        secret = self._secret_copy(source)
        source.unlink()
        source.symlink_to(secret)
        artifacts = ["docs/notes.md", "oday-data-platform/pkg/mod.py"]
        for fields in ({"artifacts": artifacts}, {"artifacts": artifacts, "repository": self.REPO_NAME}):
            with self.subTest(fields=sorted(fields)):
                self.record_fields = {"branch": self.BRANCH, "base_branch": "dev", **fields}
                asked, ok, message, events = self._ask_and_lease_watched(head, [secret])
                self.assertIsNone(asked)
                self.assertTrue(ok, message)
                self.assertEqual(events, [])
                self._assert_rebuilt(worktree, head)
        self.assertEqual([event["type"] for event in self.logs].count("worker_worktree_rebuilt"), 1)
        with self.subTest("the selected one still refuses"):
            self.record_fields = {"branch": self.BRANCH, "base_branch": "dev", "artifacts": artifacts[:1]}
            self._assert_source_refused_everywhere(head, secret, f"registration_unproven: {self.primary_checkout}")

    def _assert_source_refused_everywhere(self, head: str, secret: Path, expected: str) -> None:
        asked, ok, message, events = self._ask_and_lease_watched(head, [secret])
        self.assertIn(expected, asked or "")
        self.assertFalse(ok)
        self.assertEqual(asked, message)
        self.assertEqual(events, [])

    def test_refuses_untracked_nested_git_without_tracked_protected_entries(self) -> None:
        """Both lease entrypoints refuse untracked nested .git before any open even with zero tracked domain entries."""
        for sparse_enabled in (False, True):
            mode = "sparse=false" if not sparse_enabled else "sparse=true"
            expected_sparse_flag = "false" if not sparse_enabled else "true"

            with self.subTest(f"{mode}: tests/sources/.git regular file"):
                worktree, head = self._init_clean_cross_repo_checkout(sparse_enabled=sparse_enabled)
                target = worktree / "tests" / "sources" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("SYNTHETIC_PROTECTED_GITFILE\n", encoding="utf-8")
                self._assert_refused_without_kernel_or_git_scan(
                    worktree,
                    head,
                    [target],
                    expect_refusal="protected_body_present",
                    expected_sparse_flag=expected_sparse_flag,
                )

            with self.subTest(f"{mode}: tests/sources/.git symlink to protected body"):
                worktree, head = self._init_clean_cross_repo_checkout(sparse_enabled=sparse_enabled)
                secret = Path(self.tmp.name) / "clean-nested-symlink-secret.txt"
                secret.write_text("SYNTHETIC_SYMLINK_SECRET\n", encoding="utf-8")
                target = worktree / "tests" / "sources" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(secret)
                self._assert_refused_without_kernel_or_git_scan(
                    worktree,
                    head,
                    [secret],
                    expect_refusal="protected_body_present",
                    expected_sparse_flag=expected_sparse_flag,
                )

            with self.subTest(f"{mode}: tests/sources/.git hard link to protected body"):
                worktree, head = self._init_clean_cross_repo_checkout(sparse_enabled=sparse_enabled)
                secret = Path(self.tmp.name) / "clean-nested-hardlink-secret.txt"
                secret.write_text("SYNTHETIC_HARDLINK_SECRET\n", encoding="utf-8")
                target = worktree / "tests" / "sources" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                os.link(secret, target)
                self._assert_refused_without_kernel_or_git_scan(
                    worktree,
                    head,
                    [secret, target],
                    expect_refusal="protected_body_present",
                    expected_sparse_flag=expected_sparse_flag,
                )

            with self.subTest(f"{mode}: tests/sources/.git FIFO"):
                worktree, head = self._init_clean_cross_repo_checkout(sparse_enabled=sparse_enabled)
                target = worktree / "tests" / "sources" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                os.mkfifo(target)
                self._assert_refused_without_kernel_or_git_scan(
                    worktree,
                    head,
                    [target],
                    expect_refusal="protected_body_present",
                    expected_sparse_flag=expected_sparse_flag,
                )

            with self.subTest(f"{mode}: other/tests/sources/.git regular file"):
                worktree, head = self._init_clean_cross_repo_checkout(sparse_enabled=sparse_enabled)
                target = worktree / "other" / "tests" / "sources" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("SYNTHETIC_OTHER_DOMAIN_GITFILE\n", encoding="utf-8")
                self._assert_refused_without_kernel_or_git_scan(
                    worktree,
                    head,
                    [target],
                    expect_refusal="protected_body_present",
                    expected_sparse_flag=expected_sparse_flag,
                )

            with self.subTest(f"{mode}: other/nested/.git regular file"):
                worktree, head = self._init_clean_cross_repo_checkout(sparse_enabled=sparse_enabled)
                target = worktree / "other" / "nested" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("SYNTHETIC_OUTSIDE_DOMAIN_GITFILE\n", encoding="utf-8")
                self._assert_refused_without_kernel_or_git_scan(
                    worktree,
                    head,
                    [target],
                    expect_refusal="unreadable_metadata: untracked entries",
                    expected_sparse_flag=expected_sparse_flag,
                )

            with self.subTest(f"{mode}: other/nested/.git symlink to protected body"):
                worktree, head = self._init_clean_cross_repo_checkout(sparse_enabled=sparse_enabled)
                secret = Path(self.tmp.name) / "clean-outside-symlink-secret.txt"
                secret.write_text("SYNTHETIC_OUTSIDE_SYMLINK\n", encoding="utf-8")
                target = worktree / "other" / "nested" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(secret)
                self._assert_refused_without_kernel_or_git_scan(
                    worktree,
                    head,
                    [secret],
                    expect_refusal="unreadable_metadata: untracked entries",
                    expected_sparse_flag=expected_sparse_flag,
                )

            with self.subTest(f"{mode}: other/nested/.git FIFO"):
                worktree, head = self._init_clean_cross_repo_checkout(sparse_enabled=sparse_enabled)
                target = worktree / "other" / "nested" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                os.mkfifo(target)
                self._assert_refused_without_kernel_or_git_scan(
                    worktree,
                    head,
                    [target],
                    expect_refusal="unreadable_metadata: untracked entries",
                    expected_sparse_flag=expected_sparse_flag,
                )


if __name__ == "__main__":
    unittest.main()
