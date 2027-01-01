#!/usr/bin/env python3
"""Acceptance tests for reclaiming worker scratch space.

Nothing owned worker-runtime/scratch or the checkouts workers copy to /tmp, so
both grew until the disk filled. The cases that matter are the ways a sweep does damage: deleting what a
live process, an active run or a registered worktree still uses, or deleting
commits that exist nowhere else.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import getpass
import io
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

import scratch_cleanup as scratch
import supervisor
import supervisor_watchdog
from adapters.base import BaseAdapter, DeliveryRequest
from common import validate_config

GIT_ENV = {
    **{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, env=GIT_ENV)


class ScratchCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name).resolve()
        self.root = base / "scratch"
        self.repo = base / "repo"
        self.runs = self.repo / ".orchestrator/worker-runtime/scratch"
        self.proc = base / "proc"
        self.home = base / "home"
        for path in (self.root, self.runs, self.proc, self.home):
            path.mkdir(parents=True)
        # The sweep refuses a root inside the home directory; TMPDIR may be there.
        home = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        home.start()
        self.addCleanup(home.stop)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "seed")
        # Entries are created now; the clock moves instead, because a ctime
        # cannot be set back and the sweep honours ctime.
        self.offset = 0.0
        real = time.time
        patcher = mock.patch.object(scratch.time, "time", lambda: real() + self.offset)
        patcher.start()
        self.addCleanup(patcher.stop)
        # A full test host must not change what a sweep does.
        self.disk_used = 10.0
        disk = mock.patch.object(scratch, "_disk_used_percent", lambda _path: self.disk_used)
        disk.start()
        self.addCleanup(disk.stop)
        self.config = {
            "paths": {
                "state_file": str(self.repo / ".orchestrator/state.json"),
                "status_file": str(self.repo / "ai-status.json"),
                "activity_log": str(self.repo / "ai-activity-log.jsonl"),
            },
            "worker_scratch_cleanup": {"enabled": True, "root": str(self.root)},
        }

    def entry(self, name: str, root: Path | None = None) -> Path:
        path = (root or self.root) / name
        path.mkdir(parents=True)
        (path / "file").write_text("x" * 128, encoding="utf-8")
        return path

    def sweep(
        self, *, hours: float = 30.0, state=None, documents=(), tasks=None, apply=True, failures=0, **settings,
    ):
        self.offset = hours * 3600.0
        self.config["worker_scratch_cleanup"].update(settings)
        sweep = scratch.Sweep(
            scratch.worker_scratch_cleanup_settings(self.config),
            repo_root=self.repo, run_root=self.runs, state=state or {}, documents=documents, apply=apply, proc=self.proc,
            task_status=tasks,
        )
        report = sweep.run()
        self.assertEqual(len(report["errors"]), failures, report["errors"])
        return report


class SweepTests(ScratchCase):
    def test_idle_entry_is_removed_and_reported(self) -> None:
        path = self.entry("round-1")
        loose = self.root / "notes.txt"
        loose.write_text("x", encoding="utf-8")
        report = self.sweep()
        self.assertFalse(path.exists() or loose.exists())
        self.assertEqual(report["removed"], 2)
        self.assertGreater(report["bytes"], 0)

    def test_recent_entry_is_kept(self) -> None:
        path = self.entry("round-1")
        self.assertEqual(self.sweep(hours=23)["kept"], {"recent": 1})
        self.assertTrue(path.exists())

    def test_old_mtimes_from_an_unpacked_archive_do_not_make_it_idle(self) -> None:
        path = self.entry("unpacked")
        for item in (path / "file", path):
            os.utime(item, (1, 1))
        self.assertEqual(self.sweep(hours=1)["kept"], {"recent": 1})

    def test_dry_run_reports_without_deleting(self) -> None:
        path = self.entry("round-1")
        report = self.sweep(apply=False)
        self.assertEqual((report["removed"], report["applied"]), (1, False))
        self.assertTrue(path.exists())

    def test_thresholds_come_from_the_config(self) -> None:
        path = self.entry("round-1")
        self.sweep(hours=30, idle_hours=48)
        self.assertTrue(path.exists())
        self.sweep(hours=30, idle_hours=24, exclude=["round-*"])
        self.assertTrue(path.exists())

    def test_excluded_names_and_special_files_are_kept(self) -> None:
        names = ("claude-1001", ".X11-unix", "tmux-1001", "repo-worktree-archive", "refresh.lock")
        paths = [self.entry(name) for name in names]
        fifo = self.root / "pipe"
        os.mkfifo(fifo)
        self.assertEqual(self.sweep(hours=999)["removed"], 0)
        self.assertTrue(all(path.exists() for path in [*paths, fifo]))

    def test_named_worker_copies_are_not_mistaken_for_the_cli_session_store(self) -> None:
        path = self.entry("claude-pax-sms-review")
        self.sweep()
        self.assertFalse(path.exists())

    def test_entries_used_by_a_process_are_kept(self) -> None:
        process = self.proc / "4242"
        (process / "fd").mkdir(parents=True)
        for name in ("by-cwd", "by fd", "by-argv", "by-env"):
            self.entry(name)
        (process / "cwd").symlink_to(self.root / "by-cwd")
        (process / "fd" / "3").symlink_to(self.root / "by fd" / "file")
        (process / "cmdline").write_bytes(b"node\0" + str(self.root / "by-argv/x.js").encode() + b"\0")
        (process / "environ").write_bytes(b"TMPDIR=" + str(self.root / "by-env").encode() + b"\0A=b\0")
        self.assertEqual(self.sweep(hours=999)["kept"], {"in_use": 4})

    def test_real_process_table_is_understood(self) -> None:
        path = self.entry("live")
        child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], cwd=path, stdin=subprocess.PIPE)
        self.addCleanup(child.wait)
        self.addCleanup(child.stdin.close)
        self.proc = Path("/proc")
        self.assertEqual(self.sweep(hours=999)["kept"], {"in_use": 1})

    def test_registered_worktree_is_kept_however_old(self) -> None:
        nested = self.root / "holder" / "tree"
        git(self.repo, "worktree", "add", "-q", "--detach", str(nested))
        self.assertEqual(self.sweep(hours=9999)["removed"], 0)
        self.assertTrue(nested.exists())

    def test_worktree_of_another_repository_is_kept(self) -> None:
        other = self.repo.parent / "other"
        git(self.repo, "clone", "-q", str(self.repo), str(other))
        git(other, "worktree", "add", "-q", "--detach", str(self.root / "tree"))
        self.assertEqual(self.sweep(hours=9999)["kept"], {"git_worktree": 1})

    def test_unreadable_worktree_list_stops_the_sweep(self) -> None:
        path = self.entry("round-1")
        (self.repo / ".git" / "HEAD").unlink()
        with self.assertRaises(RuntimeError):
            self.sweep()
        self.assertTrue(path.exists())

    def test_unsaved_git_work_is_kept_past_all_idle_thresholds(self) -> None:
        clone = self.root / "clone"
        git(self.repo, "clone", "-q", str(self.repo), str(clone))
        dirty = self.root / "dirty"
        git(self.repo, "clone", "-q", str(self.repo), str(dirty))
        (dirty / "new.txt").write_text("x", encoding="utf-8")
        modified = self.root / "modified"
        git(self.repo, "clone", "-q", str(self.repo), str(modified))
        (modified / "tracked.txt").write_text("v1\n", encoding="utf-8")
        git(modified, "add", "tracked.txt")
        git(modified, "commit", "-q", "-m", "tracked")
        git(self.repo, "fetch", "-q", str(modified), "HEAD:refs/remotes/origin/tracked")
        (modified / "tracked.txt").write_text("v2\n", encoding="utf-8")
        stashed = self.root / "stashed"
        git(self.repo, "clone", "-q", str(self.repo), str(stashed))
        (stashed / "s.txt").write_text("s\n", encoding="utf-8")
        git(stashed, "add", "s.txt")
        git(stashed, "commit", "-q", "-m", "s")
        git(self.repo, "fetch", "-q", str(stashed), "HEAD:refs/remotes/origin/stashed")
        (stashed / "s.txt").write_text("s-wip\n", encoding="utf-8")
        git(stashed, "stash", "push", "-q")
        ahead = self.root / "ahead"
        git(self.repo, "clone", "-q", str(self.repo), str(ahead))
        git(ahead, "commit", "-q", "--allow-empty", "-m", "local only")
        # Age only starts the check; unsaved git work stays protected past 72h too.
        self.assertEqual(self.sweep(hours=30)["kept"], {"unsaved_git": 4})
        self.assertFalse(clone.exists())
        for hours in (80, 999):
            with self.subTest(hours=hours):
                report = self.sweep(hours=hours)
                self.assertEqual((report["removed"], report["kept"]), (0, {"unsaved_git": 4}))
                for path in (dirty, modified, stashed, ahead):
                    self.assertTrue(path.exists())

    def test_path_mentioned_by_the_board_is_kept_past_all_idle_thresholds(self) -> None:
        path = self.entry("evidence")
        note = json.dumps({"next": f"see {path}/file."})
        for hours in (30, 80, 999):
            with self.subTest(hours=hours):
                self.assertEqual(self.sweep(hours=hours, documents=[note])["kept"], {"mentioned": 1})
                self.assertTrue(path.exists())
        self.assertEqual(self.sweep(hours=80, documents=[])["removed"], 1)
        self.assertFalse(path.exists())

    def test_symlink_is_removed_without_touching_its_target(self) -> None:
        target = self.repo.parent / "target"
        target.mkdir()
        (target / "keep").write_text("x", encoding="utf-8")
        (self.root / "link").symlink_to(target)
        self.assertEqual(self.sweep()["removed"], 1)
        self.assertTrue((target / "keep").exists())

    def test_read_only_directories_are_removed(self) -> None:
        path = self.entry("modcache")
        path.chmod(0o500)
        self.sweep()
        self.assertFalse(path.exists())

    def test_an_entry_that_cannot_be_removed_does_not_stop_the_sweep(self) -> None:
        """A container leaves files of another account: the entry's own rmdir then fails."""
        stuck, later = self.entry("stuck"), self.entry("later")
        os.utime(stuck, (1, 1))  # The sweep starts with the oldest.
        real = os.rmdir

        def rmdir(path, *args, **kwargs):
            if os.fspath(path) == str(stuck):
                raise OSError(errno.ENOTEMPTY, "Directory not empty", str(stuck))
            return real(path, *args, **kwargs)

        with mock.patch.object(os, "rmdir", rmdir):
            report = self.sweep(failures=1)
        self.assertEqual((report["removed"], report["kept"]), (1, {"failed": 1}))
        self.assertIn("not fully removed", report["errors"][0])
        self.assertEqual((stuck.exists(), later.exists()), (True, False))

    def test_newest_pytest_runs_are_kept(self) -> None:
        base = f"pytest-of-{getpass.getuser()}"
        for number in (1, 2, 9, 10, 11):
            self.entry(f"{base}/pytest-{number}")
        self.assertEqual(self.sweep(hours=30)["removed"], 2)
        left = sorted(path.name for path in (self.root / base).iterdir())
        self.assertEqual(left, ["pytest-10", "pytest-11", "pytest-9"])

    def test_run_out_of_time_is_reported(self) -> None:
        path = self.entry("round-1")
        self.assertTrue(self.sweep(max_runtime_seconds=0)["truncated"])
        self.assertTrue(path.exists())

    def test_root_that_holds_the_repository_or_home_is_refused(self) -> None:
        for root in ("/", str(self.repo.parent), str(self.repo), str(self.home)):
            with self.subTest(root=root), self.assertRaises(RuntimeError):
                self.sweep(root=root)

    def test_busy_cache_is_refreshed_before_deleting(self) -> None:
        first = self.entry("a-first")
        second = self.entry("b-second")
        old_time = time.time() - 10
        os.utime(first, (old_time, old_time))
        real_inspect = scratch.Sweep.inspect
        calls = 0

        def inspect_and_attach(sweep_self, path: Path, cutoff: float):
            nonlocal calls
            calls += 1
            if calls == 2:
                proc_dir = self.proc / "9999"
                proc_dir.mkdir(parents=True, exist_ok=True)
                (proc_dir / "cwd").symlink_to(path)
            return real_inspect(sweep_self, path, cutoff)

        with mock.patch.object(scratch.Sweep, "inspect", inspect_and_attach):
            report = self.sweep(hours=30)
        self.assertEqual(report["kept"], {"in_use": 1})
        self.assertEqual(report["removed"], 1)
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())

    def test_relative_root_is_refused_even_outside_home_and_repo(self) -> None:
        outside = Path(self._tmp.name).resolve() / "outside"
        victim = self.entry("victim", outside / "rel-dir")
        old_cwd = os.getcwd()
        os.chdir(outside)
        self.addCleanup(os.chdir, old_cwd)
        with self.assertRaises(RuntimeError):
            self.sweep(root="rel-dir")
        self.assertTrue(victim.exists())

    def test_registered_worktree_with_spaces_at_depth_is_kept(self) -> None:
        nested = self.root / "my worktrees" / "a" / "b" / "c" / "tree"
        git(self.repo, "worktree", "add", "-q", "--detach", str(nested))
        self.assertEqual(self.sweep(hours=9999)["removed"], 0)
        self.assertTrue(nested.exists())

    def test_relative_worktree_gitdir_keeps_origin_repo(self) -> None:
        origin_repo = self.root / "origin-repo"
        origin_repo.mkdir(parents=True)
        git(origin_repo, "init", "-q", "-b", "main")
        git(origin_repo, "commit", "-q", "--allow-empty", "-m", "seed")
        ext_wt = self.repo.parent / "ext-wt"
        git(origin_repo, "worktree", "add", "-q", "--detach", str(ext_wt))
        gitdir_file = next((origin_repo / ".git/worktrees").glob("*/gitdir"))
        gitdir_file.write_text(os.path.relpath(ext_wt / ".git", gitdir_file.parent) + "\n", encoding="utf-8")
        self.assertEqual(self.sweep(hours=9999)["kept"], {"git_worktree": 1})
        self.assertTrue(origin_repo.exists())

    def test_missing_pytest_base_does_not_crash_sweep(self) -> None:
        base = f"pytest-of-{getpass.getuser()}"
        pytest_dir = self.root / base
        self.entry(f"{base}/pytest-1")
        other = self.entry("round-1")
        real_iterdir = Path.iterdir

        def flaky_iterdir(path: Path):
            if path == pytest_dir:
                raise FileNotFoundError(str(path))
            return real_iterdir(path)

        with mock.patch.object(Path, "iterdir", flaky_iterdir):
            report = self.sweep(hours=30)
        self.assertEqual(report["removed"], 1)
        self.assertFalse(other.exists())


class CheckoutTests(ScratchCase):
    """A finished run's project checkouts go early; anything only they hold does not."""

    FILES = {"README.md": "project\n", "src/app.py": "print(1)\n", "src/empty.py": "", "docs/a.md": "a\n"}

    def setUp(self) -> None:
        super().setUp()
        for name, text in self.FILES.items():
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text(text, encoding="utf-8")
        (self.repo / ".gitignore").write_text(".venv\n__pycache__\n*.receipt\n.orchestrator\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "project")
        git(self.repo, "update-ref", "refs/remotes/origin/dev", "HEAD")
        self.run_dir = self.entry("claude-1", self.runs)
        self.state = {"workers": {"claude-1": self.worker("2026-12-31T01:00:00Z")}}

    @staticmethod
    def worker(created: str, **fields) -> dict:
        return {"status": "completed", "task_id": "T-1", "logical_agent_id": "claude", "created_at": created, **fields}

    def unpacked(self, name: str = "base") -> Path:
        """What `git archive | tar x` leaves: the files of a commit without its history."""
        root = self.run_dir / name
        for file, text in self.FILES.items():
            (root / file).parent.mkdir(parents=True, exist_ok=True)
            (root / file).write_text(text, encoding="utf-8")
        return root

    def worktree(self, name: str = "tree") -> Path:
        root = self.run_dir / name
        git(self.repo, "worktree", "add", "-q", "--detach", str(root))
        return root

    def process(self, pid: int, exe: str = "/usr/bin/python3", cwd: Path | None = None, environ: str = "") -> None:
        process = self.proc / str(pid)
        process.mkdir()
        (process / "exe").symlink_to(exe)
        (process / "cwd").symlink_to(cwd or self.home)
        (process / "environ").write_bytes(environ.encode() + b"\0")

    def release(self, hours: float = 2.0, **kwargs):
        return self.sweep(hours=hours, state=kwargs.pop("state", self.state), **kwargs)

    def test_checkout_goes_an_hour_after_the_run_and_the_rest_stays(self) -> None:
        roots = [self.unpacked("round/base"), self.unpacked("round/candidate")]
        self.assertEqual(self.release(hours=0.5)["copies"], 0)
        report = self.release()
        self.assertEqual((report["copies"], report["removed"], report["kept"]), (2, 0, {"recent": 1}))
        self.assertGreater(report["bytes"], 0)
        self.assertFalse(any(root.exists() for root in roots))
        self.assertTrue((self.run_dir / "file").exists())

    def test_dry_run_only_counts(self) -> None:
        root = self.unpacked()
        self.assertEqual(self.release(apply=False)["copies"], 1)
        self.assertEqual(sum(path.is_file() for path in root.rglob("*")), len(self.FILES))

    def test_a_file_no_pushed_commit_holds_is_kept(self) -> None:
        root = self.unpacked()
        (root / "src/app.py").write_text("print(2)\n", encoding="utf-8")
        (root / "src/new_test.py").write_text("only here\n", encoding="utf-8")
        self.release()
        left = sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file())
        self.assertEqual(left, ["src/app.py", "src/new_test.py"])

    def test_a_file_only_a_local_commit_holds_is_kept(self) -> None:
        (self.repo / "src/local.py").write_text("not pushed\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "local only")
        root = self.unpacked()
        (root / "src/local.py").write_text("not pushed\n", encoding="utf-8")
        self.release()
        self.assertEqual([path.name for path in root.rglob("*") if path.is_file()], ["local.py"])

    def test_nothing_goes_when_git_cannot_list_what_is_pushed(self) -> None:
        root = self.unpacked()
        git(self.repo, "update-ref", "-d", "refs/remotes/origin/dev")
        self.assertEqual(self.release()["copies"], 0)
        real = scratch.Sweep._git

        def broken(sweep_self, *args, **kwargs):
            if "rev-list" in args:
                return subprocess.CompletedProcess(args, 128, "", "bad object")
            return real(sweep_self, *args, **kwargs)

        with mock.patch.object(scratch.Sweep, "_git", broken):
            self.assertEqual(self.release(failures=1)["copies"], 0)
        self.assertTrue((root / "src/app.py").exists())

    def test_protected_bodies_are_kept_unopened(self) -> None:
        protected = ("docs/old/tests/sources/body.txt", "tests/test_listing_production_asset.py.txt")
        for name in protected:
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text("closed\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "protected")
        git(self.repo, "update-ref", "refs/remotes/origin/dev", "HEAD")
        root = self.unpacked()
        for name in protected:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text("closed\n", encoding="utf-8")
        opened: list[str] = []
        real = scratch._blob_id
        with mock.patch.object(
            scratch, "_blob_id", lambda path, info: (opened.append(str(path.relative_to(root))), real(path, info))[1],
        ):
            self.assertEqual(self.release()["copies"], 1)
        self.assertEqual(sorted(opened), sorted(self.FILES))
        self.assertTrue(all((root / name).exists() for name in protected))

    def test_links_to_the_outside_are_never_followed(self) -> None:
        outside = self.repo.parent / "outside"
        outside.mkdir()
        for name, text in self.FILES.items():
            (outside / Path(name).name).write_text(text, encoding="utf-8")
        root = self.unpacked()
        (root / "vendored").symlink_to(outside)
        (root / "src/link.py").symlink_to(outside / "app.py")
        (self.run_dir / "linked").symlink_to(self.repo)
        self.release()
        self.assertEqual(len(list(outside.iterdir())), len(self.FILES))
        self.assertTrue((self.repo / "src/app.py").exists())
        self.assertTrue((root / "src/link.py").is_symlink())
        self.assertFalse((root / "src/app.py").exists())

    def test_a_checkout_in_use_is_kept(self) -> None:
        root = self.unpacked()
        for pid, fields in ((1, {"cwd": root / "src"}), (2, {"environ": f"ORCH_SCRATCH_DIR={self.run_dir}"})):
            with self.subTest(fields=fields):
                self.process(pid, **fields)
                report = self.release()
                self.assertEqual((report["copies"], report["kept"]), (0, {"in_use": 1}))
                for item in (self.proc / str(pid)).iterdir():
                    item.unlink()
                (self.proc / str(pid)).rmdir()
        self.assertTrue((root / "src/app.py").exists())

    def test_a_leftover_test_database_does_not_hold_the_checkouts(self) -> None:
        """Dozens of them outlive their runs; each pinned gigabytes by its environment alone."""
        root = self.unpacked()
        environ = f"ORCH_SCRATCH_DIR={self.run_dir}"
        self.process(1, exe="/venv/pgserver/bin/postgres (deleted)", environ=environ)
        report = self.release(hours=999)
        self.assertEqual((report["copies"], report["kept"]), (1, {"leftover_database": 1}))
        self.assertEqual((root.exists(), (self.run_dir / "file").exists()), (False, True))
        # One whose files are in there is using it.
        second = self.unpacked("second")
        self.process(2, exe="/venv/pgserver/bin/postgres", cwd=self.run_dir / "pgdata", environ=environ)
        self.assertEqual(self.release(hours=999)["kept"], {"in_use": 1})
        self.assertTrue(second.exists())

    def test_a_run_that_returns_during_the_comparison_loses_nothing(self) -> None:
        root = self.unpacked()
        real = scratch._blob_id

        def hash_then_attach(path, info):
            if not (self.proc / "1").exists():
                self.process(1, cwd=root)
            return real(path, info)

        with mock.patch.object(scratch, "_blob_id", hash_then_attach):
            self.assertEqual(self.release()["copies"], 0)
        self.assertEqual(sum(path.is_file() for path in root.rglob("*")), len(self.FILES))

    def test_deleting_stops_when_somebody_comes_back(self) -> None:
        root = self.unpacked()
        real_unlink, real_clock = Path.unlink, time.monotonic
        late = [0.0]

        def unlink_then_attach(path, *args, **kwargs):
            real_unlink(path, *args, **kwargs)
            if not late[0]:
                self.process(1, cwd=root)
                late[0] = 6.0

        with (
            mock.patch.object(Path, "unlink", unlink_then_attach),
            mock.patch.object(scratch.time, "monotonic", lambda: real_clock() + late[0]),
        ):
            self.release()
        self.assertEqual(sum(path.is_file() for path in root.rglob("*")), len(self.FILES) - 1)

    def test_a_file_written_after_it_was_read_is_kept(self) -> None:
        root = self.unpacked()
        real = scratch._blob_id

        def hash_then_write(path, info):
            blob = real(path, info)
            if path.name == "app.py":
                path.write_text("print(3)\n", encoding="utf-8")
            return blob

        with mock.patch.object(scratch, "_blob_id", hash_then_write):
            self.release()
        self.assertEqual((root / "src/app.py").read_text(encoding="utf-8"), "print(3)\n")

    def test_all_runs_of_an_open_task_are_kept_across_all_ages(self) -> None:
        first_root = self.unpacked("base")
        second_dir = self.entry("claude-2", self.runs)
        self.state["workers"]["claude-2"] = self.worker("2026-12-31T03:00:00Z")
        second_root = second_dir / "base"
        for file, text in self.FILES.items():
            (second_root / file).parent.mkdir(parents=True, exist_ok=True)
            (second_root / file).write_text(text, encoding="utf-8")
        codex_dir = self.entry("codex-1", self.runs)
        self.state["workers"]["codex-1"] = self.worker("2026-12-31T02:00:00Z", logical_agent_id="codex")
        codex_root = codex_dir / "base"
        for file, text in self.FILES.items():
            (codex_root / file).parent.mkdir(parents=True, exist_ok=True)
            (codex_root / file).write_text(text, encoding="utf-8")
        for status in ("in_progress", "review", "review_approved", "blocked", "todo", "", "unknown"):
            for hours in (2.0, 30.0, 80.0):
                with self.subTest(status=status, hours=hours):
                    report = self.release(hours=hours, tasks={"T-1": status})
                    self.assertEqual((report["removed"], report["copies"], report["kept"]), (0, 0, {"open_task": 3}))
                    for r in (first_root, second_root, codex_root):
                        self.assertTrue(r.exists())
        # Once the task is terminal (`done`), all three runs can release their pushed checkouts.
        report = self.release(hours=2.0, tasks={"T-1": "done"})
        self.assertEqual((report["copies"], report["removed"]), (3, 0))
        for r in (first_root, second_root, codex_root):
            self.assertFalse(r.exists())

    def test_running_unrecorded_and_mentioned_checkouts_are_kept(self) -> None:
        root = self.unpacked()
        running = {"workers": {"claude-1": self.worker("2026-12-31T01:00:00Z", status="running")}}
        self.assertEqual(self.release(hours=99, state=running)["copies"], 0)
        self.assertEqual(self.release(hours=2, state={})["copies"], 0)
        note = json.dumps({"next": f"compare with {root}"})
        report = self.release(hours=30, documents=[note])
        self.assertEqual((report["copies"], report["kept"]), (0, {"mentioned": 1, "checkout_mentioned": 1}))
        self.assertTrue((root / "src/app.py").exists())

    def test_a_clean_worktree_of_a_pushed_commit_is_removed_by_git(self) -> None:
        root = self.worktree()
        (root / "src/__pycache__").mkdir()
        (root / "src/__pycache__/app.pyc").write_bytes(b"x")
        # Launches leave protected paths out of a checkout this way.
        git(root, "update-index", "--skip-worktree", "docs/a.md")
        (root / "docs/a.md").unlink()
        report = self.release()
        self.assertEqual((report["copies"], report["kept"]), (1, {"worktree": 1}))
        self.assertFalse(root.exists())
        listed = subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "list"], check=True, capture_output=True, text=True,
        ).stdout
        self.assertNotIn(str(root), listed)

    def test_a_worktree_with_anything_unsaved_is_kept(self) -> None:
        def modified(root: Path) -> None:
            (root / "src/app.py").write_text("print(2)\n", encoding="utf-8")

        def untracked(root: Path) -> None:
            (root / "new.txt").write_text("x", encoding="utf-8")

        def ignored_receipt(root: Path) -> None:
            (root / "final.receipt").write_text("x", encoding="utf-8")

        def unpushed(root: Path) -> None:
            git(root, "commit", "-q", "--allow-empty", "-m", "local only")

        def hidden(root: Path) -> None:
            git(root, "update-index", "--assume-unchanged", "src/app.py")
            modified(root)

        def skipped(root: Path) -> None:
            git(root, "update-index", "--skip-worktree", "src/app.py")
            modified(root)

        def locked(root: Path) -> None:
            git(self.repo, "worktree", "lock", str(root))

        for change in (modified, untracked, ignored_receipt, unpushed, hidden, skipped, locked):
            with self.subTest(change=change.__name__):
                root = self.worktree(change.__name__)
                change(root)
                self.assertEqual(self.release()["copies"], 0)
                self.assertTrue((root / "src/app.py").exists())

    def test_a_worktree_outside_run_scratch_is_not_touched(self) -> None:
        root = self.root / "desk"
        git(self.repo, "worktree", "add", "-q", "--detach", str(root))
        self.assertEqual(self.release(hours=999)["copies"], 0)
        self.assertTrue(root.exists())

    def test_non_git_checkout_with_unproven_file_is_kept_across_all_ages_and_sweeps(self) -> None:
        # Remove the unrelated seed run dir so removed==0 asserts purely on the copy under test.
        (self.run_dir / "file").unlink()
        self.run_dir.rmdir()
        for place, parent in (("tmp", self.root), ("run", self.runs)):
            for unproven_rel in ("src/unproven.py", "extra-top-level.txt"):
                with self.subTest(place=place, unproven_rel=unproven_rel):
                    copy_dir = parent / f"nogit-{place}-{Path(unproven_rel).stem}"
                    for file, text in self.FILES.items():
                        (copy_dir / file).parent.mkdir(parents=True, exist_ok=True)
                        (copy_dir / file).write_text(text, encoding="utf-8")
                    unproven = copy_dir / unproven_rel
                    unproven.parent.mkdir(parents=True, exist_ok=True)
                    unproven.write_text("only here\n", encoding="utf-8")
                    # First sweep at 30h (> idle_hours) proves file-by-file and leaves unproven file + skeleton.
                    first = self.release(hours=30.0)
                    self.assertEqual(first["removed"], 0)
                    self.assertTrue(unproven.exists())
                    self.assertEqual(unproven.read_text(encoding="utf-8"), "only here\n")
                    # Second sweep at 80h (> protected_idle_hours) must NOT whole-delete the skeleton.
                    second = self.release(hours=80.0)
                    self.assertEqual((second["removed"], second["copies"]), (0, 0))
                    self.assertTrue(unproven.exists())
                    # Clean up fixture before next subTest.
                    for p in sorted(copy_dir.rglob("*"), reverse=True):
                        p.unlink() if p.is_file() or p.is_symlink() else p.rmdir()
                    copy_dir.rmdir()

    def test_non_git_checkout_guarded_direct_and_all_pushed_positive_case(self) -> None:
        # Unproven copy via direct _guarded() at 30h and 80h
        dirty = self.root / "dirty-copy"
        for file, text in self.FILES.items():
            (dirty / file).parent.mkdir(parents=True, exist_ok=True)
            (dirty / file).write_text(text, encoding="utf-8")
        unproven = dirty / "src/only_local.py"
        unproven.write_text("keep me\n", encoding="utf-8")
        # Clean copy where every file is in origin
        clean = self.root / "clean-copy"
        for file, text in self.FILES.items():
            (clean / file).parent.mkdir(parents=True, exist_ok=True)
            (clean / file).write_text(text, encoding="utf-8")
        for hours in (30.0, 80.0):
            self.offset = hours * 3600.0
            sw = scratch.Sweep(
                scratch.worker_scratch_cleanup_settings(self.config),
                repo_root=self.repo, run_root=self.runs, state={}, apply=True, proc=self.proc,
            )
            sw._guarded(dirty, "tmp/dirty-copy")
            self.assertEqual(sw.removed, 0)
            self.assertTrue(unproven.exists())
            self.assertEqual(sw.kept.get("checkout_unsaved"), 1)
        # Clean copy is safely released via file-by-file proof, never bypassed.
        self.offset = 30.0 * 3600.0
        sw_clean = scratch.Sweep(
            scratch.worker_scratch_cleanup_settings(self.config),
            repo_root=self.repo, run_root=self.runs, state={}, apply=True, proc=self.proc,
        )
        sw_clean._guarded(clean, "tmp/clean-copy")
        self.assertEqual((sw_clean.removed, sw_clean.copies, sw_clean.kept), (0, 1, {}))
        self.assertFalse(clean.exists())

    def test_protected_body_and_external_symlink_in_non_git_copy_kept_past_80h(self) -> None:
        outside = self.repo.parent / "outside-ext"
        outside.mkdir()
        ext_file = outside / "secret.txt"
        ext_file.write_text("outside\n", encoding="utf-8")
        copy_dir = self.root / "mixed-copy"
        for file, text in self.FILES.items():
            (copy_dir / file).parent.mkdir(parents=True, exist_ok=True)
            (copy_dir / file).write_text(text, encoding="utf-8")
        protected = copy_dir / "docs/old/tests/sources/body.txt"
        protected.parent.mkdir(parents=True, exist_ok=True)
        protected.write_text("closed\n", encoding="utf-8")
        link = copy_dir / "src/ext.txt"
        link.symlink_to(ext_file)
        opened: list[str] = []
        real_blob = scratch._blob_id
        with mock.patch.object(
            scratch, "_blob_id", lambda p, info: (opened.append(str(p.relative_to(copy_dir))), real_blob(p, info))[1],
        ):
            self.release(hours=30.0)
            self.release(hours=80.0)
        self.assertFalse(any("tests/sources" in item for item in opened))
        self.assertTrue(protected.exists())
        self.assertTrue(link.is_symlink())
        self.assertTrue(ext_file.exists())

    def test_deep_nested_git_and_non_git_checkouts_are_protected(self) -> None:
        deep_git = self.root / "a/b/c/d/e/repo"
        deep_git.parent.mkdir(parents=True)
        git(self.repo, "clone", "-q", str(self.repo), str(deep_git))
        (deep_git / "local.txt").write_text("unsaved\n", encoding="utf-8")
        deep_nogit = self.root / "x/y/z/w/v/copy"
        for file, text in self.FILES.items():
            (deep_nogit / file).parent.mkdir(parents=True, exist_ok=True)
            (deep_nogit / file).write_text(text, encoding="utf-8")
        deep_unproven = deep_nogit / "src/unproven.py"
        deep_unproven.write_text("keep\n", encoding="utf-8")
        self.release(hours=80.0)
        self.assertTrue((deep_git / "local.txt").exists())
        self.assertTrue(deep_unproven.exists())

    def test_mid_sweep_status_flip_and_truth_query_failures_fail_closed(self) -> None:
        state_file = self.repo / ".orchestrator/state.json"
        status_file = self.repo / "ai-status.json"
        state_data = {"workers": {"claude-1": self.worker("2026-12-31T01:00:00Z")}}
        state_file.write_text(json.dumps(state_data), encoding="utf-8")
        status_file.write_text(json.dumps({"tasks": [{"id": "T-1", "status": "done"}]}), encoding="utf-8")
        root = self.unpacked()
        real_blob = scratch._blob_id

        def flip_to_in_progress(path, info):
            status_file.write_text(json.dumps({"tasks": [{"id": "T-1", "status": "in_progress"}]}), encoding="utf-8")
            return real_blob(path, info)

        with mock.patch.object(scratch, "_blob_id", flip_to_in_progress):
            self.offset = 30.0 * 3600.0
            sw = scratch.Sweep(
                scratch.worker_scratch_cleanup_settings(self.config),
                repo_root=self.repo, run_root=self.runs, state=state_data,
                state_file=state_file, status_file=status_file, apply=True, proc=self.proc,
            )
            sw.run()
        self.assertTrue((root / "src/app.py").exists())
        # Corrupt status_file mid-sweep fails closed with state_unknown.
        status_file.write_text("{broken json", encoding="utf-8")
        sw_bad = scratch.Sweep(
            scratch.worker_scratch_cleanup_settings(self.config),
            repo_root=self.repo, run_root=self.runs, state=state_data,
            state_file=state_file, status_file=status_file, apply=True, proc=self.proc,
        )
        rep_bad = sw_bad.run()
        self.assertEqual((rep_bad["removed"], rep_bad["copies"], rep_bad["kept"]), (0, 0, {"state_unknown": 1}))
        self.assertTrue((root / "src/app.py").exists())
        # Invalid schema ("tasks" not a list) and missing status_file also fail closed.
        status_file.write_text(json.dumps({"tasks": "not-a-list"}), encoding="utf-8")
        sw_schema = scratch.Sweep(
            scratch.worker_scratch_cleanup_settings(self.config),
            repo_root=self.repo, run_root=self.runs, state=state_data,
            state_file=state_file, status_file=status_file, apply=True, proc=self.proc,
        )
        self.assertEqual(sw_schema.run()["kept"], {"state_unknown": 1})
        # Unknown worker status fails closed as active_run.
        unknown_worker = {"workers": {"claude-1": self.worker("2026-12-31T01:00:00Z", status="mystery")}}
        self.assertEqual(self.release(hours=80.0, state=unknown_worker)["kept"], {"active_run": 1})
        self.assertTrue((root / "src/app.py").exists())

    def test_six_original_negative_cases_hold_past_both_idle_thresholds(self) -> None:
        outside = self.repo.parent / "neg-outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("external\n", encoding="utf-8")
        # 1. in_use
        used = self.entry("neg-used")
        self.process(777, cwd=used)
        # 2. uncommitted modification (git clone)
        mod = self.root / "neg-mod"
        git(self.repo, "clone", "-q", str(self.repo), str(mod))
        (mod / "src/app.py").write_text("dirty\n", encoding="utf-8")
        # 3. unpushed commit (git clone)
        unpushed = self.root / "neg-unpushed"
        git(self.repo, "clone", "-q", str(self.repo), str(unpushed))
        git(unpushed, "commit", "-q", "--allow-empty", "-m", "local")
        # 4. non-git copy with one file not in git
        nogit = self.root / "neg-nogit"
        for file, text in self.FILES.items():
            (nogit / file).parent.mkdir(parents=True, exist_ok=True)
            (nogit / file).write_text(text, encoding="utf-8")
        (nogit / "src/untracked.py").write_text("not in git\n", encoding="utf-8")
        # 5. directory holding symlink pointing outside
        symdir = self.entry("neg-symdir")
        (symdir / "ext").symlink_to(outside)
        # 6. becomes in_use mid-cleanup
        racing = self.root / "neg-racing"
        for file, text in self.FILES.items():
            (racing / file).parent.mkdir(parents=True, exist_ok=True)
            (racing / file).write_text(text, encoding="utf-8")
        real_blob = scratch._blob_id

        def race_attach(path, info):
            if racing in path.parents and not (self.proc / "888").exists():
                self.process(888, cwd=racing)
            return real_blob(path, info)

        for hours in (30.0, 80.0):
            with self.subTest(hours=hours), mock.patch.object(scratch, "_blob_id", race_attach):
                self.release(hours=hours)
            self.assertTrue((used / "file").exists())
            self.assertTrue(mod.exists())
            self.assertTrue(unpushed.exists())
            self.assertTrue((nogit / "src/untracked.py").exists())
            self.assertTrue((symdir / "ext").is_symlink())
            self.assertTrue((outside / "keep.txt").exists())
            self.assertEqual(sum(p.is_file() for p in racing.rglob("*")), len(self.FILES))

    def test_mid_release_files_interruption_logs_consistent_counts(self) -> None:
        report_dir = self.repo / ".orchestrator/worker-runtime/scratch-cleanup"
        report_dir.mkdir(parents=True)
        root = self.unpacked("partial-exc")
        (root / "src/unproven.py").write_text("stay\n", encoding="utf-8")
        total_files = sum(p.is_file() for p in root.rglob("*"))
        self.config["worker_scratch_cleanup"].update(idle_hours=0, protected_idle_hours=0)
        state_file = self.repo / ".orchestrator/state.json"
        status_file = self.repo / "ai-status.json"
        state_file.write_text(json.dumps(self.state), encoding="utf-8")
        status_file.write_text(json.dumps({"tasks": [{"id": "T-1", "status": "done"}]}), encoding="utf-8")
        request = {
            "settings": scratch.worker_scratch_cleanup_settings(self.config),
            "repo_root": str(self.repo),
            "run_scratch_root": str(self.runs),
            "state_file": str(state_file),
            "status_file": str(status_file),
            "report_dir": str(report_dir),
        }
        real_unlink = Path.unlink
        unlinked = 0

        def fail_on_second(path, *args, **kwargs):
            nonlocal unlinked
            if root in path.parents:
                unlinked += 1
                if unlinked == 2:
                    raise RuntimeError("boom mid release")
            return real_unlink(path, *args, **kwargs)

        argv = ["scratch_cleanup.py", "--request", json.dumps(request), "--apply"]
        with (
            mock.patch.object(Path, "unlink", fail_on_second),
            mock.patch.object(scratch.os, "nice", lambda _inc: 0),
            mock.patch.object(sys, "argv", argv),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            rc = scratch.main()
        self.assertEqual(rc, 1)
        remaining = sum(p.is_file() for p in root.rglob("*"))
        deleted = total_files - remaining
        self.assertEqual(deleted, 1)
        report = json.loads((report_dir / "last-report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["copies"], 1)
        self.assertEqual(report["errors"][0], "RuntimeError: boom mid release")
        rows = [
            json.loads(line)
            for line in next(report_dir.glob("[0-9]*.jsonl")).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(rows), 1)
        self.assertIs(rows[0]["partial"], True)
        self.assertEqual(rows[0]["files"], deleted)
        self.assertEqual(rows[0]["kept_files"], remaining)
        self.assertEqual(rows[0]["files"] + rows[0]["kept_files"], total_files)
        self.assertEqual(rows[0]["bytes"], report["bytes"])

    def test_mid_release_files_attach_logs_exact_file_counts(self) -> None:
        report_dir = self.repo / ".orchestrator/worker-runtime/scratch-cleanup"
        report_dir.mkdir(parents=True)
        root = self.unpacked("partial-attach")
        (root / "src/unproven.py").write_text("stay\n", encoding="utf-8")
        total_files = sum(p.is_file() for p in root.rglob("*"))
        real_unlink, real_clock = Path.unlink, time.monotonic
        late = [0.0]

        def attach_after_first(path, *args, **kwargs):
            real_unlink(path, *args, **kwargs)
            if not late[0]:
                self.process(555, cwd=root)
                late[0] = 6.0

        self.offset = 2.0 * 3600.0
        with (
            mock.patch.object(Path, "unlink", attach_after_first),
            mock.patch.object(scratch.time, "monotonic", lambda: real_clock() + late[0]),
        ):
            sw = scratch.Sweep(
                scratch.worker_scratch_cleanup_settings(self.config),
                repo_root=self.repo, run_root=self.runs, state=self.state,
                apply=True, proc=self.proc, report_dir=report_dir,
            )
            sw.run()
        remaining = sum(p.is_file() for p in root.rglob("*"))
        deleted = total_files - remaining
        self.assertEqual(deleted, 1)
        rows = [
            json.loads(line)
            for line in next(report_dir.glob("[0-9]*.jsonl")).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["files"], deleted)
        self.assertEqual(rows[0]["kept_files"], remaining)
        self.assertEqual(rows[0]["files"] + rows[0]["kept_files"], total_files)

    def test_mid_release_files_sigterm_flushes_partial_audit_record(self) -> None:
        report_dir = self.repo / ".orchestrator/worker-runtime/scratch-cleanup"
        report_dir.mkdir(parents=True)
        root = self.unpacked("partial-sigterm")
        # Add many pushed files so SIGTERM reliably lands mid-release.
        for idx in range(250):
            rel = f"bulk/f-{idx:03d}.txt"
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / rel).write_text(f"bulk-{idx}\n", encoding="utf-8")
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(f"bulk-{idx}\n", encoding="utf-8")
        git(self.repo, "add", "bulk")
        git(self.repo, "commit", "-q", "-m", "bulk")
        git(self.repo, "update-ref", "refs/remotes/origin/dev", "HEAD")
        total_files = sum(p.is_file() for p in root.rglob("*"))
        self.config["worker_scratch_cleanup"].update(idle_hours=0, protected_idle_hours=0)
        state_file = self.repo / ".orchestrator/state.json"
        status_file = self.repo / "ai-status.json"
        state_file.write_text(json.dumps(self.state), encoding="utf-8")
        status_file.write_text(json.dumps({"tasks": [{"id": "T-1", "status": "done"}]}), encoding="utf-8")
        request = {
            "settings": scratch.worker_scratch_cleanup_settings(self.config),
            "repo_root": str(self.repo),
            "run_scratch_root": str(self.runs),
            "state_file": str(state_file),
            "status_file": str(status_file),
            "report_dir": str(report_dir),
        }
        # Wrapper signals stdout once 3 files are unlinked and pauses inside unlink so
        # SIGTERM deterministically hits the deferred-SIGTERM critical section under any load.
        wrapper = (
            "import sys, time\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(THIS_DIR)!r})\n"
            "import scratch_cleanup as sc\n"
            "_orig = Path.unlink\n"
            "_n = [0]\n"
            f"_root = Path({str(root)!r})\n"
            "def _slow(self, *a, **kw):\n"
            "    _orig(self, *a, **kw)\n"
            "    if _root in self.parents:\n"
            "        _n[0] += 1\n"
            "        if _n[0] == 3:\n"
            "            print('READY', flush=True)\n"
            "            time.sleep(0.5)\n"
            "        elif _n[0] > 3:\n"
            "            time.sleep(0.1)\n"
            "Path.unlink = _slow\n"
            "raise SystemExit(sc.main())\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", wrapper, "--request", json.dumps(request), "--apply"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

        def cleanup_proc() -> None:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

        self.addCleanup(cleanup_proc)
        assert proc.stdout is not None and proc.stderr is not None
        ready = proc.stdout.readline().strip()
        self.assertEqual(ready, "READY", proc.stderr.read() if not ready else "")
        proc.terminate()
        rc = proc.wait(timeout=15)
        self.assertEqual(rc, -signal.SIGTERM)
        self.assertFalse((report_dir / "last-report.json").exists())
        remaining = sum(p.is_file() for p in root.rglob("*"))
        deleted = total_files - remaining
        self.assertGreaterEqual(deleted, 1)
        self.assertLess(deleted, total_files)
        rows = [
            json.loads(line)
            for line in next(report_dir.glob("[0-9]*.jsonl")).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(rows), 1)
        self.assertIs(rows[0]["partial"], True)
        self.assertEqual(rows[0]["files"], deleted)
        self.assertEqual(rows[0]["kept_files"], remaining)
        self.assertEqual(rows[0]["files"] + rows[0]["kept_files"], total_files)

    def test_pytest_run_holding_non_git_checkout_is_kept_and_counted(self) -> None:
        base = f"pytest-of-{getpass.getuser()}"
        # Keep 3 newer dummy runs so pytest-1 is eligible for sweeping.
        for number in (2, 3, 4):
            self.entry(f"{base}/pytest-{number}")
        pytest_old = self.root / base / "pytest-1"
        copy_dir = pytest_old / "test_case0" / "checkout"
        for file, text in self.FILES.items():
            (copy_dir / file).parent.mkdir(parents=True, exist_ok=True)
            (copy_dir / file).write_text(text, encoding="utf-8")
        unproven = copy_dir / "src/unproven.py"
        unproven.write_text("keep inside pytest dir\n", encoding="utf-8")
        for hours in (30.0, 80.0):
            with self.subTest(hours=hours):
                report = self.release(hours=hours)
                self.assertTrue(unproven.exists())
                self.assertEqual(report["kept"].get("checkout_unsaved"), 1)

    def test_clones_with_unsaved_work_or_a_stash_are_kept_whole(self) -> None:
        clone = self.run_dir / "clone"
        git(self.repo, "clone", "-q", str(self.repo), str(clone))
        (clone / "src/app.py").write_text("print(2)\n", encoding="utf-8")
        git(clone, "stash", "push", "-q")
        nested = self.unpacked() / "fixture"
        git(self.repo, "clone", "-q", str(self.repo), str(nested))
        report = self.release(hours=30)
        self.assertEqual((report["removed"], report["kept"]), (0, {"unsaved_git": 1}))
        for root in (clone, nested):
            self.assertTrue((root / "docs/a.md").exists())


class RunScratchTests(ScratchCase):
    def test_an_active_run_keeps_its_scratch_until_it_ends(self) -> None:
        path = self.entry("claude-1", self.runs)
        for status in ("running", "waiting_approval", "suspended_approval", "retry_backoff"):
            with self.subTest(status=status):
                state = {"workers": {"claude-1": {"status": status}}}
                self.assertEqual(self.sweep(hours=999, state=state)["kept"], {"active_run": 1})
        ended = {"workers": {"claude-1": {"status": "completed"}}}
        self.assertEqual(self.sweep(hours=23, state=ended)["kept"], {"recent": 1})
        self.assertEqual(self.sweep(hours=25, state=ended)["removed"], 1)
        self.assertFalse(path.exists())

    def test_a_run_the_state_no_longer_records_is_reclaimed(self) -> None:
        path = self.entry("claude-forgotten", self.runs)
        self.assertEqual(self.sweep()["removed"], 1)
        self.assertFalse(path.exists())

    def test_the_same_guards_apply_to_run_scratch(self) -> None:
        clone = self.runs / "claude-1" / "clone"
        git(self.repo, "clone", "-q", str(self.repo), str(clone))
        (clone / "new.txt").write_text("x", encoding="utf-8")
        named = self.entry("claude-2", self.runs)
        used = self.entry("claude-3", self.runs)
        process = self.proc / "4242"
        process.mkdir()
        (process / "cwd").symlink_to(used)
        report = self.sweep(documents=[json.dumps({"next": f"see {named}/file"})])
        self.assertEqual(report["kept"], {"unsaved_git": 1, "mentioned": 1, "in_use": 1})

    def test_equal_names_in_the_two_places_are_told_apart(self) -> None:
        in_tmp, in_runs = self.entry("same"), self.entry("same", self.runs)
        process = self.proc / "4242"
        process.mkdir()
        (process / "cwd").symlink_to(in_runs)
        self.assertEqual(self.sweep()["kept"], {"in_use": 1})
        self.assertEqual((in_tmp.exists(), in_runs.exists()), (False, True))

    def test_the_swept_directory_is_the_one_a_launch_creates(self) -> None:
        captured: dict[str, str] = {}

        def spawn(*_args, env, **_kwargs):
            captured.update(env)
            raise OSError("stop before launching")

        adapter = BaseAdapter(config=self.config, provider_capabilities={})
        with mock.patch("adapters.base.spawn_background_process", side_effect=spawn):
            try:
                adapter.spawn_cli_delivery(
                    DeliveryRequest(agent_id="claude", provider="claude", delivery_mode="cli", message="m"), provider_id="claude",
                    mode="cli", display_name="Claude", command=["true"], notes="", workspace_root=self.repo,
                )
            except OSError:
                pass
        self.assertEqual(Path(captured["ORCH_SCRATCH_DIR"]).parent, scratch.run_scratch_root(self.config))


class SupervisorTests(ScratchCase):
    def setUp(self) -> None:
        super().setUp()
        (self.repo / ".orchestrator/state.json").write_text("{}", encoding="utf-8")
        (self.repo / "ai-status.json").write_text("{}", encoding="utf-8")

    def test_unconfigured_supervisor_never_sweeps(self) -> None:
        state: dict = {}
        with mock.patch.object(scratch.subprocess, "Popen") as popen:
            self.assertFalse(scratch.maintain_worker_scratch({}, state))
        popen.assert_not_called()
        self.assertEqual(state, {})

    def test_the_example_config_is_off(self) -> None:
        """`make bootstrap` copies it, so a test host would sweep its real /tmp."""
        example = json.loads((THIS_DIR / "config.example.json").read_text(encoding="utf-8"))
        self.assertFalse(scratch.worker_scratch_cleanup_settings(example)["enabled"])

    def test_sweep_is_started_once_per_interval(self) -> None:
        state: dict = {}
        with mock.patch.object(scratch.subprocess, "Popen") as popen:
            self.assertTrue(scratch.maintain_worker_scratch(self.config, state))
            self.assertNotIn("last_error", state["worker_scratch_cleanup"])
            self.assertFalse(scratch.maintain_worker_scratch(self.config, state))
            self.assertEqual(popen.call_count, 1)
            state["worker_scratch_cleanup"]["last_started_at"] = "2026-01-01T00:00:00Z"
            self.assertTrue(scratch.maintain_worker_scratch(self.config, state))
            self.assertNotIn("last_error", state["worker_scratch_cleanup"])
        self.assertEqual(popen.call_count, 2)

    def test_disk_pressure_warns_once_and_sweeps_sooner(self) -> None:
        state: dict = {}
        log = self.repo / "ai-activity-log.jsonl"

        def warnings() -> int:
            return log.read_text(encoding="utf-8").count('"disk_pressure"') if log.exists() else 0

        with mock.patch.object(scratch.subprocess, "Popen") as popen:
            self.disk_used = 84.9
            scratch.maintain_worker_scratch(self.config, state)
            self.assertEqual((warnings(), popen.call_count), (0, 1))
            self.disk_used = 85.0
            self.assertTrue(scratch.maintain_worker_scratch(self.config, state))
            self.assertFalse(scratch.maintain_worker_scratch(self.config, state))
            self.assertEqual((warnings(), popen.call_count), (1, 1))
            record = state["worker_scratch_cleanup"]
            half_hour_ago = datetime.now(UTC) - timedelta(minutes=31)
            record["last_started_at"] = half_hour_ago.isoformat()
            scratch.maintain_worker_scratch(self.config, state)
            self.assertEqual(popen.call_count, 2)
            request = json.loads(popen.call_args.args[0][popen.call_args.args[0].index("--request") + 1])
            self.assertTrue(request["pressure"])
            record["disk_pressure"]["alerted_at"] = "2026-01-01T00:00:00Z"
            scratch.maintain_worker_scratch(self.config, state)
            self.assertEqual(warnings(), 2)
            self.disk_used = 50.0
            record["last_started_at"] = half_hour_ago.isoformat()
            self.assertTrue(scratch.maintain_worker_scratch(self.config, state))
            self.assertNotIn("disk_pressure", record)
        self.assertEqual(popen.call_count, 2)

    def test_the_warning_comes_before_the_watchdog_limit(self) -> None:
        settings = supervisor_watchdog.watchdog_settings({})
        self.assertEqual(settings["max_disk_used_percent"], 95.0)
        self.assertEqual(settings["min_disk_free_gb"], 2.0)
        self.assertEqual(settings["max_load_1m"], max(4.0, float(os.cpu_count() or 1) * 4.0))
        self.assertLessEqual(scratch.PRESSURE_USED_PERCENT, settings["max_disk_used_percent"] - 10)

    def test_an_unwritable_warning_does_not_stop_the_sweep(self) -> None:
        state: dict = {}
        self.disk_used = 99.0
        with (
            mock.patch.object(scratch.subprocess, "Popen") as popen,
            mock.patch.object(scratch, "write_activity_log", side_effect=OSError("disk full")),
        ):
            scratch.maintain_worker_scratch(self.config, state)
        self.assertEqual(popen.call_count, 1)
        self.assertNotIn("disk_pressure", state["worker_scratch_cleanup"])
        self.assertIn("disk full", state["worker_scratch_cleanup"]["last_error"])

    def test_build_cache_is_pruned_only_under_pressure(self) -> None:
        (self.repo / ".orchestrator/state.json").write_text("{}", encoding="utf-8")
        (self.repo / "ai-status.json").write_text("{}", encoding="utf-8")
        report_dir = self.repo / ".orchestrator/worker-runtime/scratch-cleanup"
        request = {
            "settings": scratch.worker_scratch_cleanup_settings(self.config), "repo_root": str(self.repo),
            "run_scratch_root": str(self.runs), "state_file": str(self.repo / ".orchestrator/state.json"),
            "status_file": str(self.repo / "ai-status.json"), "report_dir": str(report_dir),
        }
        real, commands = subprocess.run, []

        def run(args, **kwargs):
            if args[0] != "docker":
                return real(args, **kwargs)
            commands.append(args)
            return subprocess.CompletedProcess(args, 0, "id\ttrue\nTotal:\t1.5GB\n", "")

        for extra, expected in (({}, 0), ({"pressure": True}, 1)):
            argv = ["scratch_cleanup.py", "--request", json.dumps({**request, **extra}), "--apply"]
            with (
                mock.patch.object(scratch.subprocess, "run", run),
                mock.patch.object(scratch.os, "nice", lambda _inc: 0),
                mock.patch.object(sys, "argv", argv),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(scratch.main(), 0)
            self.assertEqual(len(commands), expected)
        self.assertEqual(commands[0][:3], ["docker", "builder", "prune"])
        self.assertIn("until=2h", commands[0])
        report = json.loads((report_dir / "last-report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["build_cache"], "Total: 1.5GB")

    def test_launch_failure_is_recorded_and_not_retried_every_tick(self) -> None:
        state: dict = {}
        with mock.patch.object(scratch.subprocess, "Popen", side_effect=OSError("no fork")) as popen:
            scratch.maintain_worker_scratch(self.config, state)
            scratch.maintain_worker_scratch(self.config, state)
        self.assertEqual(popen.call_count, 1)
        self.assertIn("no fork", state["worker_scratch_cleanup"]["last_error"])

    def test_child_process_end_to_end_protects_open_task_and_unproven_copy(self) -> None:
        # Open task with two completed rounds (same agent) + one different agent
        state_data = {
            "workers": {
                "claude-old": {"status": "completed", "task_id": "T-OPEN", "logical_agent_id": "claude", "created_at": "2026-12-31T01:00:00Z"},
                "claude-new": {"status": "completed", "task_id": "T-OPEN", "logical_agent_id": "claude", "created_at": "2026-12-31T02:00:00Z"},
                "codex-old": {"status": "completed", "task_id": "T-OPEN", "logical_agent_id": "codex", "created_at": "2026-12-31T01:30:00Z"},
                "claude-done": {"status": "completed", "task_id": "T-DONE", "logical_agent_id": "claude", "created_at": "2026-12-31T01:00:00Z"},
            }
        }
        status_data = {"tasks": [{"id": "T-OPEN", "status": "review"}, {"id": "T-DONE", "status": "done"}]}
        (self.repo / ".orchestrator/state.json").write_text(json.dumps(state_data), encoding="utf-8")
        (self.repo / "ai-status.json").write_text(json.dumps(status_data), encoding="utf-8")
        for rid in state_data["workers"]:
            rdir = self.entry(rid, self.runs)
            (rdir / "log.txt").write_text("evidence\n", encoding="utf-8")
        # Non-git copies in tmp/ (one with an unproven file, one fully pushed)
        (self.repo / "src").mkdir(exist_ok=True)
        (self.repo / "src/a.py").write_text("print(1)\n", encoding="utf-8")
        (self.repo / "docs").mkdir(exist_ok=True)
        (self.repo / "docs/d.md").write_text("d\n", encoding="utf-8")
        git(self.repo, "add", "src/a.py", "docs/d.md")
        git(self.repo, "commit", "-q", "-m", "tree-e2e")
        git(self.repo, "update-ref", "refs/remotes/origin/dev", "HEAD")
        nogit = self.root / "nogit-e2e"
        self.config["worker_scratch_cleanup"].update(idle_hours=0, protected_idle_hours=0)
        for dest, extra in ((nogit, True), (self.root / "clean-e2e", False)):
            for rel, txt in (("src/a.py", "print(1)\n"), ("docs/d.md", "d\n")):
                (dest / rel).parent.mkdir(parents=True, exist_ok=True)
                (dest / rel).write_text(txt, encoding="utf-8")
            if extra:
                (dest / "src/unproven.py").write_text("stay\n", encoding="utf-8")
        started: list[subprocess.Popen] = []
        real_popen = subprocess.Popen

        def launch(*args, **kwargs):
            started.append(real_popen(*args, **kwargs))
            return started[-1]

        sup_state: dict = {}
        with mock.patch.object(scratch.subprocess, "Popen", side_effect=launch):
            scratch.maintain_worker_scratch(self.config, sup_state)
        report_dir = self.repo / ".orchestrator/worker-runtime/scratch-cleanup"
        self.assertEqual(started[0].wait(timeout=60), 0, (report_dir / "stderr.log").read_text())
        for rid in ("claude-old", "claude-new", "codex-old"):
            self.assertTrue((self.runs / rid / "log.txt").exists(), rid)
        self.assertFalse((self.runs / "claude-done").exists())
        self.assertTrue((nogit / "src/unproven.py").exists())
        self.assertFalse((self.root / "clean-e2e").exists())

    def test_child_process_sweeps_and_the_next_tick_collects_its_report(self) -> None:
        old = self.entry("round-1")
        self.config["worker_scratch_cleanup"].update(idle_hours=0, protected_idle_hours=0)
        started: list[subprocess.Popen] = []
        real = subprocess.Popen

        def launch(*args, **kwargs):
            started.append(real(*args, **kwargs))
            return started[-1]

        state: dict = {}
        with mock.patch.object(scratch.subprocess, "Popen", side_effect=launch):
            scratch.maintain_worker_scratch(self.config, state)
        self.assertNotIn("last_error", state["worker_scratch_cleanup"])
        report_dir = self.repo / ".orchestrator/worker-runtime/scratch-cleanup"
        self.assertEqual(started[0].wait(timeout=60), 0, (report_dir / "stderr.log").read_text())
        self.assertFalse(old.exists())
        self.assertTrue(scratch.maintain_worker_scratch(self.config, state))
        self.assertEqual(state["worker_scratch_cleanup"]["last_report"]["removed"], 1)
        self.assertFalse(scratch.maintain_worker_scratch(self.config, state))
        self.assertIn("worker_scratch_cleanup", (self.repo / "ai-activity-log.jsonl").read_text())
        log_lines = [
            line for line in next(report_dir.glob("[0-9]*.jsonl")).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(log_lines), 1)
        self.assertIn("round-1", log_lines[0])

    def test_every_default_is_settable_through_the_schema(self) -> None:
        schema = json.loads((THIS_DIR / "config.schema.json").read_text(encoding="utf-8"))
        defaults = scratch.worker_scratch_cleanup_settings({})
        self.assertEqual(set(defaults), set(schema["properties"]["worker_scratch_cleanup"]["properties"]))
        validate_config({"worker_scratch_cleanup": defaults}, source="<test>")

    def test_the_supervisor_cycle_calls_it(self) -> None:
        self.assertIs(supervisor.maintain_worker_scratch, scratch.maintain_worker_scratch)
        self.assertIn("maintain_worker_scratch", supervisor.run_once.__code__.co_names)

    def test_overlapping_sweep_does_not_truncate_stderr_or_fork_again(self) -> None:
        report_dir = self.repo / ".orchestrator/worker-runtime/scratch-cleanup"
        report_dir.mkdir(parents=True)
        stderr_log = report_dir / "stderr.log"
        stderr_log.write_text("running sweep stderr\n", encoding="utf-8")
        lock_handle = (report_dir / "sweep.lock").open("w", encoding="utf-8")
        self.addCleanup(lock_handle.close)
        fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state: dict = {}
        with mock.patch.object(scratch.subprocess, "Popen") as popen:
            scratch.maintain_worker_scratch(self.config, state)
        popen.assert_not_called()
        self.assertEqual(stderr_log.read_text(encoding="utf-8"), "running sweep stderr\n")

    def test_mid_sweep_exception_preserves_removed_audit_and_counts(self) -> None:
        first = self.entry("a-first")
        second = self.entry("b-second")
        old_time = time.time() - 10
        os.utime(first, (old_time, old_time))
        report_dir = self.repo / ".orchestrator/worker-runtime/scratch-cleanup"
        report_dir.mkdir(parents=True)
        self.config["worker_scratch_cleanup"].update(idle_hours=0, protected_idle_hours=0)
        request = {
            "settings": scratch.worker_scratch_cleanup_settings(self.config),
            "repo_root": str(self.repo),
            "run_scratch_root": str(self.runs),
            "state_file": str(self.repo / ".orchestrator/state.json"),
            "status_file": str(self.repo / "ai-status.json"),
            "report_dir": str(report_dir),
        }
        real_registered = scratch.Sweep._registered_worktrees

        def fail_after_first(sweep_self):
            if not first.exists():
                raise RuntimeError("git broke mid-sweep")
            return real_registered(sweep_self)

        argv = ["scratch_cleanup.py", "--request", json.dumps(request), "--apply"]
        with (
            mock.patch.object(scratch.Sweep, "_registered_worktrees", fail_after_first),
            mock.patch.object(scratch.os, "nice", lambda _inc: 0),
            mock.patch.object(sys, "argv", argv),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            rc = scratch.main()
        self.assertEqual(rc, 1)
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())
        last_report = json.loads((report_dir / "last-report.json").read_text(encoding="utf-8"))
        self.assertEqual(last_report["removed"], 1)
        self.assertGreater(last_report["bytes"], 0)
        self.assertIn("git broke mid-sweep", " ".join(last_report["errors"]))
        log_files = list(report_dir.glob("[0-9]*.jsonl"))
        self.assertTrue(log_files, "expected daily sweep log to be written on mid-sweep error")
        log_lines = [line for line in log_files[0].read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(log_lines), 1)
        self.assertIn("a-first", log_lines[0])

    def test_activity_log_failure_does_not_block_due_sweeps_and_recovers_once(self) -> None:
        report_dir = self.repo / ".orchestrator/worker-runtime/scratch-cleanup"
        report_dir.mkdir(parents=True)
        (report_dir / "last-report.json").write_text(
            json.dumps({"removed": 1, "bytes": 1024, "kept": {}, "errors": [], "truncated": False}),
            encoding="utf-8",
        )
        state: dict = {}
        with (
            mock.patch.object(scratch.subprocess, "Popen") as popen,
            mock.patch.object(scratch, "write_activity_log", side_effect=PermissionError("read-only")),
        ):
            for cycle in range(6):
                if cycle > 0:
                    state["worker_scratch_cleanup"]["last_started_at"] = "2026-01-01T00:00:00Z"
                scratch.maintain_worker_scratch(self.config, state)
        self.assertEqual(popen.call_count, 6)
        self.assertIn("PermissionError", state["worker_scratch_cleanup"]["last_error"])

        self.assertTrue(scratch.maintain_worker_scratch(self.config, state))
        self.assertEqual(state["worker_scratch_cleanup"]["last_report"]["removed"], 1)
        self.assertNotIn("last_error", state["worker_scratch_cleanup"])
        activity_lines = [
            line for line in (self.repo / "ai-activity-log.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(activity_lines), 1)
        self.assertIn("worker_scratch_cleanup", activity_lines[0])

        self.assertFalse(scratch.maintain_worker_scratch(self.config, state))
        activity_lines_after = [
            line for line in (self.repo / "ai-activity-log.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(activity_lines_after), 1)

    def test_corrupt_report_does_not_block_due_sweeps_or_retry_forever(self) -> None:
        report_dir = self.repo / ".orchestrator/worker-runtime/scratch-cleanup"
        report_dir.mkdir(parents=True)
        corrupt_text = "{not valid json"
        (report_dir / "last-report.json").write_text(corrupt_text, encoding="utf-8")
        real_loads = scratch.json.loads
        corrupt_parse_calls = 0

        def counting_loads(text, *args, **kwargs):
            nonlocal corrupt_parse_calls
            if text == corrupt_text:
                corrupt_parse_calls += 1
            return real_loads(text, *args, **kwargs)

        state: dict = {}
        with (
            mock.patch.object(scratch.subprocess, "Popen") as popen,
            mock.patch.object(scratch.json, "loads", side_effect=counting_loads),
        ):
            scratch.maintain_worker_scratch(self.config, state)
            self.assertIn("last_error", state["worker_scratch_cleanup"])
            self.assertFalse(scratch.maintain_worker_scratch(self.config, state))
            for _ in range(5):
                state["worker_scratch_cleanup"]["last_started_at"] = "2026-01-01T00:00:00Z"
                scratch.maintain_worker_scratch(self.config, state)
                self.assertNotIn("last_error", state["worker_scratch_cleanup"])
        self.assertEqual(popen.call_count, 6)
        self.assertEqual(corrupt_parse_calls, 1)

    def test_mid_sweep_exception_places_abort_reason_first_after_many_item_errors(self) -> None:
        base_time = time.time() - 100
        for idx in range(11):
            path = self.entry(f"item-{idx:02d}")
            os.utime(path, (base_time + idx, base_time + idx))
        report_dir = self.repo / ".orchestrator/worker-runtime/scratch-cleanup"
        report_dir.mkdir(parents=True)
        self.config["worker_scratch_cleanup"].update(idle_hours=0, protected_idle_hours=0)
        request = {
            "settings": scratch.worker_scratch_cleanup_settings(self.config),
            "repo_root": str(self.repo),
            "run_scratch_root": str(self.runs),
            "state_file": str(self.repo / ".orchestrator/state.json"),
            "status_file": str(self.repo / "ai-status.json"),
            "report_dir": str(report_dir),
        }
        real_registered = scratch.Sweep._registered_worktrees

        def fail_after_ten_errors(sweep_self):
            if len(sweep_self.errors) >= 10:
                raise RuntimeError("cannot list worktrees: FATAL")
            return real_registered(sweep_self)

        argv = ["scratch_cleanup.py", "--request", json.dumps(request), "--apply"]
        stderr_buf = io.StringIO()
        with (
            mock.patch.object(scratch.Sweep, "_remove", staticmethod(lambda _path: None)),
            mock.patch.object(scratch.Sweep, "_registered_worktrees", fail_after_ten_errors),
            mock.patch.object(scratch.os, "nice", lambda _inc: 0),
            mock.patch.object(sys, "argv", argv),
            contextlib.redirect_stderr(stderr_buf),
        ):
            rc = scratch.main()
        self.assertEqual(rc, 1)
        last_report = json.loads((report_dir / "last-report.json").read_text(encoding="utf-8"))
        stderr_report = json.loads(stderr_buf.getvalue().splitlines()[0])
        self.assertGreaterEqual(last_report["error_count"], 11)
        self.assertEqual(len(last_report["errors"]), 10)
        self.assertEqual(last_report["errors"][0], "RuntimeError: cannot list worktrees: FATAL")
        self.assertEqual(stderr_report["errors"][0], "RuntimeError: cannot list worktrees: FATAL")

    def test_sigterm_preserves_already_removed_entries_in_sweep_log(self) -> None:
        base_time = time.time() - 200
        names = [f"item-{idx:02d}" for idx in range(80)]
        for idx, name in enumerate(names):
            path = self.entry(name)
            os.utime(path, (base_time + idx, base_time + idx))
        report_dir = self.repo / ".orchestrator/worker-runtime/scratch-cleanup"
        report_dir.mkdir(parents=True)
        self.config["worker_scratch_cleanup"].update(idle_hours=0, protected_idle_hours=0)
        request = {
            "settings": scratch.worker_scratch_cleanup_settings(self.config),
            "repo_root": str(self.repo),
            "run_scratch_root": str(self.runs),
            "state_file": str(self.repo / ".orchestrator/state.json"),
            "status_file": str(self.repo / "ai-status.json"),
            "report_dir": str(report_dir),
        }
        proc = subprocess.Popen(
            [sys.executable, str(THIS_DIR / "scratch_cleanup.py"), "--request", json.dumps(request), "--apply"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

        def cleanup_proc() -> None:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stderr is not None:
                proc.stderr.close()

        self.addCleanup(cleanup_proc)
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            deleted_count = sum(1 for name in names if not (self.root / name).exists())
            if deleted_count >= 2:
                break
            time.sleep(0.01)
        proc.terminate()
        rc = proc.wait(timeout=15)
        self.assertEqual(rc, -signal.SIGTERM)
        self.assertFalse((report_dir / "last-report.json").exists())
        deleted = {f"tmp/{name}" for name in names if not (self.root / name).exists()}
        self.assertGreaterEqual(len(deleted), 2)
        self.assertLess(len(deleted), len(names))
        log_files = list(report_dir.glob("[0-9]*.jsonl"))
        self.assertEqual(len(log_files), 1)
        rows = [
            json.loads(line)
            for line in log_files[0].read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        logged_names = [row["name"] for row in rows]
        self.assertEqual(len(logged_names), len(set(logged_names)))
        self.assertGreaterEqual(len(logged_names), max(1, len(deleted) - 1))
        self.assertTrue(set(logged_names).issubset(deleted))
        for row in rows:
            self.assertIs(row["applied"], True)
            self.assertIn("ts", row)
            self.assertGreater(row["bytes"], 0)
            self.assertIn("idle_hours", row)


if __name__ == "__main__":
    unittest.main()
