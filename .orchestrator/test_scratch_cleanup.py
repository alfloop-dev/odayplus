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

    def test_unsaved_git_work_gets_the_longer_period(self) -> None:
        clone = self.root / "clone"
        git(self.repo, "clone", "-q", str(self.repo), str(clone))
        dirty = self.root / "dirty"
        git(self.repo, "clone", "-q", str(self.repo), str(dirty))
        (dirty / "new.txt").write_text("x", encoding="utf-8")
        ahead = self.root / "ahead"
        git(self.repo, "clone", "-q", str(self.repo), str(ahead))
        git(ahead, "commit", "-q", "--allow-empty", "-m", "local only")
        self.assertEqual(self.sweep(hours=30)["kept"], {"unsaved_git": 2})
        self.assertFalse(clone.exists())
        self.assertEqual(self.sweep(hours=80)["removed"], 2)

    def test_path_mentioned_by_the_board_gets_the_longer_period(self) -> None:
        path = self.entry("evidence")
        note = json.dumps({"next": f"see {path}/file."})
        self.assertEqual(self.sweep(hours=30, documents=[note])["kept"], {"mentioned": 1})
        self.assertEqual(self.sweep(hours=80, documents=[note])["removed"], 1)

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

    def test_the_current_run_of_an_open_task_keeps_its_checkouts(self) -> None:
        root = self.unpacked()
        for status in ("in_progress", "review", "review_approved"):
            with self.subTest(status=status):
                self.assertEqual(self.release(tasks={"T-1": status})["copies"], 0)
        # Another agent's run does not replace it; the same agent's next round does.
        self.state["workers"]["codex-1"] = self.worker("2026-12-31T02:00:00Z", logical_agent_id="codex")
        self.assertEqual(self.release(tasks={"T-1": "review"})["copies"], 0)
        self.assertTrue(root.exists())
        self.state["workers"]["claude-2"] = self.worker("2026-12-31T03:00:00Z")
        self.assertEqual(self.release(tasks={"T-1": "review"})["copies"], 1)
        self.assertFalse(root.exists())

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
        limit = supervisor_watchdog.watchdog_settings({})["max_disk_used_percent"]
        self.assertEqual(limit, 95.0)
        self.assertLessEqual(scratch.PRESSURE_USED_PERCENT, limit - 10)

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
