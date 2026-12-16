#!/usr/bin/env python3
"""Contract of ``common.required_execution_context_files``.

The interface names the context every worker must be given. Dispatch asks it
whether a worktree could be taken over, so asking must not change the candidate
worktree, its lease, or the canonical root.
"""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import common
import supervisor

TASK_ID = "ODP-CONTEXT-001"
GUIDE = "AI_COLLABORATION_GUIDE.md"
BRIEF = ".orchestrator/task-briefs/odp_context_001.md"
ANCHOR_SPEC = ".orchestrator/skills/worker-anchor-commit.md"
CLOSEOUT_SPEC = ".orchestrator/skills/task-closeout-finalization.md"
STATUS = "ai-status.json"
SOURCE_DOC = "docs/source.md"
REQUIRED = [GUIDE, BRIEF, ANCHOR_SPEC, CLOSEOUT_SPEC, STATUS]


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


class ExecutionContextFilesTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.root = self.tmp / "root"
        self.root.mkdir()
        self._write(".gitignore", "/ai-status.json\n/ai-activity-log.jsonl\n/.orchestrator/\n/AI_COLLABORATION_GUIDE.md\n")
        self._write("README.md", "# Fixture\n")
        _git(self.root, "init", "-q", "-b", "dev")
        _git(self.root, "add", ".gitignore", "README.md")
        _git(self.root, "commit", "-q", "-m", "fixture")

        for name in (GUIDE, ANCHOR_SPEC, CLOSEOUT_SPEC, SOURCE_DOC):
            self._write(name, f"# {name}\n")
        self.task = {
            "id": TASK_ID,
            "title": "Context contract",
            "status": "todo",
            "owner": "Claude",
            "reviewer": "Antigravity2",
            "priority": "P0",
            "mutates_canonical": True,
            "source_docs": [SOURCE_DOC],
            "last_update": "2026-12-15T00:00:00Z",
        }
        self._write(STATUS, json.dumps({"tasks": [self.task]}))
        self.config = {
            "paths": {
                "status_file": str(self.root / STATUS),
                "activity_log": str(self.root / "ai-activity-log.jsonl"),
            }
        }

        orchestrator = self.root / ".orchestrator"
        for name, value in {
            "ROOT": self.root,
            "TASK_BRIEFS_DIR": orchestrator / "task-briefs",
            "WORKER_ANCHOR_SPEC_PATH": self.root / ANCHOR_SPEC,
            "CLOSEOUT_SPEC_PATH": self.root / CLOSEOUT_SPEC,
        }.items():
            patcher = mock.patch.object(common, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _write(self, name: str, text: str) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _candidate(self) -> Path:
        path = self.tmp / "candidate"
        _git(self.root, "worktree", "add", "-q", "-b", f"task/{TASK_ID}", str(path))
        return path

    def _materialize(self, candidate: Path, names: list[str]) -> list[str]:
        """Seed a worktree through the launch path that consumes these names."""
        request = supervisor.DeliveryRequest(
            agent_id="claude",
            provider="claude",
            delivery_mode="claude_cli",
            message="wake",
            task_id=TASK_ID,
            reason="owned_ready_dispatch",
            context_files=names,
        )
        return supervisor.materialize_worker_context_files(self.config, request, candidate)

    def _snapshot(self) -> dict[str, tuple[int, bytes | None]]:
        """Every path below the fixture, git metadata and lease state included."""
        return {
            path.relative_to(self.tmp).as_posix(): (
                path.lstat().st_mtime_ns,
                path.read_bytes() if path.is_file() else None,
            )
            for path in self.tmp.rglob("*")
        }

    # All required files are present.

    def test_all_required_files_present_are_named_and_reach_the_worker(self) -> None:
        common.write_task_brief(self.config, TASK_ID)
        names = common.required_execution_context_files(TASK_ID)
        self.assertEqual(names, REQUIRED)

        candidate = self._candidate()
        self.assertEqual(self._materialize(candidate, names), REQUIRED)
        for name in REQUIRED:
            self.assertEqual((candidate / name).read_bytes(), (self.root / name).read_bytes(), name)

    def test_names_without_a_task_leave_out_only_the_brief(self) -> None:
        expected = [name for name in REQUIRED if name != BRIEF]
        for task_id in (None, ""):
            with self.subTest(task_id=task_id):
                self.assertEqual(common.required_execution_context_files(task_id), expected)

    def test_an_explicit_brief_path_replaces_the_default_one(self) -> None:
        brief = self.root / ".orchestrator" / "task-briefs" / "other.md"
        self.assertEqual(
            common.required_execution_context_files(TASK_ID, brief=brief),
            [GUIDE, ".orchestrator/task-briefs/other.md", ANCHOR_SPEC, CLOSEOUT_SPEC, STATUS],
        )

    # A required file is missing.

    def test_missing_guide_brief_and_status_are_still_named(self) -> None:
        # Absence is the caller's to judge: dropping the name would hide it.
        for name in (GUIDE, STATUS):
            (self.root / name).unlink()
        self.assertFalse((self.root / BRIEF).exists())

        self.assertEqual(common.required_execution_context_files(TASK_ID), REQUIRED)
        for name in (GUIDE, BRIEF, STATUS):
            self.assertFalse((self.root / name).exists(), name)

    def test_required_file_missing_from_the_canonical_root_refuses_the_launch(self) -> None:
        # The launch reads the canonical root after the names were decided; a
        # required file gone by then must not be skipped.
        names = common.required_execution_context_files(TASK_ID)
        (self.root / CLOSEOUT_SPEC).unlink()

        with self.assertRaisesRegex(ValueError, f"missing source document for '{CLOSEOUT_SPEC}'"):
            self._materialize(self._candidate(), names)

    # A file that is not required is missing.

    def test_missing_source_doc_does_not_change_the_required_names(self) -> None:
        (self.root / SOURCE_DOC).unlink()

        self.assertEqual(common.required_execution_context_files(TASK_ID), REQUIRED)
        # The full list is where a task's own source documents are judged.
        with self.assertRaisesRegex(ValueError, "missing source document"):
            common.execution_context_files(self.config, TASK_ID)

    def test_uninstalled_specs_are_left_out_and_do_not_block_the_launch(self) -> None:
        for name in (ANCHOR_SPEC, CLOSEOUT_SPEC):
            (self.root / name).unlink()
        expected = [GUIDE, BRIEF, STATUS]

        names = common.required_execution_context_files(TASK_ID)
        self.assertEqual(names, expected)
        self.assertEqual(self._materialize(self._candidate(), names), expected)

    # One definition.

    def test_full_context_list_takes_the_required_names_from_the_interface(self) -> None:
        self.assertEqual(
            common.execution_context_files(self.config, TASK_ID),
            [GUIDE, SOURCE_DOC, BRIEF, ANCHOR_SPEC, CLOSEOUT_SPEC, STATUS],
        )
        with mock.patch.object(common, "required_execution_context_files", return_value=["only-source"]) as required:
            self.assertEqual(
                common.execution_context_files(self.config, TASK_ID),
                [GUIDE, SOURCE_DOC, "only-source"],
            )
        required.assert_called_once_with(TASK_ID, brief=self.root / BRIEF)

    # Read-only.

    def test_asking_writes_nothing_and_keeps_the_lease(self) -> None:
        candidate = self._candidate()
        (candidate / "README.md").write_text("uncommitted work\n", encoding="utf-8")
        (candidate / "untracked.txt").write_text("untracked work\n", encoding="utf-8")
        lease = {
            "task_id": TASK_ID,
            "workspace_path": str(candidate),
            "workspace_branch": f"task/{TASK_ID}",
            "active_run_id": "run-1",
        }
        self._write(
            ".orchestrator/state.json",
            json.dumps({"worker_worktrees": {"leases": {TASK_ID: lease}}, "worker_worktree_lease_blocks": {}}),
        )
        before = self._snapshot()

        self.assertEqual(common.required_execution_context_files(TASK_ID), REQUIRED)
        common.required_execution_context_files(None)
        self.assertEqual(self._snapshot(), before)

        # The same snapshot does see the full list generating the brief, so an
        # unchanged one above means nothing was written.
        common.execution_context_files(self.config, TASK_ID)
        after = self._snapshot()
        self.assertIn(f"root/{BRIEF}", after.keys() - before.keys())


if __name__ == "__main__":
    unittest.main()
