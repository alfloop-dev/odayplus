#!/usr/bin/env python3
"""Acceptance tests for reclaiming worker scratch space.

Nothing owned worker-runtime/scratch or the checkouts workers copy to /tmp, so
both grew until the disk filled. The cases that matter are the ways a sweep does
damage: deleting what a live process, an open card or a registered worktree still
uses, deleting content that exists nowhere else, or leaving no true record of
what it deleted.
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
import traceback
import unittest
from collections.abc import Iterator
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


SAVED = "x" * 128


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
        (self.repo / ".gitignore").write_text(
            ".venv\n__pycache__\n*.receipt\n.orchestrator\n/ai-*\n", encoding="utf-8",
        )
        (self.repo / "saved.txt").write_text(SAVED, encoding="utf-8")
        self.publish()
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

    def publish(self) -> None:
        """Commit what the repository holds and have a remote branch reach it."""
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "published")
        git(self.repo, "update-ref", "refs/remotes/origin/dev", "HEAD")

    def entry(self, name: str, root: Path | None = None, text: str = SAVED) -> Path:
        """A leftover. By default a pushed commit holds its one file."""
        path = (root or self.root) / name
        path.mkdir(parents=True)
        (path / "file").write_text(text, encoding="utf-8")
        return path

    def receipt(self, run: str, task: str | None = "T-1", **fields) -> None:
        """What worker_runner leaves for every run it started."""
        path = self.runs.with_name("status") / f"{run}.json"
        path.parent.mkdir(exist_ok=True)
        prompt = "你被喚醒了。\n\n" + (f"Task ID: {task}\n" if task else "") + "原因: owned\n"
        path.write_text(json.dumps({
            "run_id": run, "status": "completed", "command": ["claude", "-p", prompt],
            "started_at": "2026-12-31T01:00:00Z", "finished_at": "2026-12-31T02:00:00Z", **fields,
        }), encoding="utf-8")

    def truth(self, state=None, documents=(), tasks=None) -> None:
        """Write the runtime state and the board a sweep reads."""
        (self.repo / ".orchestrator/state.json").write_text(json.dumps(state or {}), encoding="utf-8")
        board = [{"id": task, "status": status} for task, status in (tasks or {"T-1": "done"}).items()]
        (self.repo / "ai-status.json").write_text(
            json.dumps({"tasks": board, "notes": [json.loads(text) for text in documents]}), encoding="utf-8",
        )

    def make(self, **settings) -> scratch.Sweep:
        self.config["worker_scratch_cleanup"].update(settings)
        return scratch.Sweep(
            scratch.worker_scratch_cleanup_settings(self.config), repo_root=self.repo, run_root=self.runs,
            state_file=self.repo / ".orchestrator/state.json", status_file=self.repo / "ai-status.json",
            apply=True, proc=self.proc,
        )

    def sweep(
        self, *, hours: float = 30.0, state=None, documents=(), tasks=None, apply=True, failures=0, **settings,
    ):
        self.offset = hours * 3600.0
        self.truth(state, documents, tasks)
        sweep = self.make(**settings)
        sweep.apply = apply
        report = sweep.run()
        self.assertEqual(len(report["errors"]), failures, report["errors"])
        return report

    @property
    def report_dir(self) -> Path:
        return self.repo / ".orchestrator/worker-runtime/scratch-cleanup"

    def rows(self) -> list[dict]:
        logs = sorted(self.report_dir.glob("[0-9]*.jsonl"))
        return [json.loads(line) for log in logs for line in log.read_text(encoding="utf-8").splitlines()]

    def cycle(self, inject: str = "", hours: float = 30.0, proc: Path | None = None) -> int:
        """One sweep the way the supervisor starts it: `maintain_worker_scratch` and a process of its own.

        `inject` runs in that process before its `main`, with the module as `sc`.
        Forking skips a second of imports; `SupervisorTests` start the real command.
        """
        self.offset = hours * 3600.0
        started: list[int] = []
        real = subprocess.Popen

        def launch(args, *, stderr, **_kwargs):
            started.append(os.fork())
            if started[0]:
                return mock.Mock(poll=lambda: None)
            code = 70
            try:
                subprocess.Popen = real
                os.dup2(stderr.fileno(), 2)
                os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
                sys.stdout, sys.stderr = open(1, "w", closefd=False), open(2, "w", closefd=False)  # noqa: SIM115
                sys.argv = args[1:]
                scratch.Sweep.__init__.__kwdefaults__["proc"] = proc or self.proc
                exec(inject, {  # noqa: S102
                    "sc": scratch, "os": os, "signal": signal, "subprocess": subprocess, "sys": sys, "Path": Path,
                })
                code = scratch.main()
            except BaseException:
                traceback.print_exc()
            finally:
                sys.stderr.flush()
                os._exit(code)

        with (
            mock.patch.object(scratch.subprocess, "Popen", side_effect=launch),
            mock.patch.object(scratch.os, "nice", lambda _by: 0),
        ):
            scratch.maintain_worker_scratch(self.config, {})
        self.assertEqual(len(started), 1)
        deadline = time.monotonic() + 120.0
        while True:
            ended, status = os.waitpid(started[0], os.WNOHANG)
            if ended:
                return os.waitstatus_to_exitcode(status)
            if time.monotonic() > deadline:
                os.kill(started[0], signal.SIGKILL)  # Ours, and not reaped yet.
            time.sleep(0.005)


def files_in(root: Path) -> dict[str, int]:
    """Every file below `root` with the space it takes."""
    return {
        str(path.relative_to(root)): path.lstat().st_blocks * 512
        for path in root.rglob("*") if path.is_symlink() or not path.is_dir()
    }


class SweepTests(ScratchCase):
    def test_idle_entry_is_removed_and_reported(self) -> None:
        path = self.entry("round-1")
        loose = self.root / "notes.txt"
        loose.write_text(SAVED, encoding="utf-8")
        report = self.sweep()
        self.assertFalse(path.exists() or loose.exists())
        self.assertEqual(report["removed"], 2)
        self.assertGreater(report["bytes"], 0)

    def test_recent_entry_is_kept(self) -> None:
        path = self.entry("round-1")
        self.assertEqual(self.sweep(hours=23)["kept"], {"recent": 1})
        self.assertTrue(path.exists())

    def test_what_no_pushed_commit_holds_is_kept_and_listed(self) -> None:
        """Whatever its name, layout or age: nothing can tell it from somebody's only copy."""
        kinds = {"note": "only here\n", "pytest-of-else": "log\n"}
        for name, text in kinds.items():
            self.entry(name, text=text)
        (self.root / "loose.txt").write_text("only here\n", encoding="utf-8")
        (self.root / "partly").mkdir()
        (self.root / "partly/saved").write_text(SAVED, encoding="utf-8")
        (self.root / "partly/new").write_text("only here\n", encoding="utf-8")
        for hours in (30, 999):
            report = self.sweep(hours=hours)
            self.assertEqual((report["removed"], report["kept"]), (0, {"unproven": 4}))
        undecided = report["undecided"]
        self.assertEqual((undecided["count"], undecided["largest"][0]["name"]), (4, "tmp/partly"))
        self.assertEqual({item["because"] for item in undecided["largest"]}, {"unproven"})
        self.assertEqual(len(files_in(self.root)), 5)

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
        self.assertEqual(self.sweep(hours=9999)["kept"], {"git_checkout": 1})

    def test_unreadable_worktree_list_stops_the_sweep(self) -> None:
        path = self.entry("round-1")
        (self.repo / ".git" / "HEAD").unlink()
        with self.assertRaises(RuntimeError):
            self.sweep()
        self.assertTrue(path.exists())

    def test_a_repository_of_its_own_is_kept_past_all_idle_thresholds(self) -> None:
        """Tags, reflogs, stashes, settings and hooks are not in any pushed commit."""
        def untracked(root: Path) -> None:
            (root / "new.txt").write_text("x", encoding="utf-8")

        def modified(root: Path) -> None:
            (root / "saved.txt").write_text("changed\n", encoding="utf-8")

        def stashed(root: Path) -> None:
            modified(root)
            git(root, "stash", "push", "-q")

        def ahead(root: Path) -> None:
            git(root, "commit", "-q", "--allow-empty", "-m", "local only")

        def only_tagged(root: Path) -> None:
            ahead(root)
            git(root, "tag", "keep")
            git(root, "reset", "-q", "--hard", "HEAD~1")

        def only_in_reflog(root: Path) -> None:
            ahead(root)
            git(root, "reset", "-q", "--hard", "HEAD~1")

        changes = (untracked, modified, stashed, ahead, only_tagged, only_in_reflog)
        for change in changes:
            root = self.root / change.__name__ / "a/b/c/d/e"
            git(self.repo, "clone", "-q", str(self.repo), str(root))
            change(root)
        before = files_in(self.root)
        for hours in (30, 80, 999):
            with self.subTest(hours=hours):
                report = self.sweep(hours=hours)
                self.assertEqual((report["removed"], report["kept"]), (0, {"git_checkout": len(changes)}))
                self.assertEqual(files_in(self.root), before)

    def test_path_mentioned_by_the_board_is_kept_past_all_idle_thresholds(self) -> None:
        path = self.entry("evidence")
        note = json.dumps({"next": f"see {path}/file."})
        for hours in (30, 80, 999):
            with self.subTest(hours=hours):
                self.assertEqual(self.sweep(hours=hours, documents=[note])["kept"], {"mentioned": 1})
                self.assertTrue(path.exists())
        self.assertEqual(self.sweep(hours=80, documents=[])["removed"], 1)
        self.assertFalse(path.exists())

    def test_links_are_kept_unless_a_commit_holds_them(self) -> None:
        target = self.repo.parent / "target"
        target.mkdir()
        (target / "keep").write_text(SAVED, encoding="utf-8")
        (self.root / "link").symlink_to(target)
        inside = self.entry("inside")
        (inside / "latest").symlink_to("file")
        self.assertEqual(self.sweep(hours=999)["kept"], {"external_symlink": 1, "unproven": 1})
        os.symlink("file", self.repo / "latest")
        self.publish()
        self.assertEqual(self.sweep(hours=999)["removed"], 1)
        self.assertEqual((inside.exists(), (target / "keep").exists()), (False, True))

    def test_an_entry_that_cannot_be_removed_does_not_stop_the_sweep(self) -> None:
        """A container leaves files of another account: deleting them then fails."""
        stuck, later = self.entry("stuck"), self.entry("later")
        os.utime(stuck, (1, 1))  # The sweep starts with the oldest.
        real = Path.unlink

        def unlink(path, *args, **kwargs):
            if path.parent == stuck:
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return real(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", unlink):
            report = self.sweep(failures=1)
        self.assertEqual((report["removed"], report["kept"]), (1, {"changed": 1}))
        self.assertIn("Permission denied", report["errors"][0])
        self.assertEqual((files_in(stuck), later.exists()), ({"file": 4096}, False))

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
        self.assertEqual(self.sweep(hours=9999)["kept"], {"git_checkout": 1})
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


class CheckoutCase(ScratchCase):
    FILES = {"README.md": "project\n", "src/app.py": "print(1)\n", "src/empty.py": "", "docs/a.md": "a\n"}

    def setUp(self) -> None:
        super().setUp()
        (self.repo / "saved.txt").unlink()
        self.fill(self.repo)
        self.publish()
        # The round's own notes keep the entry, so its checkouts are judged on their own.
        self.run_dir = self.entry("claude-1", self.runs, text="what this round found\n")
        self.receipt("claude-1")

    def fill(self, root: Path, files: dict[str, str] | None = None) -> Path:
        for name, text in (files or self.FILES).items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text, encoding="utf-8")
        return root

    def unpacked(self, name: str = "base") -> Path:
        """What `git archive | tar x` leaves: the files of a commit without its history."""
        return self.fill(self.run_dir / name)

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
        return self.sweep(hours=hours, **kwargs)

    def whole_and_partial(self) -> Iterator[tuple[str, Path]]:
        """The same files as an entry that goes whole and as a checkout that goes file by file."""
        yield "entry", self.fill(self.root / "whole")
        yield "files", self.unpacked()


class CheckoutTests(CheckoutCase):
    """A finished run's project checkouts go early; anything only they hold does not."""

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
        self.assertEqual(len(files_in(root)), len(self.FILES))

    def test_a_file_no_pushed_commit_holds_is_kept(self) -> None:
        root = self.unpacked()
        (root / "src/app.py").write_text("print(2)\n", encoding="utf-8")
        (root / "src/new_test.py").write_text("only here\n", encoding="utf-8")
        (root / "src/__pycache__").mkdir()
        (root / "src/__pycache__/notes.pyc").write_text("not compiled from anything\n", encoding="utf-8")
        (root / "src/notes.pyc").write_text("nor this\n", encoding="utf-8")
        for hours in (2, 30, 80, 999):
            report = self.release(hours=hours)
            self.assertEqual(set(files_in(root)), {"src/app.py", "src/new_test.py", "src/notes.pyc", "src/__pycache__/notes.pyc"})
            self.assertEqual(report["removed"], 0)

    def test_a_partial_copy_is_judged_by_its_content_not_its_layout(self) -> None:
        """What an interrupted cleanup or unpacking leaves looks like no checkout at all."""
        for place, parent in (("tmp", self.root), ("run", self.run_dir.parent)):
            root = parent / "part-2"
            self.receipt("part-2")
            self.fill(root, {".orchestrator/only_here.py": "unsaved\n", ".orchestrator/app.py": "print(1)\n"})
            for hours in (30, 80, 999):
                with self.subTest(place=place, hours=hours):
                    self.release(hours=hours)
                    self.assertEqual(set(files_in(root)), {".orchestrator/only_here.py", ".orchestrator/app.py"})
            (root / ".orchestrator/only_here.py").unlink()
            self.release(hours=30)
            self.assertFalse(root.exists())

    def test_a_file_only_a_local_commit_holds_is_kept(self) -> None:
        (self.repo / "src/local.py").write_text("not pushed\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "local only")
        git(self.repo, "tag", "local")
        root = self.unpacked()
        (root / "src/local.py").write_text("not pushed\n", encoding="utf-8")
        self.release()
        self.assertEqual(set(files_in(root)), {"src/local.py"})

    def test_nothing_goes_when_git_cannot_list_what_is_pushed(self) -> None:
        root = self.unpacked()
        git(self.repo, "update-ref", "-d", "refs/remotes/origin/dev")
        self.assertEqual(self.release()["copies"], 0)
        git(self.repo, "update-ref", "refs/remotes/origin/dev", "HEAD")
        real = scratch.Sweep._git

        def broken(sweep_self, *args, **kwargs):
            if "rev-list" in args:
                return subprocess.CompletedProcess(args, 128, "", "bad object")
            return real(sweep_self, *args, **kwargs)

        with mock.patch.object(scratch.Sweep, "_git", broken):
            self.assertEqual(self.release(failures=1)["copies"], 0)
        self.assertEqual(len(files_in(root)), len(self.FILES))

    def test_protected_bodies_are_never_opened_nor_shown_to_git(self) -> None:
        protected = ("docs/old/tests/sources/body.txt", "tests/test_listing_production_asset.py.txt")
        self.fill(self.repo, dict.fromkeys(protected, "closed\n"))
        self.publish()
        root = self.fill(self.unpacked(), dict.fromkeys(protected, "closed\n"))
        tree = self.worktree()
        whole = self.fill(self.root / "other", {protected[0]: "closed\n", "README.md": "project\n"})
        opened: list[Path] = []
        asked: list[str] = []
        real_blob, real_git = scratch._blob_id, scratch.Sweep._git

        def watched(sweep_self, *args, **kwargs):
            asked.append(args[1])
            return real_git(sweep_self, *args, **kwargs)

        with (
            mock.patch.object(scratch, "_blob_id", lambda path, info: (opened.append(path), real_blob(path, info))[1]),
            mock.patch.object(scratch.Sweep, "_git", watched),
        ):
            report = self.release(hours=80)
        self.assertEqual({str(path.relative_to(root)) for path in opened}, set(self.FILES))
        self.assertNotIn(str(tree), asked)
        self.assertEqual((report["copies"], len(files_in(tree)), len(files_in(whole))), (1, len(self.FILES) + 4, 2))
        self.assertEqual(set(files_in(root)), set(protected))

    def test_links_to_the_outside_are_never_followed(self) -> None:
        outside = self.fill(self.repo.parent / "outside")
        root = self.unpacked()
        (root / "vendored").symlink_to(outside)
        (root / "src/link.py").symlink_to(outside / "src/app.py")
        (self.run_dir / "linked").symlink_to(self.repo)
        for hours in (2, 30, 80):
            self.release(hours=hours)
        self.assertEqual(len(files_in(outside)), len(self.FILES))
        self.assertTrue((self.repo / "src/app.py").exists())
        self.assertEqual(set(files_in(root)), {"vendored", "src/link.py"})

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

    def test_an_entry_taken_during_the_comparison_loses_nothing(self) -> None:
        real = scratch._blob_id
        for pid, (kind, root) in enumerate(self.whole_and_partial(), 1):
            def hash_then_attach(path, info, pid=pid, root=root):
                if root in path.parents and not (self.proc / str(pid)).exists():
                    self.process(pid, cwd=root)
                return real(path, info)

            with self.subTest(kind=kind), mock.patch.object(scratch, "_blob_id", hash_then_attach):
                self.release(hours=30)
                self.assertEqual(len(files_in(root)), len(self.FILES))

    def test_the_first_sign_of_use_ends_it_without_another_deletion(self) -> None:
        """No clock moves here: a process table even milliseconds old is not good enough."""
        for kind, root in self.whole_and_partial():
            for after in range(1, len(self.FILES) + 3):  # Every file, then every directory but the last.
                with self.subTest(kind=kind, after=after):
                    self.fill(root)
                    deleted: list[Path] = []
                    real = {"unlink": Path.unlink, "rmdir": Path.rmdir}

                    def then_attach(name, real=real, deleted=deleted, root=root, after=after):
                        def act(path, *args, **kwargs):
                            real[name](path, *args, **kwargs)
                            if path == root or root in path.parents:
                                deleted.append(path)
                                if len(deleted) == after:
                                    self.process(after, cwd=root)
                        return act

                    with (
                        mock.patch.object(Path, "unlink", then_attach("unlink")),
                        mock.patch.object(Path, "rmdir", then_attach("rmdir")),
                    ):
                        report = self.release(hours=30)
                    self.assertEqual(len(deleted), after)
                    self.assertTrue(root.is_dir())
                    self.assertEqual(len(files_in(root)), max(0, len(self.FILES) - after))
                    self.assertEqual((report["partial"], report["removed"], report["kept"]["in_use"]), (1, 0, 1))
                    subprocess.run(["rm", "-rf", str(self.proc / str(after)), str(root)], check=True)

    def test_changes_during_the_deletion_are_seen(self) -> None:
        """The outermost directory shows none of these."""
        def rewritten(root: Path) -> None:
            (root / "src/empty.py").write_text("now it holds work\n", encoding="utf-8")

        def added(root: Path) -> None:
            (root / "src/new.py").write_text("came late\n", encoding="utf-8")

        def moved_away(root: Path) -> None:
            outside = self.repo.parent / f"moved-{root.parent.name}"
            (root / "src").rename(outside)
            (root / "src").symlink_to(outside)

        expected = {rewritten: {"src/empty.py"}, added: {"src/new.py"}, moved_away: {"src"}}
        real = scratch.Sweep._delete_file
        for kind, parent in (("entry", self.root), ("files", self.run_dir)):
            for change, left in expected.items():
                with self.subTest(kind=kind, change=change.__name__):
                    root = self.fill(parent / change.__name__)
                    done: list[Path] = []

                    def delete_then_change(sweep_self, release, path, *args, root=root, change=change, done=done):
                        if not done:
                            done.append(path)
                            change(root)
                        return real(sweep_self, release, path, *args)

                    with mock.patch.object(scratch.Sweep, "_delete_file", delete_then_change):
                        report = self.release(hours=30)
                    self.assertEqual(set(files_in(root)), left)
                    if change is moved_away:
                        self.assertEqual(len(files_in(self.repo.parent / f"moved-{root.parent.name}")), 2)
                    self.assertEqual(report["removed"], 0)

    def test_a_mount_or_a_registration_that_appears_ends_it(self) -> None:
        mounts = [[]]
        added = self.repo / ".git/worktrees/late"
        changes = {
            "mount": lambda root: mounts[0].append(f"{root}/src"),
            "worktree": lambda root: (added.mkdir(parents=True), (added / "gitdir").write_text(f"{root}/src/.git\n"),
                                      (added / "commondir").write_text("../..\n"), (added / "HEAD").write_text("ref: refs/heads/main\n")),
        }
        for reason, change in changes.items():
            for kind, parent in (("entry", self.root), ("files", self.run_dir)):
                with self.subTest(reason=reason, kind=kind):
                    root = self.fill(parent / reason)
                    real, done = Path.unlink, []

                    def unlink_then_change(path, *args, real=real, done=done, change=change, root=root, **kwargs):
                        real(path, *args, **kwargs)
                        if not done and root in path.parents:
                            done.append(path)
                            change(root)

                    with (
                        mock.patch.object(Path, "unlink", unlink_then_change),
                        mock.patch.object(scratch._MOUNTS, "points", lambda: mounts[0]),
                    ):
                        report = self.release(hours=30)
                    self.assertEqual((len(files_in(root)), report["kept"].get(reason)), (len(self.FILES) - 1, 1))
                    mounts[0] = []
                    subprocess.run(["rm", "-rf", str(added)], check=True)

    def test_the_mount_list_is_read_again_only_when_the_kernel_reports_a_change(self) -> None:
        listed = self.repo.parent / "mountinfo"
        line = "36 35 98:0 /mnt1 {} rw,noatime master:1 - ext3 /dev/root rw\n"
        listed.write_text(line.format("/"), encoding="utf-8")
        mounts = scratch._Mounts(str(listed))
        self.assertEqual(mounts.points(), ["/"])
        listed.write_text(line.format("/") + line.format("/a\\040b"), encoding="utf-8")
        self.assertEqual(mounts.points(), ["/"])
        mounts._watch = (mounts._watch[0], mock.Mock(poll=lambda _timeout: [(0, 0)]))
        self.assertEqual(mounts.points(), ["/", "/a b"])
        self.assertIn("/proc", scratch._Mounts().points())

    def test_every_round_of_an_open_task_is_kept_across_all_ages(self) -> None:
        """History keeps 200 runs, so most rounds are known by their receipts alone."""
        roots = [self.unpacked()]
        for run_id in ("claude-2", "codex-1"):
            roots.append(self.fill(self.entry(run_id, self.runs) / "base"))
            self.receipt(run_id)
        recorded = {"workers": {"claude-2": {"status": "completed", "task_id": "T-1"}}}
        for status in ("in_progress", "review", "review_approved", "blocked", "todo", "", "unknown"):
            for hours in (2, 30, 80, 999):
                with self.subTest(status=status, hours=hours):
                    report = self.release(hours=hours, tasks={"T-1": status}, state=recorded)
                    self.assertEqual((report["removed"], report["copies"], report["kept"]), (0, 0, {"open_task": 3}))
        self.assertEqual(self.release(tasks={"T-1": "done"}, state=recorded)["copies"], 3)
        self.assertFalse(any(root.exists() for root in roots))

    def test_a_round_gives_its_copies_back_once_a_later_one_ended(self) -> None:
        """Two rounds of one card. While anything is going, or under review, both stay whole."""
        rounds = {
            "claude-20261231T010000Z-aaaaaaaa": ("2026-12-31T01:00:00Z", "2026-12-31T02:00:00Z"),
            "claude-20261231T030000Z-bbbbbbbb": ("2026-12-31T03:00:00Z", "2026-12-31T04:00:00Z"),
            "codex-20261231T021000Z-cccccccc": ("2026-12-31T02:10:00Z", "2026-12-31T02:40:00Z"),
        }
        copies = {}
        for run_id, (started, finished) in rounds.items():
            self.receipt(run_id, started_at=started, finished_at=finished)
            entry = self.entry(run_id, self.runs, text="what this round found\n")
            copies[run_id] = [self.fill(entry / name) for name in ("baseline", "candidate")]
        first, second, review = copies

        def held() -> int:
            return sum(root.exists() for roots in copies.values() for root in roots)

        self.receipt(second, status="running", started_at=rounds[second][0], finished_at=None)
        self.release(hours=99, tasks={"T-1": "blocked"})
        self.assertEqual(held(), 6, "a round is going")
        self.receipt(second, started_at=rounds[second][0], finished_at=rounds[second][1])
        for status in ("in_progress", "review", "review_approved", "unknown"):
            self.release(hours=99, tasks={"T-1": status})
            self.assertEqual(held(), 6, status)
        going = {"workers": {"pi-20261231T050000Z-dddddddd": {"status": "waiting_approval", "task_id": "T-1"}}}
        self.release(hours=99, tasks={"T-1": "blocked"}, state=going)
        self.assertEqual(held(), 6, "a round without scratch is going")
        report = self.release(hours=99, tasks={"T-1": "blocked"})
        self.assertEqual((held(), report["copies"], report["removed"]), (4, 2, 0))
        self.assertFalse(any(root.exists() for root in copies[first]))
        self.assertTrue(all(root.exists() for run_id in (second, review) for root in copies[run_id]))
        self.release(hours=2, tasks={"T-1": "done"})
        self.assertEqual(held(), 0)
        self.assertTrue(all((self.runs / run_id / "file").exists() for run_id in rounds))

    def test_a_run_or_a_card_that_cannot_be_told_is_kept(self) -> None:
        root = self.unpacked()
        ended = {"status": "completed", "task_id": "T-1"}
        cases = {
            "running": ({}, {"claude-1": {**ended, "status": "running"}}, "active_run"),
            "strange state": ({}, {"claude-1": {**ended, "status": "mystery"}}, "active_run"),
            "no record": ({}, {"claude-1": "?"}, "active_run"),
            "still going by its receipt": ({"status": "running", "finished_at": None}, {"claude-1": ended}, "active_run"),
            "no end": ({"finished_at": None}, {}, "run_unknown"),
            "strange receipt": ({"status": "mystery"}, {}, "run_unknown"),
            "another run": ({"run_id": "claude-9"}, {}, "run_unknown"),
            "no card": ({"task": None}, {}, "task_unknown"),
            "another card": ({"task": "T-2"}, {"claude-1": ended}, "task_unknown"),
            "two cards": ({"command": ["Task ID: T-1", "Task ID: T-2"]}, {}, "task_unknown"),
            "a card nobody knows": ({"task": "T-9"}, {}, "task_unknown"),
        }
        for label, (fields, workers, reason) in cases.items():
            with self.subTest(label):
                self.receipt("claude-1", **fields)
                for hours in (2, 999):
                    report = self.release(hours=hours, state={"workers": workers})
                    self.assertEqual(report["kept"], {reason: 1})
                self.assertEqual(report["undecided"]["count"], int(reason.endswith("unknown")))
        (self.runs.with_name("status") / "claude-1.json").write_text("{half a rec", encoding="utf-8")
        self.assertEqual(self.release(hours=999)["kept"], {"run_unknown": 1})
        self.assertEqual(len(files_in(root)), len(self.FILES))

    def test_an_archived_card_is_done(self) -> None:
        root = self.unpacked()
        self.receipt("claude-1", task="T-OLD")
        archive = self.repo / "ai-task-archive/tasks/T-OLD.json"
        archive.parent.mkdir(parents=True)
        for status, copies in (("in_progress", 0), ("done", 1)):
            archive.write_text(json.dumps({"task_id": "T-OLD", "task": {"id": "T-OLD", "status": status}}), encoding="utf-8")
            self.assertEqual(self.release()["copies"], copies)
        self.assertFalse(root.exists())

    def test_a_mentioned_checkout_is_kept(self) -> None:
        for mention in ("round/base", "round/base/src/app.py", "round", "."):
            with self.subTest(mention=mention):
                root = self.unpacked("round/base")
                note = json.dumps({"next": f"compare with {self.run_dir / mention}."})
                for hours in (2, 999):
                    self.assertEqual(self.release(hours=hours, documents=[note])["copies"], 0)
                self.assertEqual(len(files_in(root)), len(self.FILES))
        # A log beside it is no reason to keep it.
        note = json.dumps({"next": f"see {self.run_dir}/file"})
        self.assertEqual(self.release(documents=[note])["copies"], 1)

    def test_a_clean_worktree_of_a_pushed_commit_is_removed_with_its_registration(self) -> None:
        root = self.worktree()
        # Launches leave protected paths out of a checkout this way.
        git(root, "update-index", "--skip-worktree", "docs/a.md")
        (root / "docs/a.md").unlink()
        other = self.repo.parent / "unplugged"
        git(self.repo, "worktree", "add", "-q", "--detach", str(other))
        other.rename(self.repo.parent / "elsewhere")  # Missing for now. Its registration is not ours to drop.
        self.assertEqual(self.release(hours=0.5)["copies"], 0)
        report = self.release()
        self.assertEqual((report["copies"], report["partial"], report["kept"]), (1, 0, {"worktree": 1}))
        self.assertFalse(root.exists())
        listed = subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "list"], check=True, capture_output=True, text=True,
        ).stdout
        self.assertNotIn(str(root), listed)
        self.assertIn(str(other), listed)

    def test_a_worktree_with_anything_unsaved_is_kept(self) -> None:
        def modified(root: Path) -> None:
            (root / "src/app.py").write_text("print(2)\n", encoding="utf-8")

        def untracked(root: Path) -> None:
            (root / "new.txt").write_text("x", encoding="utf-8")

        def ignored_receipt(root: Path) -> None:
            (root / "final.receipt").write_text("x", encoding="utf-8")

        def in_a_cache(root: Path) -> None:
            (root / "node_modules").mkdir()
            (root / "node_modules/notes.txt").write_text("x", encoding="utf-8")

        def unpushed(root: Path) -> None:
            git(root, "commit", "-q", "--allow-empty", "-m", "local only")

        def only_tagged(root: Path) -> None:
            unpushed(root)
            git(root, "tag", "keep")

        def only_in_reflog(root: Path) -> None:
            unpushed(root)
            git(root, "reset", "-q", "--hard", "HEAD~1")

        def only_staged(root: Path) -> None:
            modified(root)
            git(root, "add", "src/app.py")
            (root / "src/app.py").write_text(self.FILES["src/app.py"], encoding="utf-8")

        def hidden(root: Path) -> None:
            git(root, "update-index", "--assume-unchanged", "src/app.py")
            modified(root)

        def skipped(root: Path) -> None:
            git(root, "update-index", "--skip-worktree", "src/app.py")
            modified(root)

        def locked(root: Path) -> None:
            git(self.repo, "worktree", "lock", str(root))

        for change in (
            modified, untracked, ignored_receipt, in_a_cache, unpushed, only_tagged, only_in_reflog, only_staged,
            hidden, skipped, locked,
        ):
            with self.subTest(change=change.__name__):
                root = self.worktree(change.__name__)
                change(root)
                before = files_in(root)
                for hours in (2, 999):
                    self.assertEqual(self.release(hours=hours)["copies"], 0)
                self.assertEqual(files_in(root), before)
                git(self.repo, "worktree", "remove", "--force", "--force", str(root))

    def test_a_commit_made_while_a_worktree_goes_ends_it(self) -> None:
        root = self.worktree()
        real, done = Path.unlink, []

        def unlink_then_commit(path, *args, **kwargs):
            real(path, *args, **kwargs)
            if not done and root in path.parents:
                done.append(path)
                git(root, "commit", "-q", "--allow-empty", "-m", "local only")

        with mock.patch.object(Path, "unlink", unlink_then_commit):
            report = self.release()
        self.assertEqual((report["partial"], report["kept"]["changed"]), (1, 1))
        self.assertEqual(len(files_in(root)), len(self.FILES) + 1)  # With .git and .gitignore, less one.

    def test_a_worktree_outside_run_scratch_is_not_touched(self) -> None:
        root = self.root / "desk"
        git(self.repo, "worktree", "add", "-q", "--detach", str(root))
        self.assertEqual(self.release(hours=999)["copies"], 0)
        self.assertTrue(root.exists())

    def test_board_and_runtime_are_read_again_while_deleting(self) -> None:
        """A card that is taken up again, or records nobody can read, end it at once."""
        board, state = self.repo / "ai-status.json", self.repo / ".orchestrator/state.json"
        changes = {
            "open_task": lambda: board.write_text('{"tasks": [{"id": "T-1", "status": "in_progress"}]}'),
            "active_run": lambda: state.write_text('{"workers": {"claude-1": {"status": "running"}}}'),
            "state_unknown": lambda: board.write_text('{"tasks": "not-a-list"}'),
            "state_unknown ": lambda: state.write_text("{broken"),
            "state_unknown  ": lambda: board.unlink(),
        }
        real = Path.unlink
        for reason, change in changes.items():
            with self.subTest(reason=reason):
                root, done = self.unpacked(reason.replace(" ", "_")), []

                def unlink_then_change(path, *args, root=root, done=done, change=change, **kwargs):
                    real(path, *args, **kwargs)
                    if not done and root in path.parents:
                        done.append(path)
                        change()

                with mock.patch.object(Path, "unlink", unlink_then_change):
                    report = self.release(failures=int("unknown" in reason))
                self.assertEqual(len(files_in(root)), len(self.FILES) - 1)
                self.assertEqual((report["partial"], report["kept"][reason.strip()]), (1, 1))
                subprocess.run(["rm", "-rf", str(root)], check=True)

    def test_pytest_run_holding_an_unsaved_checkout_is_kept_and_listed(self) -> None:
        base = f"pytest-of-{getpass.getuser()}"
        for number in (1, 2, 3, 4):
            self.entry(f"{base}/pytest-{number}")
        root = self.fill(self.root / base / "pytest-1/test_case0/checkout")
        (root / "src/unproven.py").write_text("keep inside pytest dir\n", encoding="utf-8")
        for hours in (30, 80):
            report = self.release(hours=hours)
            self.assertEqual(set(files_in(root)), {"src/unproven.py"})
            self.assertIn(f"tmp/{base}/pytest-1", [item["name"] for item in report["undecided"]["largest"]])

    def test_thousands_of_files_do_not_reread_the_board_for_each(self) -> None:
        count = 1200
        self.fill(self.repo, {f"bulk/{index % 40}/{index}.txt": f"{index}\n" for index in range(count)})
        self.publish()
        root = self.unpacked()
        subprocess.run(["cp", "-r", str(self.repo / "bulk"), str(root / "bulk")], check=True)
        report = self.release()
        self.assertEqual((report["copies"], report["partial"], root.exists()), (1, 0, False))
        self.assertGreater(report["process_scans"], count)
        self.assertEqual({key: report["parses"][key] for key in ("state", "board", "receipt")}, {"state": 1, "board": 1, "receipt": 1})


class AuditTests(CheckoutCase):
    """Runs the sweep as the supervisor does and compares its record with the disk."""

    SMALL = {name: CheckoutCase.FILES[name] for name in ("README.md", "src/app.py")}

    # Ends the child right before or after its Nth step that changes the disk or the record.
    INTERRUPT = """
step = [0]
def hit():
    step[0] += 1
    if step[0] == {at}:
        os.kill(os.getpid(), signal.{signal})
def around(owner, name):
    real = getattr(owner, name)
    def act(*args, **kwargs):
        hit()
        result = real(*args, **kwargs)
        hit()
        return result
    setattr(owner, name, act)
around(Path, "unlink")
around(Path, "rmdir")
around(sc, "write_json")
around(sc.Sweep, "_append_log")
"""

    def setUp(self) -> None:
        super().setUp()
        self.truth()

    def settle(self, root: Path, before: dict[str, int], rows: list[dict]) -> None:
        """What the audit says went is exactly what is missing."""
        left = files_in(root) if root.is_dir() else {}
        gone = {name: size for name, size in before.items() if name not in left}
        self.assertEqual(sum(row["files"] for row in rows), len(gone))
        self.assertEqual(sum(row["bytes"] for row in rows), sum(gone.values()))
        if rows:
            self.assertEqual(rows[-1]["kept_files"], len(left))
        self.assertEqual(len({row["id"] for row in rows}), len(rows))

    def interrupted_everywhere(self, signal_name: str, kind: str) -> None:
        ended = set()
        for at in range(1, 60):
            root = self.fill((self.run_dir if kind == "files" else self.root) / f"{kind}-{at}", self.SMALL)
            if kind == "files":
                (root / "src/only_here.py").write_text("stays\n", encoding="utf-8")
            name = f"run/claude-1/{root.name}" if kind == "files" else f"tmp/{root.name}"
            before = files_in(root)
            code = self.cycle(self.INTERRUPT.format(at=at, signal=signal_name))
            with self.subTest(at=at):
                if signal_name == "SIGTERM":  # Its record is complete when it ends.
                    self.settle(root, before, [row for row in self.rows() if row["name"] == name])
                finished = code == 0
                self.assertEqual(code, 0 if finished else -getattr(signal, signal_name))
                self.assertEqual(self.cycle(), 0)
                rows = [row for row in self.rows() if row["name"] == name]
                self.settle(root, before, rows)
                for row in rows[:-1]:
                    self.assertTrue(row["partial"], row)
                    self.assertIn(row["stopped"], {"terminated", "killed"})
                self.assertFalse((self.report_dir / "release-pending.json").exists())
                self.assertEqual(set(files_in(root)) if root.is_dir() else set(), {"src/only_here.py"} if kind == "files" else set())
                ended.add(len(rows))
            if finished:
                break
        self.assertTrue(finished, "every step was interrupted once")
        self.assertGreater(at, 2 * len(self.SMALL) + 4)
        self.assertEqual(ended, {1, 2})

    def test_sigterm_at_every_step_of_a_checkout(self) -> None:
        self.interrupted_everywhere("SIGTERM", "files")

    def test_sigterm_at_every_step_of_a_whole_entry(self) -> None:
        self.interrupted_everywhere("SIGTERM", "entry")

    def test_sigkill_at_every_step_is_settled_by_the_next_sweep(self) -> None:
        self.interrupted_everywhere("SIGKILL", "files")

    def test_a_real_process_that_comes_back_stops_it_and_is_on_record(self) -> None:
        """Right after the first deletion, well inside the seconds a cached answer used to last."""
        inject = """
real = Path.unlink
def unlink(path, *args, **kwargs):
    real(path, *args, **kwargs)
    if {root!r} in str(path) and not hasattr(sc, "guest"):
        sc.guest = subprocess.Popen(["sleep", "60"], cwd={root!r}, stdin=subprocess.DEVNULL, start_new_session=True)
        Path({pid!r}).write_text(str(sc.guest.pid))
Path.unlink = unlink
"""
        for kind, root in self.whole_and_partial():
            with self.subTest(kind=kind):
                before = files_in(root)
                pid = self.repo.parent / f"{kind}.pid"
                try:
                    self.assertEqual(self.cycle(inject.format(root=str(root), pid=str(pid)), proc=Path("/proc")), 0)
                finally:
                    os.kill(int(pid.read_text()), signal.SIGTERM)
                rows = [row for row in self.rows() if row["checkout"] == kind]
                self.settle(root, before, rows)
                self.assertEqual(len(files_in(root)), len(self.FILES) - 1)
                self.assertEqual((len(rows), rows[0]["partial"], rows[0]["stopped"]), (1, True, "in_use"))
                self.assertEqual(json.loads((self.report_dir / "last-report.json").read_text())["partial"], 1)

    def test_an_error_and_running_out_of_time_are_on_record(self) -> None:
        raises = """
real = sc.Sweep._delete_file
def delete(self, release, *args):
    if release.files == 2:
        {then}
    return real(self, release, *args)
sc.Sweep._delete_file = delete
"""
        for then, code, stopped, left in (
            ("raise RuntimeError('boom')", 1, "interrupted", 2),
            ("self.deadline = 0.0", 0, "out_of_time", 1),
            ("sc.RELEASE_SECONDS = 0.0", 0, "time_share", 1),
        ):
            with self.subTest(stopped):
                root = self.unpacked(stopped)
                before = files_in(root)
                self.assertEqual(self.cycle(raises.format(then=then)), code)
                rows = [row for row in self.rows() if row["name"].endswith(stopped)]
                self.settle(root, before, rows)
                self.assertEqual((rows[0]["partial"], rows[0]["stopped"], len(files_in(root))), (True, stopped, left))
                report = json.loads((self.report_dir / "last-report.json").read_text())
                self.assertEqual((report["copies"], report["partial"], report["bytes"]), (1, 1, rows[0]["bytes"]))
                self.assertEqual(report["truncated"], stopped == "out_of_time")
                subprocess.run(["rm", "-rf", str(root)], check=True)

    def test_nothing_is_deleted_without_a_record(self) -> None:
        root = self.unpacked()
        self.report_dir.mkdir()
        (self.report_dir / "release-pending.json").write_text("{half a rec", encoding="utf-8")
        self.assertEqual(self.cycle(), 0)
        self.assertEqual(len(files_in(root)), len(self.FILES))
        self.assertEqual(json.loads((self.report_dir / "last-report.json").read_text())["kept"]["audit_unwritable"], 1)
        # A line that could not be written is settled from the record later.
        (self.report_dir / "release-pending.json").unlink()
        before = files_in(root)
        self.assertEqual(self.cycle("sc.Sweep._append_log = lambda self, entry: False"), 0)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.cycle(), 0)
        self.settle(root, before, [row for row in self.rows() if row["checkout"] == "files"])

    def test_a_line_a_kill_cut_short_neither_counts_nor_spoils_the_next(self) -> None:
        root = self.unpacked()
        before = files_in(root)
        self.assertEqual(self.cycle(self.INTERRUPT.format(at=3 + 2 * len(self.FILES), signal="SIGKILL")), -signal.SIGKILL)
        release = json.loads((self.report_dir / "release-pending.json").read_text())["id"]
        log = self.report_dir / "20270101.jsonl"
        log.write_text(f'{{"ts": "x", "id": "{release}", "byt', encoding="utf-8")
        self.assertEqual(self.cycle(), 0)
        rows = []
        for path in self.report_dir.glob("[0-9]*.jsonl"):
            for line in path.read_text().splitlines():
                with contextlib.suppress(ValueError):
                    rows.append(json.loads(line))
        self.settle(root, before, [row for row in rows if row["checkout"] == "files"])

    def test_a_kill_between_a_worktree_and_its_registration_is_finished(self) -> None:
        root = self.worktree()
        inject = (
            "real = sc.Sweep._git\n"
            "def git(self, *args, **kwargs):\n"
            "    if 'remove' in args: os.kill(os.getpid(), signal.SIGKILL)\n"
            "    return real(self, *args, **kwargs)\n"
            "sc.Sweep._git = git"
        )
        self.assertEqual(self.cycle(inject), -signal.SIGKILL)
        self.assertFalse(root.exists())
        self.assertEqual(self.cycle(), 0)
        self.assertEqual(list((self.repo / ".git/worktrees").glob("*")), [])
        row = next(row for row in self.rows() if row["checkout"] == "worktree")
        self.assertEqual((row["files"], row["recovered"]), (len(self.FILES) + 1, True))

    def test_evidence_of_the_run_is_part_of_the_record(self) -> None:
        self.unpacked()
        self.assertEqual(self.cycle(), 0)
        row = next(row for row in self.rows() if row["checkout"] == "files")
        self.assertEqual((row["task"], row["task_status"], row["run_finished_at"]), ("T-1", "done", "2026-12-31T02:00:00Z"))
        self.assertGreaterEqual(row["checks"], row["files"] + row["dirs"])


class RunScratchTests(ScratchCase):
    def test_an_active_run_keeps_its_scratch_until_it_ends(self) -> None:
        path = self.entry("claude-1", self.runs)
        self.receipt("claude-1")
        for status in ("running", "waiting_approval", "suspended_approval", "retry_backoff"):
            with self.subTest(status=status):
                state = {"workers": {"claude-1": {"status": status}}}
                self.assertEqual(self.sweep(hours=999, state=state)["kept"], {"active_run": 1})
        ended = {"workers": {"claude-1": {"status": "completed"}}}
        self.assertEqual(self.sweep(hours=23, state=ended)["kept"], {"recent": 1})
        self.assertEqual(self.sweep(hours=25, state=ended)["removed"], 1)
        self.assertFalse(path.exists())

    def test_a_run_the_state_no_longer_records_is_known_by_its_receipt(self) -> None:
        path = self.entry("claude-forgotten", self.runs)
        self.assertEqual(self.sweep(hours=999)["kept"], {"run_unknown": 1})
        self.receipt("claude-forgotten")
        self.assertEqual(self.sweep(hours=999, tasks={"T-1": "review"})["kept"], {"open_task": 1})
        self.assertEqual(self.sweep()["removed"], 1)
        self.assertFalse(path.exists())

    def test_the_same_guards_apply_to_run_scratch(self) -> None:
        for name in ("claude-1", "claude-2", "claude-3"):
            self.receipt(name)
        git(self.repo, "clone", "-q", str(self.repo), str(self.runs / "claude-1" / "clone"))
        named = self.entry("claude-2", self.runs)
        used = self.entry("claude-3", self.runs)
        process = self.proc / "4242"
        process.mkdir()
        (process / "cwd").symlink_to(used)
        report = self.sweep(documents=[json.dumps({"next": f"see {named}/file"})])
        self.assertEqual(report["kept"], {"git_checkout": 1, "mentioned": 1, "in_use": 1})

    def test_equal_names_in_the_two_places_are_told_apart(self) -> None:
        in_tmp, in_runs = self.entry("same"), self.entry("same", self.runs)
        self.receipt("same")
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
        for run_id, task in (("claude-old", "T-OPEN"), ("claude-new", "T-OPEN"), ("codex-old", "T-OPEN"), ("claude-done", "T-DONE")):
            self.entry(run_id, self.runs)
            self.receipt(run_id, task=task)
        # History has dropped all but one of these runs.
        self.truth(
            {"workers": {"claude-new": {"status": "completed", "task_id": "T-OPEN"}}},
            tasks={"T-OPEN": "review", "T-DONE": "done"},
        )
        partial, clean = self.entry("partial"), self.entry("clean")
        (partial / ".orchestrator").mkdir()
        (partial / ".orchestrator/only_here.py").write_text("stay\n", encoding="utf-8")
        self.assertEqual(self.cycle(hours=999), 0, (self.report_dir / "stderr.log").read_text())
        self.assertEqual(sorted(path.name for path in self.runs.iterdir()), ["claude-new", "claude-old", "codex-old"])
        self.assertEqual((set(files_in(partial)), clean.exists()), ({"file", ".orchestrator/only_here.py"}, False))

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
            mock.patch.object(Path, "unlink", mock.Mock(side_effect=PermissionError("no"))),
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


if __name__ == "__main__":
    unittest.main()
