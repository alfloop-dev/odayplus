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
import hashlib
import io
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
import traceback
import unittest
import uuid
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
# The run whose id every entry outside run scratch carries unless a test says otherwise.
RUN = "pi-20261231T010000Z-aaaaaaaa"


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
        now = datetime.now(UTC)
        hour = timedelta(hours=1)
        self.receipt(RUN, started_at=(now - hour).isoformat(), finished_at=(now + hour).isoformat())

    def publish(self) -> None:
        """Commit what the repository holds and have a remote branch reach it."""
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "published")
        git(self.repo, "update-ref", "refs/remotes/origin/dev", "HEAD")

    def tmp(self, name: str) -> Path:
        return self.root / f"{name}.{RUN}"

    def entry(self, name: str, root: Path | None = None, text: str = SAVED) -> Path:
        """A leftover of an ended run. By default a pushed commit holds its one file."""
        path = root / name if root else self.tmp(name)
        path.mkdir(parents=True)
        (path / "file").write_text(text, encoding="utf-8")
        return path

    def receipt(self, run: str, task: str | None = "T-1", **fields) -> None:
        """What worker_runner leaves for every run it started."""
        path = self.runs.with_name("status") / f"{run}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        prompt = "你被喚醒了。\n\n" + (f"Task ID: {task}\n" if task else "") + "原因: owned\n"
        path.write_text(json.dumps({
            "run_id": run, "status": "completed", "command": ["claude", "-p", prompt],
            "started_at": "2026-12-31T01:00:00Z", "finished_at": "2026-12-31T02:00:00Z", **fields,
        }), encoding="utf-8")

    def truth(self, state=None, documents=(), tasks=None) -> None:
        """Write the runtime state and the board a sweep reads."""
        (self.repo / ".orchestrator/state.json").write_text(
            json.dumps({"workers": {}} if state is None else state), encoding="utf-8",
        )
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


    def iso_proc(self, *pids: int) -> Path:
        """Isolated proc dir symlinking only specified real kernel /proc/<pid> entries."""
        pdir = self.repo.parent / f"iso-proc-{uuid.uuid4().hex[:8]}"
        pdir.mkdir(parents=True, exist_ok=True)
        for pid in pids:
            (pdir / str(pid)).symlink_to(f"/proc/{pid}")
        return pdir


def files_in(root: Path) -> dict[str, int]:
    """Every file below `root` with the space it takes."""
    return {
        str(path.relative_to(root)): path.lstat().st_blocks * 512
        for path in root.rglob("*") if path.is_symlink() or not path.is_dir()
    }


class SweepTests(ScratchCase):
    def test_idle_entry_is_removed_and_reported(self) -> None:
        path = self.entry("round-1")
        loose = self.tmp("notes.txt")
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
        kinds = {"note": "only here\n", "empty one": "log\n"}
        for name, text in kinds.items():
            self.entry(name, text=text)
        self.tmp("loose.txt").write_text("only here\n", encoding="utf-8")
        partly = self.entry("partly")
        (partly / "new").write_text("only here\n" * 2000, encoding="utf-8")
        for hours in (30, 999):
            report = self.sweep(hours=hours)
            self.assertEqual((report["removed"], report["kept"]), (0, {"unproven": 4}))
        undecided = report["undecided"]
        self.assertEqual((undecided["count"], undecided["largest"][0]["path"]), (5, f"tmp/{partly.name}/new"))
        self.assertEqual({item["because"] for item in undecided["largest"]}, {"unproven", "beside_unsaved"})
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
        paths = [self.entry(name, self.root) for name in names]
        fifo = self.tmp("pipe")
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
        cwd, opened, argv, env = (self.entry(name) for name in ("by-cwd", "by fd", "by-argv", "by-env"))
        (process / "cwd").symlink_to(cwd)
        (process / "fd" / "3").symlink_to(opened / "file")
        (process / "cmdline").write_bytes(b"node\0" + str(argv / "x.js").encode() + b"\0")
        (process / "environ").write_bytes(b"TMPDIR=" + str(env).encode() + b"\0A=b\0")
        self.assertEqual(self.sweep(hours=999)["kept"], {"in_use": 4})

    def test_real_process_table_is_understood(self) -> None:
        path = self.entry("live")
        child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], cwd=path, stdin=subprocess.PIPE)
        self.addCleanup(child.wait)
        self.addCleanup(child.stdin.close)
        self.proc = self.iso_proc(child.pid)
        self.assertEqual(self.sweep(hours=999)["kept"], {"in_use": 1})

    def test_registered_worktree_is_kept_however_old(self) -> None:
        nested = self.tmp("holder") / "tree"
        git(self.repo, "worktree", "add", "-q", "--detach", str(nested))
        self.assertEqual(self.sweep(hours=9999)["removed"], 0)
        self.assertTrue(nested.exists())

    def test_worktree_of_another_repository_is_kept(self) -> None:
        other = self.repo.parent / "other"
        git(self.repo, "clone", "-q", str(self.repo), str(other))
        git(other, "worktree", "add", "-q", "--detach", str(self.tmp("tree")))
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
            root = self.tmp(change.__name__) / "a/b/c/d/e"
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
        self.tmp("link").symlink_to(target)
        inside = self.entry("inside")
        (inside / "latest").symlink_to("file")
        self.assertEqual(self.sweep(hours=999)["kept"], {"external_symlink": 1, "unproven": 1})
        os.symlink("file", self.repo / "latest")
        self.publish()
        self.assertEqual(self.sweep(hours=999)["removed"], 1)
        self.assertEqual((inside.exists(), (target / "keep").exists()), (False, True))

    def test_an_entry_that_cannot_be_removed_does_not_stop_the_sweep(self) -> None:
        """A container leaves files of another account: moving into quarantine fails."""
        stuck, later = self.entry("stuck"), self.entry("later")
        os.utime(stuck, (1, 1))  # The sweep starts with the oldest.
        real_r2 = scratch._renameat2_noreplace

        def renameat2(src_fd, src, dst_fd, dst):
            if src == stuck.name:
                raise PermissionError(errno.EACCES, "Permission denied", str(stuck))
            return real_r2(src_fd, src, dst_fd, dst)

        with mock.patch.object(scratch, "_renameat2_noreplace", renameat2):
            report = self.sweep(failures=1)
        self.assertEqual((report["removed"], report["kept"]), (1, {"changed": 1}))
        self.assertIn("Permission denied", report["errors"][0])
        self.assertNotIn(str(self.root), report["errors"][0])  # It would count as a mention later.
        self.assertEqual((files_in(stuck), later.exists()), ({"file": 4096}, False))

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
        nested = self.tmp("my worktrees") / "a" / "b" / "c" / "tree"
        git(self.repo, "worktree", "add", "-q", "--detach", str(nested))
        self.assertEqual(self.sweep(hours=9999)["removed"], 0)
        self.assertTrue(nested.exists())

    def test_relative_worktree_gitdir_keeps_origin_repo(self) -> None:
        origin_repo = self.tmp("origin-repo")
        origin_repo.mkdir(parents=True)
        git(origin_repo, "init", "-q", "-b", "main")
        git(origin_repo, "commit", "-q", "--allow-empty", "-m", "seed")
        ext_wt = self.repo.parent / "ext-wt"
        git(origin_repo, "worktree", "add", "-q", "--detach", str(ext_wt))
        gitdir_file = next((origin_repo / ".git/worktrees").glob("*/gitdir"))
        gitdir_file.write_text(os.path.relpath(ext_wt / ".git", gitdir_file.parent) + "\n", encoding="utf-8")
        self.assertEqual(self.sweep(hours=9999)["kept"], {"git_checkout": 1})
        self.assertTrue(origin_repo.exists())


@contextlib.contextmanager
def after_deletion(root: Path, then, *, kinds: tuple[str, ...] = ("unlink", "rmdir")) -> Iterator[list[Path]]:
    """Call `then` after each deletion at or below `root`, with all of them so far."""
    deleted: list[Path] = []

    def watched(real):
        def act(name, *, dir_fd=None):
            path = Path(os.readlink(f"/proc/self/fd/{dir_fd}"), name) if dir_fd is not None else Path(name)
            real(name, dir_fd=dir_fd)
            if path == root or root in path.parents:
                deleted.append(path)
                then(deleted)
        return act

    with contextlib.ExitStack() as patches:
        for kind in kinds:
            patches.enter_context(mock.patch.object(scratch.os, kind, watched(getattr(os, kind))))
        yield deleted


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
        yield "entry", self.fill(self.tmp("whole"))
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
        expected = set(files_in(root))
        for hours in (2, 30, 80, 999):
            report = self.release(hours=hours)
            # Whole-unit quarantine never partially dismantles a checkout with unproven files.
            self.assertEqual(set(files_in(root)), expected)
            self.assertEqual(report["removed"], 0)
            self.assertEqual(report["copies"], 0)

    def test_a_partial_copy_is_judged_by_its_content_not_its_layout(self) -> None:
        """What an interrupted cleanup or unpacking leaves looks like no checkout at all."""
        for place, root in (("tmp", self.tmp("part")), ("run", self.run_dir.parent / "part-2")):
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
        before = set(files_in(root))
        self.release()
        self.assertEqual(set(files_in(root)), before)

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
        whole = self.fill(self.tmp("other"), {protected[0]: "closed\n"})
        opened: list[Path] = []
        asked: list[str] = []
        real_blob, real_git = scratch._blob_id, scratch.Sweep._git

        def watched(sweep_self, *args, **kwargs):
            asked.append(args[1])
            return real_git(sweep_self, *args, **kwargs)

        with (
            mock.patch.object(scratch, "_blob_id", lambda path, info, *tick: (opened.append(path), real_blob(path, info))[1]),
            mock.patch.object(scratch.Sweep, "_git", watched),
        ):
            report = self.release(hours=80)
        self.assertEqual(opened, [])
        self.assertNotIn(str(tree), asked)
        self.assertEqual((report["copies"], len(files_in(tree)), len(files_in(whole))), (0, len(self.FILES) + 4, 1))
        self.assertEqual(set(files_in(root)), set(self.FILES) | set(protected))

    def test_links_to_the_outside_are_never_followed(self) -> None:
        outside = self.fill(self.repo.parent / "outside")
        root = self.unpacked()
        (root / "vendored").symlink_to(outside)
        (root / "src/link.py").symlink_to(outside / "src/app.py")
        (self.run_dir / "linked").symlink_to(self.repo)
        expected = set(files_in(root))
        for hours in (2, 30, 80):
            self.release(hours=hours)
        self.assertEqual(len(files_in(outside)), len(self.FILES))
        self.assertTrue((self.repo / "src/app.py").exists())
        self.assertEqual(set(files_in(root)), expected)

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

    def test_a_postgres_process_referencing_scratch_only_in_env_keeps_it(self) -> None:
        """No process name (including postgres) is exempt from environ reference protection."""
        root = self.unpacked()
        environ = f"ORCH_SCRATCH_DIR={self.run_dir}\0SECRET_TOKEN=never-leak-this"
        self.process(1, exe="/venv/pgserver/bin/postgres (deleted)", environ=environ)
        self.truth()
        self.assertEqual(self.cycle(hours=999), 0)
        report = json.loads((self.report_dir / "last-report.json").read_text(encoding="utf-8"))
        self.assertEqual((report["copies"], report["kept"]), (0, {"in_use": 1}))
        self.assertTrue((root / "src/app.py").exists())
        kept_rows = [json.loads(line) for line in scratch.read_latest_publication(self.report_dir)[1].splitlines()]
        run_row = next(row for row in kept_rows if row["entry"] == f"run/{self.run_dir.name}")
        self.assertIn("environ", run_row.get("used_by", []))
        for artifact in self.report_dir.iterdir():
            if artifact.is_file():
                self.assertNotIn(b"never-leak-this", artifact.read_bytes())

    def test_an_entry_taken_during_the_comparison_loses_nothing(self) -> None:
        real = scratch._blob_id
        for pid, (kind, root) in enumerate(self.whole_and_partial(), 1):
            def hash_then_attach(path, info, *_tick, pid=pid, root=root):
                if root in path.parents and not (self.proc / str(pid)).exists():
                    self.process(pid, cwd=root)
                return real(path, info)

            with self.subTest(kind=kind), mock.patch.object(scratch, "_blob_id", hash_then_attach):
                self.release(hours=30)
                self.assertEqual(len(files_in(root)), len(self.FILES))

    def test_the_first_sign_of_use_ends_it_without_another_deletion(self) -> None:
        """Any sign of use during quarantine re-verification restores the whole unit with zero loss."""
        for kind, root in self.whole_and_partial():
            with self.subTest(kind=kind):
                self.fill(root)
                before = files_in(root)
                real_refusal = scratch.Sweep._refusal
                triggered = [False]

                def attach_after_quarantine(sw_self, *args, root=root, triggered=triggered, real_refusal=real_refusal, **kwargs):
                    if not triggered[0] and sw_self._release is not None and sw_self._release.parked_now is not None:
                        triggered[0] = True
                        self.process(99, cwd=root)
                    return real_refusal(sw_self, *args, **kwargs)

                with mock.patch.object(scratch.Sweep, "_refusal", attach_after_quarantine):
                    report = self.release(hours=30)
                self.assertTrue(triggered[0])
                self.assertEqual(files_in(root), before)
                self.assertEqual((report["removed"], report["copies"], report["kept"]["in_use"]), (0, 0, 1))
                subprocess.run(["rm", "-rf", str(self.proc / "99"), str(root)], check=True)

    def test_changes_during_the_deletion_are_seen(self) -> None:
        """Any mutation observed during quarantine verification aborts and restores everything intact."""
        moved_paths: list[Path] = []

        def rewritten(target: Path) -> None:
            (target / "src/empty.py").write_text("now it holds work\n", encoding="utf-8")

        def added(target: Path) -> None:
            (target / "src/new.py").write_text("came late\n", encoding="utf-8")

        def moved_away(target: Path) -> None:
            outside = self.repo.parent / f"moved-{uuid.uuid4().hex[:8]}"
            moved_paths.append(outside)
            (target / "src").rename(outside)
            (target / "src").symlink_to(outside)

        for kind in ("entry", "files"):
            for change in (rewritten, added, moved_away):
                with self.subTest(kind=kind, change=change.__name__):
                    moved_paths.clear()
                    root = self.fill(self.tmp(change.__name__) if kind == "entry" else self.run_dir / change.__name__)
                    before = files_in(root)
                    real_refusal = scratch.Sweep._refusal
                    triggered = [False]

                    def mutate_in_quarantine(sw_self, *args, change=change, triggered=triggered, real_refusal=real_refusal, **kwargs):
                        if not triggered[0] and sw_self._release is not None and sw_self._release.parked_now is not None:
                            triggered[0] = True
                            pi = sw_self._release.parked_now
                            q_item = pi.quarantine_dir / pi.parked
                            change(q_item)
                        return real_refusal(sw_self, *args, **kwargs)

                    with mock.patch.object(scratch.Sweep, "_refusal", mutate_in_quarantine):
                        report = self.release(hours=30)
                    self.assertTrue(triggered[0])
                    self.assertTrue(root.is_dir())
                    self.assertGreaterEqual(len(files_in(root)), len(before) if change is not moved_away else 1)
                    if change is moved_away:
                        self.assertEqual(len(moved_paths), 1)
                        self.assertEqual(len(files_in(moved_paths[0])), 2)
                        subprocess.run(["rm", "-rf", str(moved_paths[0])], check=True)
                    self.assertEqual((report["removed"], report["copies"]), (0, 0))
                    subprocess.run(["rm", "-rf", str(root)], check=True)

    def test_a_mount_or_a_registration_that_appears_ends_it(self) -> None:
        mounts = [[]]
        added = self.repo / ".git/worktrees/late"
        changes = {
            "mount": lambda root: mounts[0].append(f"{root}/src"),
            "worktree": lambda root: (added.mkdir(parents=True), (added / "gitdir").write_text(f"{root}/src/.git\n"),
                                      (added / "commondir").write_text("../..\n"), (added / "HEAD").write_text("ref: refs/heads/main\n")),
        }
        for reason, change in changes.items():
            for kind in ("entry", "files"):
                with self.subTest(reason=reason, kind=kind):
                    root = self.fill(self.tmp(reason) if kind == "entry" else self.run_dir / reason)
                    before = files_in(root)
                    real_refusal = scratch.Sweep._refusal
                    triggered = [False]

                    def appear_in_quarantine(sw_self, *args, root=root, change=change, triggered=triggered, real_refusal=real_refusal, **kwargs):
                        if not triggered[0] and sw_self._release is not None and sw_self._release.parked_now is not None:
                            triggered[0] = True
                            change(root)
                        return real_refusal(sw_self, *args, **kwargs)

                    with mock.patch.object(scratch.Sweep, "_refusal", appear_in_quarantine), \
                         mock.patch.object(scratch._MOUNTS, "points", lambda: mounts[0]):
                        report = self.release(hours=30)
                    self.assertEqual((files_in(root), report["kept"].get(reason)), (before, 1))
                    mounts[0] = []
                    subprocess.run(["rm", "-rf", str(added), str(root)], check=True)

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

    def test_all_rounds_give_their_copies_back_once_the_card_is_done(self) -> None:
        rounds = {"claude-20261231T010000Z-aaaaaaaa": 2, "claude-20261231T030000Z-bbbbbbbb": 2, "codex-20261231T021000Z-cccccccc": 2}
        for run_id, count in rounds.items():
            self.receipt(run_id)
            entry = self.entry(run_id, self.runs, text="what this round found\n")
            for number in range(count):
                self.fill(entry / f"copy-{number}")

        def held() -> int:
            return len(list(self.runs.glob("*/copy-*")))

        for status in ("in_progress", "review", "review_approved", "blocked", "todo", "unknown"):
            self.release(hours=99, tasks={"T-1": status})
            self.assertEqual(held(), 6, status)
        # A closing round still reads what the earlier ones left.
        going = {"workers": {"pi-20261231T050000Z-dddddddd": {"status": "waiting_approval", "task_id": "T-1"}}}
        self.release(hours=99, state=going)
        self.assertEqual(held(), 6, "a round is going")
        self.assertEqual(self.release()["copies"], 6)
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

    def test_a_clean_registered_worktree_is_kept_whole_with_consistent_link(self) -> None:
        """Registered worktrees are never dismantled file by file or unregistered by sweep."""
        root = self.worktree()
        before = files_in(root)
        other = self.repo.parent / "unplugged"
        git(self.repo, "worktree", "add", "-q", "--detach", str(other))
        other.rename(self.repo.parent / "elsewhere")  # Missing for now. Its registration is not ours to drop.
        self.truth()
        with mock.patch.object(scratch.Sweep, "_delete", side_effect=AssertionError("must never delete worktree")):
            report = self.release(hours=999)
        self.assertEqual((report["copies"], report["partial"]), (0, 0))
        self.assertEqual(files_in(root), before)
        self.assertTrue((root / ".git").is_file())
        listed = subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "list"], check=True, capture_output=True, text=True,
        ).stdout
        self.assertIn(str(root), listed)
        self.assertIn(str(other), listed)
        self.assertEqual(self.cycle(hours=999), 0)
        kept_rows = [json.loads(line) for line in scratch.read_latest_publication(self.report_dir)[1].splitlines()]
        wt_row = next(row for row in kept_rows if row["path"] == f"run/{self.run_dir.name}/{root.name}")
        self.assertEqual(wt_row["because"], "worktree")
        self.assertTrue(wt_row["registration"]["registered"])
        self.assertTrue(wt_row["registration"]["link_consistent"])
        self.assertIsNotNone(wt_row["registration"]["git_dir_identity"])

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

        def without_a_trace(root: Path) -> None:  # `git commit` leaves its message beside the index.
            commit = subprocess.run(
                ["git", "-C", str(root), "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "local only"],
                check=True, capture_output=True, text=True, env=GIT_ENV,
            ).stdout.strip()
            git(root, "update-ref", "HEAD", commit)

        def undone_without_a_trace(root: Path) -> None:
            without_a_trace(root)
            git(root, "update-ref", "HEAD", "HEAD~1")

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
            without_a_trace, undone_without_a_trace,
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

    def test_registered_worktree_never_enters_deletion_even_when_clean(self) -> None:
        root = self.worktree()
        before = files_in(root)
        with mock.patch.object(scratch.Sweep, "_delete", side_effect=AssertionError("worktree entered _delete")):
            report = self.release(hours=999)
        self.assertEqual((report["copies"], report["removed"], report["kept"].get("worktree", 0) >= 1), (0, 0, True))
        self.assertEqual(files_in(root), before)
        self.assertTrue((root / ".git").is_file())

    def test_a_worktree_outside_run_scratch_is_not_touched(self) -> None:
        root = self.tmp("desk")
        git(self.repo, "worktree", "add", "-q", "--detach", str(root))
        self.assertEqual(self.release(hours=999)["copies"], 0)
        self.assertTrue(root.exists())

    def test_board_and_runtime_are_read_again_while_deleting(self) -> None:
        """A card that is taken up again, or records nobody can read, abort in quarantine with zero loss."""
        board, state = self.repo / "ai-status.json", self.repo / ".orchestrator/state.json"
        changes = {
            "open_task": lambda: board.write_text('{"tasks": [{"id": "T-1", "status": "in_progress"}]}'),
            "active_run": lambda: state.write_text('{"workers": {"claude-1": {"status": "running"}}}'),
            "state_unknown": lambda: board.write_text('{"tasks": "not-a-list"}'),
            "state_unknown ": lambda: state.write_text("{broken"),
            "state_unknown  ": lambda: board.unlink(),
        }
        for reason, change in changes.items():
            with self.subTest(reason=reason):
                root = self.unpacked(reason.replace(" ", "_"))
                before = files_in(root)
                real_refusal = scratch.Sweep._refusal
                triggered = [False]

                def flip_truth(sw_self, *args, change=change, triggered=triggered, real_refusal=real_refusal, **kwargs):
                    if not triggered[0] and sw_self._release is not None and sw_self._release.parked_now is not None:
                        triggered[0] = True
                        change()
                    return real_refusal(sw_self, *args, **kwargs)

                with mock.patch.object(scratch.Sweep, "_refusal", flip_truth):
                    report = self.release(failures=int("unknown" in reason))
                self.assertEqual(files_in(root), before)
                self.assertEqual((report["copies"], report["kept"][reason.strip()]), (0, 1))
                self.truth()
                subprocess.run(["rm", "-rf", str(root)], check=True)

    def test_thousands_of_files_do_not_reread_the_board_for_each(self) -> None:
        count = 1200
        self.fill(self.repo, {f"bulk/{index % 40}/{index}.txt": f"{index}\n" for index in range(count)})
        self.publish()
        root = self.unpacked()
        subprocess.run(["cp", "-r", str(self.repo / "bulk"), str(root / "bulk")], check=True)
        report = self.release()
        self.assertEqual((report["copies"], report["partial"], root.exists()), (1, 0, False))
        self.assertGreaterEqual(report["process_scans"], 3)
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
around(os, "rename")
around(os, "unlink")
around(os, "rmdir")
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
        finished = False
        pending = self.report_dir / "release-pending.json"
        for at in range(1, 60):
            root = self.fill(self.run_dir / f"files-{at}" if kind == "files" else self.tmp(f"entry-{at}"), self.SMALL)
            if kind == "files":
                (root / "src/only_here.py").write_text("stays\n", encoding="utf-8")
            name = f"run/claude-1/{root.name}" if kind == "files" else f"tmp/{root.name}"
            before = files_in(root)
            code = self.cycle(self.INTERRUPT.format(at=at, signal=signal_name))
            with self.subTest(at=at):
                if kind == "files":
                    # Mixed checkout with an unproven file is never entered for deletion.
                    self.assertIn(code, {0, -getattr(signal, signal_name)})
                    self.assertEqual(files_in(root), before)
                    self.assertFalse(pending.exists())
                    subprocess.run(["rm", "-rf", str(root)], check=True)
                    if code == 0:
                        return
                    continue
                finished = code == 0
                self.assertEqual(code, 0 if finished else -getattr(signal, signal_name))
                self.assertEqual(self.cycle(), 0)
                rows = [row for row in self.rows() if row["name"] == name]
                if any(row.get("reclaimed_unknown") for row in rows) or pending.exists():
                    for row in rows:
                        if row.get("reclaimed_unknown"):
                            self.assertEqual((row["bytes"], row["files"], row["dirs"]), (0, 0, 0))
                else:
                    self.settle(root, before, rows)
                    self.assertFalse(pending.exists())
                ended.add(code)
            subprocess.run(["rm", "-rf", str(root)], check=True)
            pending.unlink(missing_ok=True)
            if finished:
                break
        if kind == "files":
            return
        self.assertTrue(finished, "every step was interrupted once")
        self.assertGreater(at, 4)
        self.assertIn(0, ended)

    def test_sigterm_at_every_step_of_a_checkout(self) -> None:
        self.interrupted_everywhere("SIGTERM", "files")

    def test_sigterm_at_every_step_of_a_whole_entry(self) -> None:
        self.interrupted_everywhere("SIGTERM", "entry")

    def test_sigkill_at_every_step_is_settled_by_the_next_sweep(self) -> None:
        self.interrupted_everywhere("SIGKILL", "entry")

    def test_a_real_process_that_comes_back_stops_it_and_is_on_record(self) -> None:
        """A real subprocess entering cwd after quarantine stops deletion and restores everything intact."""
        inject = """
real_ref = sc.Sweep._refusal
triggered = [False]
def hooked_ref(self, *args, **kwargs):
    if not triggered[0] and self._release is not None and self._release.parked_now is not None:
        triggered[0] = True
        pi = self._release.parked_now
        q_item = pi.quarantine_dir / pi.parked
        sc.guest = subprocess.Popen(["sleep", "60"], cwd=str(q_item), stdin=subprocess.DEVNULL, start_new_session=True)
        Path({pid!r}).write_text(str(sc.guest.pid))
        (self.proc / str(sc.guest.pid)).symlink_to(f"/proc/{{sc.guest.pid}}")
    return real_ref(self, *args, **kwargs)
sc.Sweep._refusal = hooked_ref
"""
        for kind, root in self.whole_and_partial():
            with self.subTest(kind=kind):
                before = files_in(root)
                pid = self.repo.parent / f"{kind}.pid"
                iso = self.iso_proc()
                try:
                    self.assertEqual(self.cycle(inject.format(pid=str(pid)), proc=iso), 0)
                finally:
                    if pid.exists():
                        os.kill(int(pid.read_text()), signal.SIGTERM)
                self.assertEqual(files_in(root), before)
                # The restored content is safe, but the still-live same-UID guest
                # prevents the last empty-quarantine rmdir. Keep its receipt.
                pending = self.report_dir / "release-pending.json"
                self.assertTrue(pending.exists())
                self.assertEqual(json.loads(pending.read_text())["stage"], "restore_failed")
                report = json.loads((self.report_dir / "last-report.json").read_text(encoding="utf-8"))
                self.assertGreaterEqual(report["kept"].get("in_use", 0), 1)
                subprocess.run(["rm", "-rf", str(root)], check=True)

    def test_an_error_and_running_out_of_time_are_on_record(self) -> None:
        raises = """
real = sc.Sweep._delete_quarantined_contents
def delete(self, release, *args):
    if release.deleting_started:
        {then}
    return real(self, release, *args)
sc.Sweep._delete_quarantined_contents = delete
"""
        for then, code, stopped in (
            ("release.files = 1; release.bytes = 4096; raise RuntimeError('boom')", 1, "interrupted"),
            ("release.files = 1; release.bytes = 4096; self.deadline = 0.0; return 'out_of_time'", 0, "out_of_time"),
            ("release.files = 1; release.bytes = 4096; self._share_end = 0.0; return 'time_share'", 0, "time_share"),
        ):
            with self.subTest(stopped):
                root = self.unpacked(stopped)
                self.assertEqual(self.cycle(raises.format(then=then)), code)
                rows = [row for row in self.rows() if row["name"].endswith(stopped)]
                self.assertEqual((rows[0]["partial"], rows[0]["stopped"]), (True, stopped))
                self.assertTrue((self.report_dir / "release-pending.json").exists())
                (self.report_dir / "release-pending.json").unlink(missing_ok=True)
                subprocess.run(["rm", "-rf", str(root)], check=True)

    def test_nothing_is_deleted_without_a_record(self) -> None:
        root = self.unpacked()
        self.report_dir.mkdir()
        (self.report_dir / "release-pending.json").write_text("{half a rec", encoding="utf-8")
        self.assertEqual(self.cycle(), 0)
        self.assertEqual(len(files_in(root)), len(self.FILES))
        self.assertEqual(json.loads((self.report_dir / "last-report.json").read_text())["kept"]["audit_unwritable"], 1)
        # Clear the corrupt pending file and establish a valid prior publication first.
        (self.report_dir / "release-pending.json").unlink()
        self.assertEqual(self.cycle(), 0)
        prev_ptr, prev_raw = scratch.read_latest_publication(self.report_dir)
        prev_rows = self.rows()
        # Re-create candidate and inject audit log failure: must exit 1, keep pending,
        # write no new audit row, and leave the prior valid publication pointer unchanged.
        self.unpacked("second")
        self.assertEqual(self.cycle("sc.Sweep._append_log = lambda self, entry: False"), 1)
        self.assertEqual(self.rows(), prev_rows)
        self.assertTrue((self.report_dir / "release-pending.json").exists())
        after_ptr, after_raw = scratch.read_latest_publication(self.report_dir)
        self.assertEqual(after_ptr["run_id"], prev_ptr["run_id"])
        self.assertEqual(after_raw, prev_raw)
        self.assertEqual(self.cycle(), 0)
        new_rows = [row for row in self.rows() if row["id"] not in {r["id"] for r in prev_rows}]
        self.assertEqual(len(new_rows), 1)
        self.assertTrue(new_rows[0]["reclaimed_unknown"])
        self.assertEqual(new_rows[0]["bytes"], 0)
        self.assertTrue((self.report_dir / "release-pending.json").exists())
        self.assertEqual(self.cycle(), 0)
        self.assertEqual(len(self.rows()), len(prev_rows) + 1)

    def test_pending_audit_survives_retention_through_formal_apply_recovery(self) -> None:
        self.config["worker_scratch_cleanup"]["log_retention_days"] = 2
        pending = self.report_dir / "release-pending.json"
        for unknown in (False, True):
            with self.subTest(unknown=unknown):
                root = self.fill(self.tmp("retention-" + str(unknown)), self.SMALL)
                if unknown:
                    inject = (
                        "real_unlink = os.unlink\n"
                        "def interrupted(*args, **kwargs):\n"
                        "    result = real_unlink(*args, **kwargs)\n"
                        "    os.kill(os.getpid(), signal.SIGKILL)\n"
                        "os.unlink = interrupted\n"
                    )
                else:
                    inject = (
                        "real_log = sc.Sweep._append_log\n"
                        "def interrupted(self, row):\n"
                        "    result = real_log(self, row)\n"
                        "    if result and not row.get('partial'):\n"
                        "        os.kill(os.getpid(), signal.SIGKILL)\n"
                        "    return result\n"
                        "sc.Sweep._append_log = interrupted\n"
                    )
                self.assertEqual(self.cycle(inject), -signal.SIGKILL)
                self.assertTrue(pending.exists())
                release_id = json.loads(pending.read_text())["id"]
                # First recovery records the unknown prefix, but cannot mutate.
                hold = "sc.Sweep._mutation_isolation_refusal = lambda *a, **k: 'unisolated_same_uid'"
                self.assertEqual(self.cycle(hold), 0)
                self.assertTrue(pending.exists())
                rows_before = self.rows()
                self.assertEqual(any(r.get("reclaimed_unknown") for r in rows_before), unknown)
                daily = next(self.report_dir.glob("[0-9]*.jsonl"))
                old_log = daily.with_name("20000101.jsonl")
                daily.rename(old_log)
                old_bytes = old_log.read_bytes()
                expired = time.time() - 3 * 86400
                os.utime(old_log, (expired, expired))
                unrelated = old_log.with_name("19990101.jsonl")
                unrelated.write_text(json.dumps({"id": "unrelated"}) + "\n")
                os.utime(unrelated, (expired, expired))
                # A normal successful --apply must retain the pending dependency,
                # while still pruning unrelated expired evidence.
                self.assertEqual(self.cycle(hold), 0)
                self.assertTrue(old_log.exists(), "pending dependency was pruned")
                self.assertEqual(old_log.read_bytes(), old_bytes)
                self.assertFalse(unrelated.exists())
                self.assertEqual(self.rows(), rows_before)
                self.assertEqual(self.cycle(), 0)
                self.assertFalse(root.exists())
                self.assertEqual(pending.exists(), unknown)
                if unknown:
                    self.assertTrue(old_log.exists())
                    sw = self.make()
                    sw.report_dir = self.report_dir
                    self.assertFalse(sw._is_booked_complete(release_id))
                    self.assertTrue(any(r.get("continued_from") == release_id and not r.get("partial") for r in self.rows()))
                    recovered = self.rows()
                    # A complete remainder must never erase the unknown prefix,
                    # including after another retention sweep.
                    self.assertEqual(self.cycle(), 0)
                    self.assertEqual(self.rows(), recovered)
                    self.assertTrue(pending.exists())
                    self.assertFalse(sw._is_booked_complete(release_id))
                else:
                    self.assertFalse(old_log.exists(), "settled logs should expire normally")
                    self.assertEqual(self.cycle(), 0)
                    self.assertEqual(self.rows(), [])

    def test_log_pruning_keeps_continuations_and_unreadable_pending_evidence(self) -> None:
        self.report_dir.mkdir(parents=True)
        pending_dir = self.report_dir / "pending"
        pending_dir.mkdir()
        pending = pending_dir / "release.json"
        pending.write_text(json.dumps({"id": "unfinished"}))
        logs = [self.report_dir / f"2000010{i}.jsonl" for i in range(1, 5)]
        for path, text in zip(logs, (
            json.dumps({"id": "unfinished", "reclaimed_unknown": True}),
            json.dumps({"id": "remainder", "continued_from": "unfinished"}),
            '{"id": "cut-short',
            json.dumps({"id": "unrelated"}),
        ), strict=True):
            path.write_text(text + "\n")
            os.utime(path, (1, 1))
        scratch.prune_sweep_logs(self.report_dir, 2)
        self.assertEqual([p.exists() for p in logs], [True, True, True, False])
        for bad in ('{"id":', '{}', '[]', '{"id": 123}'):
            with self.subTest(bad=bad):
                pending.write_text(bad)
                logs[-1].write_text('{"id": "unrelated"}\n')
                os.utime(logs[-1], (1, 1))
                scratch.prune_sweep_logs(self.report_dir, 2)
                self.assertTrue(all(p.exists() for p in logs))
        pending.unlink()
        legacy = self.report_dir / "release-pending.json"
        legacy.write_text('{"id": "unfinished"}')
        scratch.prune_sweep_logs(self.report_dir, 2)
        self.assertTrue(logs[1].exists())
        legacy.unlink()
        scratch.prune_sweep_logs(self.report_dir, 2)
        self.assertFalse(any(p.exists() for p in logs))

    def test_a_line_a_kill_cut_short_neither_counts_nor_spoils_the_next(self) -> None:
        self.unpacked()
        self.assertEqual(self.cycle(self.INTERRUPT.format(at=3, signal="SIGKILL")), -signal.SIGKILL)
        pending_path = self.report_dir / "release-pending.json"
        if pending_path.exists():
            release = json.loads(pending_path.read_text())["id"]
            log = self.report_dir / "20270101.jsonl"
            log.write_text(f'{{"ts": "x", "id": "{release}", "byt', encoding="utf-8")
        self.assertEqual(self.cycle(), 0)
        for path in self.report_dir.glob("[0-9]*.jsonl"):
            for line in path.read_text().splitlines():
                with contextlib.suppress(ValueError):
                    row = json.loads(line)
                    self.assertIn("id", row)
        self.assertFalse(pending_path.exists())

    def test_legacy_pending_worktree_and_identity_mismatch_are_preserved(self) -> None:
        # (a) Legacy worktree pending lacking identity, root disappeared, task changed to in_progress.
        root = self.worktree("wt-legacy")
        moved = self.repo.parent / "moved-wt-legacy"
        root.rename(moved)
        self.truth(tasks={"T-1": "in_progress"})
        self.report_dir.mkdir(parents=True, exist_ok=True)
        pending = self.report_dir / "release-pending.json"
        pending.write_text(json.dumps({
            "id": "legacy-wt-001", "name": "run/claude-1/wt-legacy", "checkout": "worktree",
            "root": str(root), "kept_files": 0,
            "evidence": {"run": "claude-1", "task": "T-1", "task_status": "done"},
            "files": [["README.md", 4096]],
        }), encoding="utf-8")
        self.assertEqual(self.cycle(), 0)
        listed = subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "list"], check=True, capture_output=True, text=True,
        ).stdout
        self.assertIn(str(root), listed)
        self.assertTrue(pending.exists())
        rows = [row for row in self.rows() if row["id"] == "legacy-wt-001"]
        self.assertEqual((len(rows), rows[0]["recovered"], rows[0]["identity_unverified"]), (1, True, True))
        # Second sweep must NOT duplicate the audit row or remove registration/pending.
        self.assertEqual(self.cycle(), 0)
        self.assertTrue(pending.exists())
        self.assertIn(str(root), subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "list"], check=True, capture_output=True, text=True,
        ).stdout)
        self.assertEqual(len([row for row in self.rows() if row["id"] == "legacy-wt-001"]), 1)
        # (b) Legacy worktree pending lacking verified identity must NOT move parked .git.
        wt2 = self.worktree("wt-parked")
        parked_git = wt2 / scratch._parked_name("legacy-wt-002", 1)
        dot_git_content = (wt2 / ".git").read_bytes()
        (wt2 / ".git").rename(parked_git)
        pending.write_text(json.dumps({
            "id": "legacy-wt-002", "name": "run/claude-1/wt-parked", "checkout": "worktree",
            "root": str(wt2), "kept_files": 0,
            "evidence": {"run": "claude-1", "task": "T-1", "task_status": "done"},
            "files": [["README.md", 4096]],
        }), encoding="utf-8")
        self.assertEqual(self.cycle(), 0)
        self.assertFalse((wt2 / ".git").exists())
        self.assertEqual(parked_git.read_bytes(), dot_git_content)
        self.assertTrue(pending.exists())
        # (c) Files pending whose root inode changed before restart preserves pending.
        copy = self.unpacked("inode-changed")
        st = copy.lstat()
        pst = copy.parent.lstat()
        pending.write_text(json.dumps({
            "id": "files-inode-003", "name": "run/claude-1/inode-changed", "checkout": "files",
            "root": str(copy), "root_identity": [st.st_dev, st.st_ino + 999999],
            "root_parent_identity": [pst.st_dev, pst.st_ino],
            "kept_files": 0, "evidence": {"run": "claude-1", "task": "T-1", "task_status": "done"},
            "files": [["README.md", 4096]], "dirs": [],
        }), encoding="utf-8")
        self.assertEqual(self.cycle(), 0)
        self.assertTrue(pending.exists())
        report = json.loads((self.report_dir / "last-report.json").read_text(encoding="utf-8"))
        self.assertTrue(any("identity" in err for err in report["errors"]))

    def test_evidence_of_the_run_is_part_of_the_record(self) -> None:
        self.unpacked()
        self.assertEqual(self.cycle(), 0)
        row = next(row for row in self.rows() if row["checkout"] == "files")
        self.assertEqual((row["task"], row["task_status"], row["run_finished_at"]), ("T-1", "done", "2026-12-31T02:00:00Z"))
        self.assertGreaterEqual(row["checks"], 3)


class ExactStateTests(CheckoutCase):
    """What the review of 1fbccf5c found: pushed content in the wrong place, and changes at the last moment."""

    def rows_kept(self, sweep_report: dict | None = None) -> list[dict]:
        return [json.loads(line) for line in scratch.read_latest_publication(self.report_dir)[1].splitlines()]

    def test_pushed_content_that_is_not_the_worktrees_own_is_a_change(self) -> None:
        other = self.FILES["docs/a.md"]

        def deleted(root: Path) -> None:
            (root / "src/app.py").unlink()

        def replaced(root: Path) -> None:
            (root / "src/app.py").write_text(other, encoding="utf-8")

        def untracked(root: Path) -> None:
            (root / "src/copy.py").write_text(other, encoding="utf-8")

        def ignored(root: Path) -> None:
            (root / "final.receipt").write_text(other, encoding="utf-8")

        def moved(root: Path) -> None:
            (root / "docs/a.md").rename(root / "docs/b.md")

        def executable(root: Path) -> None:
            (root / "src/app.py").chmod(0o755)

        def only_staged(root: Path) -> None:
            replaced(root)
            git(root, "add", "src/app.py")
            (root / "src/app.py").write_text(self.FILES["src/app.py"], encoding="utf-8")

        def staged_mode(root: Path) -> None:
            git(root, "update-index", "--chmod=+x", "src/app.py")

        def staged_removal(root: Path) -> None:
            git(root, "rm", "-q", "--cached", "src/app.py")

        def announced(root: Path) -> None:
            untracked(root)
            git(root, "add", "-N", "src/copy.py")

        def deleted_and_hidden(root: Path) -> None:
            git(root, "update-index", "--skip-worktree", "src/app.py")
            deleted(root)

        def other_patterns(root: Path) -> None:
            git(root, "sparse-checkout", "set", "--no-cone", "/*", "!/docs/a.md")

        def own_setting(root: Path) -> None:
            git(root, "config", "--worktree", "user.note", "only here")
            replaced(root)

        def replaced_and_hidden(root: Path) -> None:
            git(root, "update-index", "--assume-unchanged", "src/app.py")
            replaced(root)

        cases = {
            deleted: {"src/app.py": "missing"}, replaced: {"src/app.py": "modified"},
            untracked: {"src/copy.py": "untracked"}, ignored: {"final.receipt": "untracked"},
            moved: {"docs/a.md": "missing", "docs/b.md": "untracked"}, executable: {"src/app.py": "mode_changed"},
            only_staged: {"src/app.py": "staged"}, staged_mode: {"src/app.py": "staged"},
            staged_removal: {"src/app.py": "staged"}, announced: {"src/copy.py": "untracked"},
            deleted_and_hidden: {"src/app.py": "missing"}, replaced_and_hidden: {"src/app.py": "modified"},
            other_patterns: {"docs/a.md": "missing", "": "git_metadata"},
            own_setting: {"src/app.py": "modified", "": "git_metadata"},
        }
        before = {}
        for change in cases:
            root = self.worktree(change.__name__)
            change(root)
            before[root] = files_in(root)
        self.truth()
        for hours in (2, 999):
            self.assertEqual(self.cycle(hours=hours), 0)
            report = json.loads((self.report_dir / "last-report.json").read_text())
            self.assertEqual(report["copies"], 0)
            self.assertEqual({root: files_in(root) for root in before}, before)
            rows = {row["path"]: row for row in self.rows_kept()}
            for change in cases:
                shown = f"run/claude-1/{change.__name__}"
                self.assertEqual(rows[shown]["because"], "worktree", change.__name__)
                self.assertTrue(rows[shown]["registration"]["registered"], change.__name__)
                self.assertTrue(rows[shown]["registration"]["link_consistent"], change.__name__)
                self.assertIn("git", rows[shown], change.__name__)
        registered = len(list((self.repo / ".git/worktrees").iterdir()))
        self.assertEqual(registered, len(cases))

    def three_kinds(self, label: str) -> Iterator[tuple[str, Path]]:
        yield "entry", self.fill(self.tmp(label))
        yield "files", self.unpacked(f"{label}-files")

    def during_the_last_read(self, root: Path, act, *, subdir_only: bool = False) -> dict:
        """Sweep, and call `act(path)` once during post-quarantine re-verification hashing."""
        real, done = scratch._hash_content, []

        def read(handle, size, tick):
            path = Path(os.readlink(f"/proc/self/fd/{handle}"))
            in_verify = any(
                frame.name in {"check_leaf", "_verify_quarantined_item", "_verify_quarantined_subtree"}
                for frame in traceback.extract_stack(limit=6)
            )
            matches_scope = (not subdir_only) or (path.parent.name in {"src", "docs"})
            if in_verify and matches_scope and (".quarantine" in str(path) or scratch.QUARANTINE_PREFIX in str(path)) and not done:
                done.append(path)
                self.handle = handle
                act(path)
            return real(handle, size, tick)

        with mock.patch.object(scratch, "_hash_content", read):
            report = self.release(hours=30)
        self.assertEqual(len(done), 1)
        return {**report, "at": done[0]}

    def test_a_process_that_comes_during_the_last_read_stops_it(self) -> None:
        for number, (kind, root) in enumerate(self.three_kinds("comes"), 1):
            with self.subTest(kind=kind):
                before = files_in(root)
                if kind == "worktree":
                    self.release(hours=30)
                    self.assertEqual(files_in(root), before)
                else:
                    report = self.during_the_last_read(root, lambda _path, root=root, number=number: self.process(number, cwd=root))
                    self.assertEqual((files_in(root), report["kept"].get("in_use", 0) >= 1, report["bytes"]), (before, True, 0))
                subprocess.run(["rm", "-rf", str(self.proc / str(number)), str(root)], check=True)
                git(self.repo, "worktree", "prune")

    def test_a_file_replaced_during_the_last_read_is_the_one_that_stays(self) -> None:
        """The old content was pushed; replacing the file in quarantine aborts and restores it intact."""
        for kind, root in self.three_kinds("replaced"):
            with self.subTest(kind=kind):
                if kind == "worktree":
                    self.release(hours=30)
                    self.assertTrue(root.exists())
                else:
                    replaced_name: list[str] = []

                    def replace(path: Path, replaced_name=replaced_name) -> None:
                        replaced_name.append(path.name)
                        new = self.home / "new"
                        new.write_text("work nobody pushed\n", encoding="utf-8")
                        new.replace(path)

                    self.during_the_last_read(root, replace)
                    self.assertEqual(list(root.rglob(replaced_name[0]))[0].read_text(encoding="utf-8"), "work nobody pushed\n")
                    self.assertEqual([path for path in root.rglob("*") if path.name.startswith(".scratch-cleanup-")], [])
                git(self.repo, "worktree", "prune")
                subprocess.run(["rm", "-rf", str(root)], check=True)
                git(self.repo, "worktree", "prune")

    def test_a_directory_replaced_during_the_last_read_is_left_alone(self) -> None:
        for kind, root in self.three_kinds("folder"):
            with self.subTest(kind=kind):
                if kind == "worktree":
                    self.release(hours=30)
                    self.assertTrue(root.exists())
                else:
                    aside = self.home / f"aside-{kind}"
                    replaced_paths: list[Path] = []

                    def replace(path: Path, aside=aside, replaced_paths=replaced_paths) -> None:
                        replaced_paths.append(path)
                        path.parent.rename(aside)
                        path.parent.mkdir()
                        (path.parent / path.name).write_text("work nobody pushed\n", encoding="utf-8")

                    self.during_the_last_read(root, replace, subdir_only=True)
                    target_name = replaced_paths[0].name
                    preserved = list(root.rglob(target_name)) or [replaced_paths[0]]
                    self.assertEqual(preserved[0].read_text(encoding="utf-8"), "work nobody pushed\n")
                    self.assertTrue((aside / target_name).exists())
                git(self.repo, "worktree", "prune")
                subprocess.run(["rm", "-rf", str(root)], check=True)
                git(self.repo, "worktree", "prune")

    def test_what_takes_the_place_of_a_file_or_a_directory_at_the_very_last_step_stays(self) -> None:
        """Replacing the root with foreign content before quarantine leaves foreign content untouched."""
        real_r2 = scratch._renameat2_noreplace
        root = self.unpacked()
        done: list[str] = []

        def raced_renameat2(src_fd, src, dst_fd, dst):
            if not done and src == root.name:
                done.append(src)
                saved = self.repo.parent / "saved-orig"
                root.rename(saved)
                root.mkdir()
                (root / "foreign.txt").write_text("work nobody pushed\n", encoding="utf-8")
            return real_r2(src_fd, src, dst_fd, dst)

        with mock.patch.object(scratch, "_renameat2_noreplace", raced_renameat2):
            report = self.release()
        self.assertEqual(done, [root.name])
        self.assertEqual((root / "foreign.txt").read_text(encoding="utf-8"), "work nobody pushed\n")
        self.assertEqual(report["copies"], 0)
        self.assertEqual(report["removed"], 0)
        self.assertEqual(len(files_in(self.repo.parent / "saved-orig")), len(self.FILES))

    def test_an_open_or_mapped_file_stays_whoever_has_it(self) -> None:
        """Another account's open files are not in the process table this one can read. The kernel knows them."""
        code = (
            "import mmap, sys\nhandle = open(sys.argv[1])\n"
            "if sys.argv[2] == 'mapped':\n    area = mmap.mmap(handle.fileno(), 0, prot=mmap.PROT_READ)\n    handle.close()\n"
            "print('ready', flush=True)\nsys.stdin.read()"
        )
        for how in ("open", "mapped"):
            for kind, root in self.three_kinds(how):
                with self.subTest(how=how, kind=kind):
                    before = files_in(root)
                    with subprocess.Popen(
                        [sys.executable, "-c", code, str(root / "src/app.py"), how], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    ) as child:
                        child.stdout.readline()
                        report = self.release(hours=30)  # With an empty process table.
                        child.stdin.close()
                    # The one larger file of a worktree went before it.
                    self.assertEqual(before.keys() - files_in(root).keys(), {".gitignore"} if kind == "worktree" else set())
                    self.assertEqual(report["kept"]["in_use"], 1)
                    git(self.repo, "worktree", "prune")
                    subprocess.run(["rm", "-rf", str(root)], check=True)
                    git(self.repo, "worktree", "prune")

    def test_a_file_somebody_starts_to_open_during_the_last_read_stays(self) -> None:
        root = self.unpacked()
        children = []
        opened_name: list[str] = []

        def start_to_open(path: Path) -> None:
            opened_name.append(path.name)
            code = "import sys; print(open(sys.argv[1]).read())"
            children.append(subprocess.Popen([sys.executable, "-c", code, str(path)], stdout=subprocess.PIPE))
            deadline = time.monotonic() + 30.0
            while fcntl.fcntl(self.handle, fcntl.F_GETLEASE) == fcntl.F_WRLCK and time.monotonic() < deadline:
                time.sleep(0.01)

        self.during_the_last_read(root, start_to_open)
        output, _errors = children[0].communicate(timeout=30)
        restored = next(root.rglob(opened_name[0]))
        expected_text = restored.read_text(encoding="utf-8")
        self.assertEqual(output.decode(), expected_text + "\n")
        self.assertTrue(restored.exists())

    def test_names_with_spaces_are_found_in_arguments_and_variables(self) -> None:
        cases = {
            "argument": ("cmdline", lambda path: f"tool\0{path}/src/app.py\0-x\0"),
            "option": ("cmdline", lambda path: f"tool\0--input={path}\0"),
            "shell quotes": ("cmdline", lambda path: f"sh\0-c\0cat '{path}/README.md' | wc\0"),
            "shell escapes": ("cmdline", lambda path: "sh\0-c\0cat " + str(path).replace(" ", "\\ ") + " && true\0"),
            "address": ("cmdline", lambda path: "view\0file://" + str(path).replace(" ", "%20") + "/README.md\0"),
            "variable": ("environ", lambda path: f"A=b\0WORK={path}\0SECRET=do-not-record\0"),
            "list": ("environ", lambda path: f"PYTHONPATH=/usr/lib:{path}/src:/opt\0SECRET=do-not-record\0"),
            "odd spelling": ("environ", lambda path: "WORK=" + str(path).replace("/scratch/", "/scratch/.//") + "\0"),
        }
        roots: dict[Path, str] = {}
        self.truth()
        for number, (label, (source, text)) in enumerate(cases.items(), 1):
            run_id = f"run with spaces {number}"
            self.receipt(run_id)
            for root in (self.fill(self.tmp(f"two words {number}")), self.fill(self.entry(run_id, self.runs) / "base")):
                process = self.proc / str(len(roots) + 1)
                process.mkdir()
                (process / source).write_bytes(os.fsencode(text(root)))
                roots[root] = label
        self.assertEqual(self.cycle(), 0)
        for root, label in roots.items():
            with self.subTest(label, root=root):
                self.assertEqual(len(files_in(root)), len(self.FILES))
        subprocess.run(["rm", "-rf", *map(str, self.proc.iterdir())], check=True)
        self.assertEqual(self.cycle(), 0)
        self.assertFalse(any(root.exists() for root in roots))
        written = b"".join(path.read_bytes() for path in self.report_dir.iterdir() if path.is_file())
        self.assertNotIn(b"do-not-record", written)

    def test_a_mention_is_found_however_the_document_writes_it(self) -> None:
        root = self.tmp('work "a" 暫存')
        for text in (f"see {root}.", f"see {root}/src/app.py for it", f"({root})"):
            with self.subTest(text=text):
                self.fill(root)
                self.assertIn("mentioned", self.release(hours=999, documents=[json.dumps({"next": text})])["kept"])
                self.assertEqual(len(files_in(root)), len(self.FILES))

    def test_places_reached_through_a_link_are_the_same_places(self) -> None:
        alias = self.repo.parent / "alias"
        alias.symlink_to(self.root)
        self.config["worker_scratch_cleanup"]["root"] = str(alias)
        root = self.fill(self.tmp("linked"))
        self.process(5, environ=f"WORK={alias / root.name}")
        self.assertEqual(self.release(hours=999)["kept"]["in_use"], 1)
        subprocess.run(["rm", "-rf", str(self.proc / "5")], check=True)
        note = json.dumps({"next": f"see {alias / root.name}/src"})
        self.assertIn("mentioned", self.release(hours=999, documents=[note])["kept"])
        self.assertEqual(len(files_in(root)), len(self.FILES))


class OwnerTests(CheckoutCase):
    """/tmp and run scratch answer to the same rule: whose it is, and whether that card is done."""

    def test_an_entry_in_tmp_follows_the_card_of_its_run(self) -> None:
        mine = "codex-20261231T050000Z-eeeeeeee"
        root = self.fill(self.root / f"compare-{mine}")
        window = {"started_at": "2026-01-01T00:00:00Z", "finished_at": "2036-01-01T00:00:00Z"}
        self.receipt(mine, task="T-2", **window)
        for status in ("in_progress", "review", "review_approved", "blocked", "todo", "", "odd"):
            for hours in (30, 999):
                with self.subTest(status=status, hours=hours):
                    report = self.release(hours=hours, tasks={"T-1": "done", "T-2": status})
                    self.assertEqual((report["removed"], report["copies"], report["kept"]["open_task"]), (0, 0, 1))
        going = {"workers": {mine: {"status": "running", "task_id": "T-2"}}}
        done = {"T-1": "done", "T-2": "done"}
        self.assertEqual(self.release(hours=999, tasks=done, state=going)["kept"]["active_run"], 1)
        self.assertEqual(self.release(hours=999, tasks={"T-1": "done"})["kept"]["task_unknown"], 1)
        self.assertEqual(len(files_in(root)), len(self.FILES))
        self.assertEqual(self.release(hours=30, tasks=done)["removed"], 1)
        self.assertFalse(root.exists())

    def test_what_nobody_can_attribute_is_kept_and_listed(self) -> None:
        window = {"started_at": "2026-01-01T00:00:00Z", "finished_at": "2036-01-01T00:00:00Z"}
        second = "codex-20261231T050000Z-eeeeeeee"
        later = "codex-20261231T060000Z-ffffffff"
        self.receipt(second, **window)
        self.receipt(later, started_at="2026-01-01T00:00:00Z", finished_at="2026-01-02T00:00:00Z")
        names = {
            "compare": "owner_unknown", "T-1": "owner_unknown", f"{RUN}-{second}": "owner_unknown",
            "pytest-of-somebody": "owner_unknown", f"x{RUN}0": "owner_unknown",
            "pi-20261231T070000Z-99999999": "run_unknown",
            f"made-after-{later}": "owner_unknown",  # Somebody else used the name of a run that was over.
        }
        for name in names:
            self.fill(self.root / name)
        before = files_in(self.root)
        for hours in (30, 80, 999):
            report = self.release(hours=hours)
            self.assertEqual((report["removed"], report["copies"]), (0, 0))
            self.assertEqual(report["kept"], {"owner_unknown": 6, "run_unknown": 1, "recent" if hours == 2 else "unproven": 1})
        self.assertEqual(files_in(self.root), before)
        because = {row["path"].removeprefix("tmp/"): row["because"] for row in report["undecided"]["largest"]}
        self.assertEqual({name: because[name] for name in names}, names)


class ProgressTests(CheckoutCase):
    """One candidate, however large, holds up neither the others nor itself for ever."""

    # Every look at the process table takes one second of a clock only this process has.
    SLOW = """
import types
clock = [0.0]
sc.time = types.SimpleNamespace(monotonic=lambda: clock[0], time=sc.time.time)
real = sc.Sweep._process_names
def look(self):
    clock[0] += 1.0
    return real(self)
sc.Sweep._process_names = look
"""

    def setUp(self) -> None:
        super().setUp()
        self.many = {f"bulk/{index}.txt": f"{index}\n" * (index + 1) for index in range(40)}
        self.fill(self.repo, self.many)
        self.publish()
        self.truth()

    def shared(self, seconds: float, sweep_seconds: float = 1e6) -> str:
        self.config["worker_scratch_cleanup"]["max_runtime_seconds"] = sweep_seconds
        return self.SLOW + f"\nsc.CANDIDATE_SECONDS = {seconds}\n"

    def aged(self, run_id: str, mtime: float) -> Path:
        entry = self.entry(run_id, self.runs, text="what this round found\n")
        self.receipt(run_id)
        os.utime(entry, (mtime, mtime))
        return entry

    def test_the_oldest_candidate_uses_its_share_and_the_rest_go(self) -> None:
        everything = {**self.FILES, **self.many}
        large = self.fill(self.aged("claude-0", 1.0) / "base", everything)
        small = [self.fill(self.aged(f"claude-{number + 2}", 2.0 + number) / "base") for number in range(3)]
        pending = self.report_dir / "release-pending.json"

        def remaining_count() -> int:
            if large.exists():
                return len(files_in(large))
            if pending.exists():
                pend = json.loads(pending.read_text(encoding="utf-8"))
                q_dir = pend.get("quarantine_dir")
                if q_dir and Path(q_dir).exists():
                    return sum(1 for p in Path(q_dir).rglob("*") if p.is_file() or p.is_symlink())
            return 0

        left = [remaining_count()]
        for _round in range(12):
            self.assertEqual(self.cycle(self.shared(30.0)), 0)
            self.assertFalse(any(root.exists() for root in small))
            rem = remaining_count()
            left.append(rem)
            if not large.exists() and not pending.exists():
                break
            report = json.loads((self.report_dir / "last-report.json").read_text())
            self.assertEqual(report["truncated"], False)
            if large.exists():
                self.assertEqual(report["kept"]["time_share"], 1)
        self.assertEqual(left[-1], 0)
        self.assertEqual(left, sorted(set(left), reverse=True), "each round took some")
        rows = [row for row in self.rows() if row["name"] == "run/claude-0/base"]
        self.assertEqual(sum(row["files"] for row in rows), len(everything))
        self.assertEqual([row.get("partial", False) for row in rows], [True] * (len(rows) - 1) + [False])

    def test_the_next_part_does_not_wait_for_the_last_one_to_age(self) -> None:
        """Under whole-unit quarantine, a checkout that hits time_share stays whole and completes once budget suffices."""
        root = self.fill(self.run_dir / "base", {**self.FILES, **self.many})
        before = files_in(root)
        slow_once = """
real_blob = sc._blob_id
def blob(path, info, *tick):
    clock[0] += 10.0
    return real_blob(path, info, *tick)
sc._blob_id = blob
"""
        self.assertEqual(self.cycle(self.shared(15.0) + slow_once, hours=30), 0)
        self.assertEqual(files_in(root), before)
        self.assertEqual(self.cycle(self.shared(500.0), hours=30), 0)
        self.assertFalse(root.exists())

    def test_reading_and_comparing_count_as_well(self) -> None:
        """A candidate that cannot even be compared in time is kept, and what comes after it goes."""
        slow = """
real_blob = sc._blob_id
def blob(path, info, *tick):
    if "claude-0" in str(path): clock[0] += 100.0
    return real_blob(path, info, *tick)
sc._blob_id = blob
"""
        entry = self.aged("claude-0", 1.0)
        large = self.fill(entry / "base", {**self.FILES, **self.many})
        later = self.fill(self.aged("claude-2", 2.0) / "base")
        whole = self.fill(self.tmp("later"))
        before = files_in(entry)
        for _round in range(2):
            self.assertEqual(self.cycle(self.shared(50.0) + slow), 0)
            self.assertEqual((files_in(entry), later.exists(), whole.exists()), (before, False, False))
        report = json.loads((self.report_dir / "last-report.json").read_text())
        self.assertEqual((report["copies"], report["truncated"]), (0, False))
        self.assertGreaterEqual(report["kept"]["time_share"], 1)
        self.assertTrue(large.exists())

    def test_a_checkout_too_large_to_compare_in_one_share_still_gets_smaller(self) -> None:
        """Unsafe in-place partial dismantling is abandoned: exceeding time_share keeps the checkout whole."""
        slow = """
real_blob = sc._blob_id
def blob(path, info, *tick):
    clock[0] += 5.0
    return real_blob(path, info, *tick)
sc._blob_id = blob
"""
        root = self.fill(self.run_dir / "too-big", {**self.FILES, **self.many})
        before = files_in(root)
        self.assertEqual(self.cycle(self.shared(30.0) + slow), 0)
        self.assertEqual(files_in(root), before)
        report = json.loads((self.report_dir / "last-report.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(report["kept"].get("time_share", 0), 1)
        # With adequate budget it releases cleanly as one unit.
        self.assertEqual(self.cycle(self.shared(600.0)), 0)
        self.assertFalse(root.exists())

    def test_worktree_stays_whole_while_large_non_git_copy_finishes(self) -> None:
        """Registered worktrees stay untouched across sweeps; large non-git copies release whole."""
        wt = self.worktree("tree-stay")
        wt_before = files_in(wt)
        copy = self.fill(self.run_dir / "copy-large", {**self.FILES, **self.many})
        self.assertEqual(self.cycle(self.shared(600.0)), 0)
        self.assertFalse(copy.exists())
        self.assertEqual(files_in(wt), wt_before)
        self.assertTrue((wt / ".git").is_file())

    def test_sweeps_that_run_out_of_time_take_turns(self) -> None:
        """Three entries that stay use up every sweep; the fourth still gets its turn."""
        slow = """
real_consider = sc.Sweep.consider
def consider(self, entry):
    clock[0] += 40.0
    return real_consider(self, entry)
sc.Sweep.consider = consider
"""
        for number in range(6):
            self.aged(f"claude-{number}0", 1.0 + number)
        last = self.fill(self.aged("claude-99", 9.0) / "base")
        rounds = 0
        while last.exists() and rounds < 6:
            self.assertEqual(self.cycle(self.shared(1000.0, sweep_seconds=100.0) + slow), 0)
            rounds += 1
            report = json.loads((self.report_dir / "last-report.json").read_text())
            if last.exists():
                self.assertTrue(report["truncated"])
                self.assertIn("not_reached", report["kept_list"]["reasons"])
        self.assertFalse(last.exists())
        self.assertGreater(rounds, 1)


class KeptListTests(CheckoutCase):
    def listed(self) -> tuple[dict, list[dict], bytes]:
        report, text = scratch.read_latest_publication(self.report_dir)
        return report, [json.loads(line) for line in text.splitlines()], text

    def test_every_item_is_listed_and_adds_up_to_what_is_on_disk(self) -> None:
        root = self.unpacked()
        only_here = {f"src/only/{number}.txt": f"only here {number}\n" * number for number in range(1, 31)}
        self.fill(root, only_here)
        (root / "node_modules/pkg").mkdir(parents=True)
        self.fill(root, {"node_modules/pkg/a.js": "a\n", "node_modules/pkg/b.js": "b\n"})
        (root / "outside").symlink_to(self.home)
        (self.run_dir / "pushed.md").write_text(self.FILES["README.md"], encoding="utf-8")
        nobody = self.fill(self.root / "who knows", {"a/b.txt": "x" * 9000, "c.txt": ""})
        gone = self.fill(self.tmp("gone"))
        self.truth()
        self.assertEqual(self.cycle(), 0)
        report, rows, text = self.listed()
        self.assertFalse(gone.exists())
        on_disk = {**{f"run/{name}": size for name, size in files_in(self.runs).items()},
                   **{f"tmp/{name}": size for name, size in files_in(self.root).items()}}
        self.assertEqual(sum(row["files"] for row in rows), len(on_disk))
        self.assertEqual(sum(row["bytes"] for row in rows), sum(on_disk.values()))
        because = {row["path"]: row["because"] for row in rows}
        self.assertEqual(len(because), len(rows))
        base = "run/claude-1/base"
        self.assertEqual(because["run/claude-1"], "beside_unsaved")
        self.assertEqual(because[base], "beside_unsaved")
        self.assertEqual(because[f"{base}/node_modules"], "unproven")
        self.assertEqual(because[f"{base}/outside"], "external_symlink")
        self.assertEqual(because[f"tmp/{nobody.name}"], "owner_unknown")
        owner = next(row for row in rows if row["path"] == "run/claude-1")
        self.assertEqual((owner["run"], owner["task"], owner["task_status"]), ("claude-1", "T-1", "done"))
        unknown = next(row for row in rows if row["entry"] == f"tmp/{nobody.name}")
        self.assertEqual((unknown["run"], unknown["task"], unknown["files"]), (None, None, 2))
        totals = report["kept_list"]
        self.assertEqual((totals["items"], totals["files"], totals["bytes"]), (len(rows), len(on_disk), sum(on_disk.values())))
        for reason, total in totals["reasons"].items():
            mine = [row for row in rows if row["because"] == reason]
            self.assertEqual((total["items"], total["files"], total["bytes"], total["unmeasured"]), (
                len(mine), sum(row["files"] for row in mine), sum(row["bytes"] for row in mine), 0,
            ))
        self.assertEqual(totals["sha256"], hashlib.sha256(text).hexdigest())
        self.assertEqual((report["undecided"]["count"], len(report["undecided"]["largest"])), (len(rows), min(len(rows), 20)))
        # The report goes into the runtime state, where a whole path would protect what it names.
        self.assertNotIn(str(self.repo.parent), json.dumps(report))

    def test_what_stays_for_a_plain_reason_is_listed_too_and_measured_by_hand(self) -> None:
        self.receipt("claude-1", status="running", finished_at=None)
        excluded = self.entry("claude-1001", self.root)
        self.truth()
        self.assertEqual(self.cycle(), 0)
        report_cycle, rows, _text = self.listed()
        self.assertEqual({row["path"]: (row["because"], row["files"]) for row in rows}, {
            "run/claude-1": ("active_run", 1), f"tmp/{excluded.name}": ("excluded", 1),
        })
        self.assertEqual(report_cycle["kept_list"]["unmeasured"], 0)
        report = self.sweep(apply=False)
        self.assertEqual((report["kept_list"]["files"], report["kept_list"]["unmeasured"]), (2, 0))
        # A mixed checkout stays whole under whole-unit quarantine (0 copies deleted, all files accounted for).
        self.receipt("claude-1")
        (self.unpacked() / "src/new.py").write_text("print(5)\n", encoding="utf-8")
        report = self.sweep(apply=False)
        self.assertEqual((report["copies"], report["kept_list"]["files"]), (0, 2 + len(self.FILES) + 1))

    def test_the_state_of_a_repository_is_part_of_its_row(self) -> None:
        clone = self.root / "holder/clone"
        git(self.repo, "clone", "-q", str(self.repo), str(clone))
        (clone / "src/app.py").write_text("stashed\n", encoding="utf-8")
        git(clone, "stash", "push", "-q")
        git(clone, "checkout", "-q", "-b", "task/T-7")
        git(clone, "commit", "-q", "--allow-empty", "-m", "local only")
        (clone / "src/app.py").write_text("changed\n", encoding="utf-8")
        (clone / "new.txt").write_text("x\n", encoding="utf-8")
        (clone / "final.receipt").write_text("x\n", encoding="utf-8")
        tree = self.worktree()
        git(tree, "commit", "-q", "--allow-empty", "-m", "local only")
        self.truth(tasks={"T-1": "done", "T-7": "review"})
        self.assertEqual(self.cycle(), 0)
        _report, rows, _text = self.listed()
        row = next(row for row in rows if row["path"] == "tmp/holder/clone")
        self.assertEqual((row["because"], row["task"], row["task_status"]), ("owner_unknown", "T-7", "review"))
        state = row["git"]
        self.assertEqual(
            {key: state[key] for key in ("branch", "changed", "untracked", "ignored", "unpushed", "stashes")},
            {"branch": "task/T-7", "changed": 1, "untracked": 1, "ignored": 1, "unpushed": 1, "stashes": 1},
        )
        row = next(row for row in rows if row["path"] == "run/claude-1/tree")
        self.assertEqual((row["because"], row["git"]["unpushed"], row["git"]["changed"]), ("worktree", 1, 0))
        self.assertTrue(row["registration"]["registered"])
        self.assertTrue(row["registration"]["link_consistent"])

    def test_what_nobody_can_attribute_is_not_measured_again_every_hour(self) -> None:
        nobody = self.fill(self.root / "who knows")
        self.truth()
        count = "real = sc.Sweep._measure\ndef measure(self, entry, end):\n    print('measured', entry.name, file=sys.stderr)\n    return real(self, entry, end)\nsc.Sweep._measure = measure"
        for hours, expected in ((30, 1), (31, 0), (40, 1)):
            self.assertEqual(self.cycle(count, hours=hours), 0)
            log = (self.report_dir / "stderr.log").read_text()
            self.assertEqual(log.count(f"measured tmp/{nobody.name}"), expected, hours)
            _report, rows, _text = self.listed()
            row = next(row for row in rows if row["entry"] == f"tmp/{nobody.name}")
            self.assertEqual((row["files"], "measured_at" in row), (len(self.FILES), not expected))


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
        in_tmp, in_runs = self.entry(RUN, self.root), self.entry(RUN, self.runs)
        process = self.proc / "4242"
        process.mkdir()
        (process / "cwd").symlink_to(in_runs)
        # Same-UID peer: `in_runs` is explicitly `in_use`, and `in_tmp` fails closed
        # as `unisolated_same_uid` (never misclassified as `in_use`, never deleted).
        self.assertEqual(self.sweep()["kept"], {"in_use": 1, "unisolated_same_uid": 1})
        self.assertEqual((in_tmp.exists(), in_runs.exists()), (True, True))
        # Different-UID process referencing `in_runs`: `in_runs` stays `in_use`,
        # while the identically named `in_tmp` entry is safely removed.
        real_stat = os.stat
        proc_str = str(process)

        def foreign_uid_stat(path, *args, **kwargs):
            st = real_stat(path, *args, **kwargs)
            if os.path.normpath(os.fspath(path)) == proc_str:
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, os.getuid() + 1, *st[5:]))
            return st

        with mock.patch.object(scratch.os, "stat", side_effect=foreign_uid_stat):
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
        self.truth()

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

    def test_v41_no_automatic_docker_mutation(self) -> None:
        (self.repo / ".orchestrator/state.json").write_text('{"workers": {}}', encoding="utf-8")
        (self.repo / "ai-status.json").write_text('{"tasks": []}', encoding="utf-8")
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

        self.offset = 999 * 3600.0
        for mode in ("normal", "tmp_pressure", "bad_board", "unisolated"):
            self.truth()
            candidate = self.entry("docker-boundary-" + mode)
            if mode == "bad_board":
                (self.repo / "ai-status.json").write_text("{", encoding="utf-8")
            extra = {} if mode == "normal" else {"pressure": True, "pressured_places": ["tmp"]}
            argv = ["scratch_cleanup.py", "--request", json.dumps({**request, **extra}), "--apply"]
            with (
                mock.patch.object(scratch.subprocess, "run", run),
                mock.patch.object(scratch.os, "nice", lambda _inc: 0),
                mock.patch.object(sys, "argv", argv),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
                mock.patch.object(scratch.Sweep.__init__, "__kwdefaults__", {**scratch.Sweep.__init__.__kwdefaults__, "proc": self.proc}),
                mock.patch.object(scratch.Sweep, "_mutation_isolation_refusal", return_value="unisolated_same_uid" if mode == "unisolated" else None),
            ):
                with self.subTest(mode=mode):
                    self.assertEqual(scratch.main(), 1 if mode == "bad_board" else 0)
                    self.assertEqual(commands, [])
                    self.assertEqual(candidate.exists(), mode in {"bad_board", "unisolated"})
        report = json.loads((report_dir / "last-report.json").read_text(encoding="utf-8"))
        self.assertNotIn("build_cache", report)
        self.assertEqual(report["isolation_capability"]["status"], "missing_same_uid_isolation")

    def test_v41_nonobject_capability_does_not_interrupt_ticks(self) -> None:
        self.report_dir.mkdir(parents=True)
        path = self.report_dir / "last-report.json"
        for capability in ("broken", [1], 3, False, []):
            with self.subTest(capability=capability):
                state = {}
                path.write_text(json.dumps({"isolation_capability": capability}), encoding="utf-8")
                self.disk_used = 85.0
                with mock.patch.object(scratch, "_start_sweep", return_value=False):
                    for _ in range(2):
                        supervisor.maintain_worker_scratch(self.config, state)
                    record = state["worker_scratch_cleanup"]
                    self.assertIn("last_error", record)
                    self.assertEqual(record["report_stamp"], path.stat().st_mtime_ns)
                    self.assertEqual(record["disk_pressure"]["used_percent"], 85.0)
                    path.write_text(json.dumps({"removed": 1, "bytes": 128}), encoding="utf-8")
                    supervisor.maintain_worker_scratch(self.config, state)
                    self.assertEqual(record["last_report"]["removed"], 1)
                    self.assertNotIn("last_error", record)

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
            tasks={"T-OPEN": "review", "T-DONE": "done", "T-1": "done"},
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
        empty_proc = self.iso_proc()
        started: list[subprocess.Popen] = []
        real = subprocess.Popen

        def launch(args, **kwargs):
            # Inject isolated empty proc dir so host nondumpable processes do not mask the contract.
            cmd = [
                sys.executable, "-c",
                f"import sys; sys.path.insert(0, {str(THIS_DIR)!r}); import scratch_cleanup as sc; "
                f"from pathlib import Path; sc.Sweep.__init__.__kwdefaults__['proc'] = Path({str(empty_proc)!r}); "
                f"sys.argv = {args[1:]!r}; raise SystemExit(sc.main())",
            ]
            started.append(real(cmd, **{k: v for k, v in kwargs.items()}))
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

    def test_a_sweep_that_did_not_start_does_not_put_off_the_next(self) -> None:
        self.report_dir.mkdir(parents=True)
        record = {"last_started_at": (datetime.now(UTC) - timedelta(minutes=31)).isoformat()}
        state = {"worker_scratch_cleanup": dict(record)}
        self.disk_used = 90.0
        with (self.report_dir / "sweep.lock").open("ab") as other:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.object(scratch.subprocess, "Popen") as popen:
                for _cycle in range(3):
                    scratch.maintain_worker_scratch(self.config, state)
                popen.assert_not_called()
            self.assertEqual(state["worker_scratch_cleanup"]["last_started_at"], record["last_started_at"])
        with mock.patch.object(scratch.subprocess, "Popen") as popen:
            self.assertTrue(scratch.maintain_worker_scratch(self.config, state))
            self.assertEqual(popen.call_count, 1)
            self.assertGreater(state["worker_scratch_cleanup"]["last_started_at"], record["last_started_at"])
            self.assertFalse(scratch.maintain_worker_scratch(self.config, state))
            self.assertEqual(popen.call_count, 1)

    def test_the_started_sweep_has_the_lock_from_its_first_moment(self) -> None:
        """Nobody can take it between the decision to start and the child's first line."""
        real, started = subprocess.Popen, []

        def launch(args, **kwargs):
            request = json.loads(args[args.index("--request") + 1])
            code = "import sys; print('up', flush=True); sys.stdin.read()"
            started.append(real([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, pass_fds=kwargs["pass_fds"]))
            self.assertEqual(kwargs["pass_fds"], (request["lock_fd"],))
            return started[-1]

        state: dict = {}
        with mock.patch.object(scratch.subprocess, "Popen", side_effect=launch):
            scratch.maintain_worker_scratch(self.config, state)
            state["worker_scratch_cleanup"]["last_started_at"] = "2026-01-01T00:00:00Z"
            scratch.maintain_worker_scratch(self.config, state)
        self.assertEqual(len(started), 1)
        started[0].communicate(b"")
        self.assertEqual(state["worker_scratch_cleanup"]["last_started_at"], "2026-01-01T00:00:00Z")

    def test_a_failed_launch_is_tried_again_after_minutes_not_after_the_interval(self) -> None:
        state: dict = {}
        with mock.patch.object(scratch.subprocess, "Popen", side_effect=OSError("no fork")):
            scratch.maintain_worker_scratch(self.config, state)
        record = state["worker_scratch_cleanup"]
        self.assertNotIn("last_started_at", record)
        record["last_launch_failed_at"] = (datetime.now(UTC) - timedelta(minutes=6)).isoformat()
        with mock.patch.object(scratch.subprocess, "Popen") as popen:
            scratch.maintain_worker_scratch(self.config, state)
        self.assertEqual(popen.call_count, 1)
        self.assertNotIn("last_launch_failed_at", record)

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
            if sweep_self.removed >= 1:
                raise RuntimeError("git broke mid-sweep")
            return real_registered(sweep_self)

        argv = ["scratch_cleanup.py", "--request", json.dumps(request), "--apply"]
        with (
            mock.patch.dict(scratch.Sweep.__init__.__kwdefaults__, {"proc": self.iso_proc()}),
            mock.patch.object(scratch.Sweep, "_registered_worktrees", fail_after_first),
            mock.patch.object(scratch.os, "nice", lambda _inc: 0),
            mock.patch.object(sys, "argv", argv),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            rc = scratch.main()
        self.assertEqual(rc, 1)
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())
        # Errors are written to last-error-report.json without clobbering last-report.json.
        self.assertFalse((report_dir / "last-report.json").exists())
        last_report = json.loads((report_dir / "last-error-report.json").read_text(encoding="utf-8"))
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
            mock.patch.dict(scratch.Sweep.__init__.__kwdefaults__, {"proc": self.iso_proc()}),
            mock.patch.object(scratch, "_renameat2_noreplace", mock.Mock(side_effect=PermissionError("no"))),
            mock.patch.object(scratch.Sweep, "_registered_worktrees", fail_after_ten_errors),
            mock.patch.object(scratch.os, "nice", lambda _inc: 0),
            mock.patch.object(sys, "argv", argv),
            contextlib.redirect_stderr(stderr_buf),
        ):
            rc = scratch.main()
        self.assertEqual(rc, 1)
        # Error report goes to last-error-report.json so any prior last-report.json stays intact.
        self.assertFalse((report_dir / "last-report.json").exists())
        last_report = json.loads((report_dir / "last-error-report.json").read_text(encoding="utf-8"))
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
            names[idx] = path.name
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
        empty_proc = self.iso_proc()
        proc = subprocess.Popen(
            [
                sys.executable, "-c",
                f"import sys; sys.path.insert(0, {str(THIS_DIR)!r}); import scratch_cleanup as sc; "
                f"from pathlib import Path; sc.Sweep.__init__.__kwdefaults__['proc'] = Path({str(empty_proc)!r}); "
                f"sys.argv = ['scratch_cleanup.py', '--request', {json.dumps(request)!r}, '--apply']; "
                "raise SystemExit(sc.main())",
            ],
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
            if deleted_count >= 3:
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
        complete_logged = {row["name"] for row in rows if not row.get("partial")}
        partial_rows = [row for row in rows if row.get("partial")]
        self.assertTrue(complete_logged.issubset(deleted))
        self.assertLessEqual(len(partial_rows), 1)
        for row in partial_rows:
            self.assertEqual(row["stopped"], "terminated")
            entry_path = self.root / row["name"].removeprefix("tmp/")
            if entry_path.exists():
                self.assertEqual(row["files"], 1 - len(files_in(entry_path)))
        for row in rows:
            self.assertIs(row["applied"], True)
            self.assertIn("ts", row)
            self.assertGreater(row["bytes"], 0)


class V5RegressionTests(CheckoutCase):
    """Regressions closing the v11 and v12 rejection findings."""

    def setUp(self) -> None:
        super().setUp()
        self.truth()

    def test_post_park_cwd_on_file_and_directory_stops_with_zero_loss(self) -> None:
        """A real subprocess entering cwd after quarantine stops deletion with zero loss."""
        for kind in ("entry", "files"):
            with self.subTest(kind=kind):
                root = self.fill(self.tmp(f"pp-{kind}") if kind == "entry" else self.unpacked(f"pp-{kind}"))
                before = files_in(root)
                iso = self.iso_proc()
                pid_file = self.repo.parent / f"holder-{kind}.pid"
                inject = (
                    "real_ref = sc.Sweep._refusal\n"
                    "triggered = [False]\n"
                    "def hooked(self, *args, **kwargs):\n"
                    "    if not triggered[0] and self._release is not None and self._release.parked_now is not None:\n"
                    "        triggered[0] = True\n"
                    "        pi = self._release.parked_now\n"
                    "        q_item = pi.quarantine_dir / pi.parked\n"
                    "        sc.guest = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], cwd=str(q_item), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                    f"        Path({str(pid_file)!r}).write_text(str(sc.guest.pid))\n"
                    "        (self.proc / str(sc.guest.pid)).symlink_to(f'/proc/{sc.guest.pid}')\n"
                    "    return real_ref(self, *args, **kwargs)\n"
                    "sc.Sweep._refusal = hooked\n"
                )
                try:
                    self.assertEqual(self.cycle(inject, proc=iso), 0)
                    self.assertEqual(files_in(root), before)
                    report = json.loads((self.report_dir / "last-report.json").read_text(encoding="utf-8"))
                    self.assertGreaterEqual(report["kept"].get("in_use", 0), 1)
                finally:
                    if pid_file.exists():
                        with contextlib.suppress(OSError):
                            os.kill(int(pid_file.read_text(encoding="utf-8")), signal.SIGTERM)
                        pid_file.unlink(missing_ok=True)
                    subprocess.run(["rm", "-rf", str(root)], check=True)

    def test_real_postgres_binary_env_reference_keeps_checkout_without_leaking_secret(self) -> None:
        import shutil
        copy = self.unpacked("pg-real")
        pg_bin = self.repo.parent / "postgres"
        # Prefer system /usr/bin/python3 (which has a system libpython) so a copied
        # binary named `postgres` runs cleanly and /proc/<pid>/exe ends with /postgres.
        src_bin = Path("/usr/bin/python3") if Path("/usr/bin/python3").exists() else Path(os.path.realpath(sys.executable))
        shutil.copy2(os.path.realpath(src_bin), pg_bin)
        ready = self.repo.parent / "pg.ready"
        proc_env = {**os.environ, "ORCH_SCRATCH_DIR": str(self.run_dir), "SECRET_TOKEN": "pg-secret-do-not-leak"}
        pg = subprocess.Popen(
            [str(pg_bin), "-c", f"import sys, pathlib; pathlib.Path({str(ready)!r}).write_text('1'); sys.stdin.read()"],
            cwd=str(self.home), env=proc_env,
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            end = time.monotonic() + 10.0
            while not ready.exists() and time.monotonic() < end:
                if pg.poll() is not None:
                    self.fail(f"copied postgres helper exited early with rc={pg.returncode}")
                time.sleep(0.01)
            self.assertTrue(ready.exists(), "copied postgres helper did not signal ready")
            self.assertEqual(os.path.basename(os.readlink(f"/proc/{pg.pid}/exe")), "postgres")
            self.assertEqual(self.cycle(hours=999, proc=Path("/proc")), 0)
            self.assertEqual(len(files_in(copy)), len(self.FILES))
            kept_rows = [json.loads(line) for line in scratch.read_latest_publication(self.report_dir)[1].splitlines()]
            row = next(r for r in kept_rows if r["entry"] == f"run/{self.run_dir.name}")
            self.assertIn("environ", row.get("used_by", []))
            for artifact in self.report_dir.iterdir():
                if artifact.is_file():
                    self.assertNotIn(b"pg-secret-do-not-leak", artifact.read_bytes())
        finally:
            if pg.stdin:
                pg.stdin.close()
            pg.terminate()
            pg.wait(timeout=5)

    def test_argv_env_dotdot_relative_url_encoding_non_utf8_and_ambiguity(self) -> None:
        sibling = self.repo.parent / "sibling"
        sibling.mkdir()
        targets = {
            "dd": self.fill(self.tmp("target_dd")),
            "mid": self.fill(self.tmp("mid_a")),
            "final": self.fill(self.tmp("final_c")),
            "cross": self.fill(self.tmp("target_cr")),
            "url": self.fill(self.tmp("target url")),
            "dbl": self.fill(self.tmp("target_dbl")),
            "rel": self.fill(self.tmp("target_rel")),
            "amb1": self.fill(self.tmp("amb")),
            "amb2": self.fill(self.tmp("amb two")),
            "raw": self.fill(self.tmp("target_raw")),
        }
        cases = [
            (1, self.home, "environ", f"WORK={self.root}/ghost/../{targets['dd'].name}\0SECRET=env-leak-1\0".encode()),
            (2, self.home, "cmdline", f"tool\0{self.root}/{targets['mid'].name}/../b/../{targets['final'].name}\0".encode()),
            (3, self.home, "environ", f"WORK={sibling}/../scratch/{targets['cross'].name}\0SECRET=env-leak-2\0".encode()),
            (4, self.home, "environ", f"URL=file://{self.root}/a%20b/%2e%2e/{targets['url'].name.replace(' ', '%20')}\0".encode()),
            (5, self.home, "environ", f"URL=file://{self.root}/a%2520b/%252e%252e/{targets['dbl'].name}\0".encode()),
            (6, sibling, "environ", f"REL=../scratch/{targets['rel'].name}\0".encode()),
            (7, self.home, "cmdline", f"sh\0-c\0cat '{targets['amb2']}/README.md'\0".encode()),
            (8, self.home, "environ", f"WORK={targets['amb1']}\0".encode()),
            (9, self.home, "environ", b"BIN=\xff\xfe\0WORK=" + os.fsencode(str(targets["raw"])) + b"\0SECRET=env-leak-9\0"),
        ]
        for pid, cwd, source, payload in cases:
            pdir = self.proc / str(pid)
            (pdir / "fd").mkdir(parents=True)
            (pdir / "cwd").symlink_to(cwd)
            (pdir / "exe").symlink_to(sys.executable)
            (pdir / source).write_bytes(payload)
        self.assertEqual(self.cycle(hours=999), 0)
        for label, path in targets.items():
            with self.subTest(target=label):
                self.assertEqual(len(files_in(path)), len(self.FILES), label)
        for artifact in self.report_dir.iterdir():
            if artifact.is_file():
                data = artifact.read_bytes()
                for secret in (b"env-leak-1", b"env-leak-2", b"env-leak-9"):
                    self.assertNotIn(secret, data)

    def test_listing_budget_never_refreshes_unvisited_and_rotates_fairly(self) -> None:
        names = ["u-1-huge", "u-2-small", "u-3-small", "u-4-small"]
        for name in names:
            self.fill(self.root / name)
        inject = (
            "import time\n"
            "sc.LISTING_SECONDS = 0.05\n"
            "sc.LISTING_ITEM_SECONDS = 0.05\n"
            "real_measure = sc.Sweep._measure\n"
            "def slow_measure(self, entry, end, cursor=None):\n"
            "    if entry.name == 'tmp/u-1-huge':\n"
            "        time.sleep(0.08)\n"
            "        return None, True, cursor\n"
            "    return real_measure(self, entry, end, cursor)\n"
            "sc.Sweep._measure = slow_measure\n"
        )
        # Round 1: u-1-huge consumes the listing budget; u-2/u-3/u-4 are unvisited and must NOT get timestamps.
        self.assertEqual(self.cycle(inject, hours=999), 0)
        prog1 = json.loads((self.report_dir / "progress.json").read_text(encoding="utf-8"))
        measured1 = prog1.get("measured", {})
        for name in names[1:]:
            self.assertNotIn(str(self.root / name), measured1, name)
        kept1 = [json.loads(line) for line in scratch.read_latest_publication(self.report_dir)[1].splitlines()]
        for name in names[1:]:
            row = next(r for r in kept1 if r["path"] == f"tmp/{name}")
            self.assertIsNone(row["files"])
            self.assertIsNone(row["bytes"])
            self.assertTrue(row["unvisited"])
        report1 = json.loads((self.report_dir / "last-report.json").read_text(encoding="utf-8"))
        self.assertEqual(report1["kept_list"]["unvisited"], sum(bool(r.get("unvisited")) for r in kept1))
        # Round 2 immediately after: u-1-huge rotated behind unvisited items, so u-2/u-3/u-4 are all measured!
        self.assertEqual(self.cycle(inject, hours=999), 0)
        kept2 = [json.loads(line) for line in scratch.read_latest_publication(self.report_dir)[1].splitlines()]
        for name in names[1:]:
            row = next(r for r in kept2 if r["path"] == f"tmp/{name}")
            self.assertEqual(row["files"], len(self.FILES), name)
            self.assertFalse(row.get("unvisited"))

    def test_write_kept_list_flag_is_strictly_read_only(self) -> None:
        self.fill(self.root / "who-knows")
        copy = self.unpacked("keep-me")
        # Include an eligible empty directory so a dry-run simulation exercises _book -> _append_log.
        empty_run = self.runs / "claude-empty"
        empty_run.mkdir(parents=True)
        self.receipt("claude-empty")
        self.truth()
        env = {
            **os.environ,
            "HOME": str(self.home),
            "ORCH_STATUS_ROOT": str(self.repo),
        }
        request = {
            "settings": scratch.worker_scratch_cleanup_settings(self.config),
            "repo_root": str(self.repo),
            "run_scratch_root": str(self.runs),
            "state_file": str(self.repo / ".orchestrator/state.json"),
            "status_file": str(self.repo / "ai-status.json"),
            "report_dir": str(self.report_dir),
        }
        proc = subprocess.run(
            [sys.executable, str(THIS_DIR / "scratch_cleanup.py"), "--request", json.dumps(request), "--write-kept-list"],
            env=env, capture_output=True, text=True, check=True, timeout=60,
        )
        summary_path = self.report_dir / "last-manual-summary.json"
        self.assertTrue(summary_path.is_file())
        self.assertFalse((self.report_dir / "last-kept.jsonl").exists())
        self.assertFalse((self.report_dir / "last-manual-kept.jsonl").exists())
        self.assertFalse((self.report_dir / "last-report.json").exists())
        self.assertFalse((self.report_dir / "progress.json").exists())
        self.assertFalse((self.report_dir / "sweep.lock").exists())
        self.assertEqual(list(self.report_dir.glob("[0-9]*.jsonl")), [])
        self.assertTrue(copy.exists())
        self.assertTrue(empty_run.exists())
        report = json.loads(proc.stdout.splitlines()[-1])
        self.assertFalse(report["applied"])
        manual_ptr, raw = scratch.read_latest_publication(self.report_dir, manual=True)
        kept_path = self.report_dir / manual_ptr["kept_list"]["path"]
        self.assertEqual(kept_path.stat().st_mode & 0o777, 0o644)
        self.assertEqual(report["kept_list"]["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(report["kept_list"]["items"], len(raw.splitlines()))
        self.assertEqual(manual_ptr["run_id"], report["run_id"])
        self.assertEqual(
            json.loads((self.report_dir / report["summary_path"]).read_text(encoding="utf-8"))["kept_list"]["sha256"],
            hashlib.sha256(raw).hexdigest(),
        )

    def test_sigkill_during_parked_dir_restores_directory(self) -> None:
        root = self.unpacked("kill-dir")
        before = files_in(root)
        inject = (
            "real_ref = sc.Sweep._refusal\n"
            "def hooked_ref(self, *args, **kwargs):\n"
            "    if self._release is not None and self._release.parked_now is not None:\n"
            "        os.kill(os.getpid(), signal.SIGKILL)\n"
            "    return real_ref(self, *args, **kwargs)\n"
            "sc.Sweep._refusal = hooked_ref\n"
        )
        self.assertEqual(self.cycle(inject), -signal.SIGKILL)
        self.assertTrue((self.report_dir / "release-pending.json").exists())
        # Recovery restores the quarantined directory cleanly and clears pending without false reclaimed credit.
        self.assertEqual(self.cycle(), 0)
        self.assertFalse((self.report_dir / "release-pending.json").exists())
        self.assertEqual(list((self.report_dir / ".quarantine").rglob("*")) if (self.report_dir / ".quarantine").exists() else [], [])
        # On the second sweep, after recovery put root back, it was cleanly released as a whole unit.
        self.assertEqual(sum(row["files"] for row in self.rows() if row["name"] == f"run/{self.run_dir.name}/kill-dir"), len(before))

class V6RegressionTests(CheckoutCase):
    """Regressions closing the v16 and v17 rejection findings."""

    def setUp(self) -> None:
        super().setUp()
        self.truth()

    def test_post_park_file_symlink_and_dir_swap_never_deletes_foreign_item(self) -> None:
        for mode in ("file", "symlink", "dir"):
            with self.subTest(mode=mode):
                root = self.unpacked(f"swap-{mode}")
                if mode == "symlink":
                    target = root / "src" / "app.py"
                    target.unlink()
                    target.symlink_to("../README.md")
                    # Publish the symlink target so the symlink itself is proven.
                    repo_sym = self.repo / "src" / "app.py"
                    repo_sym.unlink()
                    repo_sym.symlink_to("../README.md")
                    self.publish()
                foreign = self.repo.parent / f"foreign-{mode}"
                if mode == "dir":
                    foreign.mkdir()
                elif mode == "symlink":
                    foreign.symlink_to("/nonexistent-foreign-target")
                else:
                    foreign.write_text("FOREIGN UNPROVEN\n", encoding="utf-8")
                foreign_ino = foreign.lstat().st_ino
                inject = (
                    f"foreign = Path({str(foreign)!r})\n"
                    f"saved = Path({str(self.repo.parent / f'real-parked-{mode}')!r})\n"
                    "swapped = [False]\n"
                    "real_ref = sc.Sweep._refusal\n"
                    "def hooked_ref(self, *args, **kwargs):\n"
                    "    if not swapped[0] and self._release is not None and self._release.parked_now is not None:\n"
                    "        pi = self._release.parked_now\n"
                    f"        is_target = pi.is_dir if {mode == 'dir'!r} else (not pi.is_dir)\n"
                    "        if is_target:\n"
                    "            p = pi.target.parent / pi.parked\n"
                    f"            if ({mode == 'symlink'!r} and p.is_symlink()) or ({mode == 'file'!r} and p.is_file() and not p.is_symlink()) or ({mode == 'dir'!r} and p.is_dir()):\n"
                    "                swapped[0] = True\n"
                    "                p.rename(saved)\n"
                    "                foreign.rename(p)\n"
                    "    return real_ref(self, *args, **kwargs)\n"
                    "sc.Sweep._refusal = hooked_ref\n"
                )
                self.assertEqual(self.cycle(inject, hours=999), 0)
                all_inodes = {p.lstat().st_ino for p in self.repo.parent.rglob("*")}
                self.assertIn(foreign_ino, all_inodes)
                if mode == "symlink":
                    repo_sym = self.repo / "src" / "app.py"
                    repo_sym.unlink()
                    repo_sym.write_text(self.FILES["src/app.py"], encoding="utf-8")
                    self.publish()

    def test_post_park_parent_swap_stops_without_touching_foreign_dir(self) -> None:
        root = self.unpacked("parent-swap")
        decoy = self.repo.parent / "decoy-parent"
        decoy.mkdir()
        (decoy / "decoy.txt").write_text("keep decoy\n", encoding="utf-8")
        inject = (
            f"root = Path({str(root)!r})\n"
            f"decoy = Path({str(decoy)!r})\n"
            "swapped = [False]\n"
            "real_ref = sc.Sweep._refusal\n"
            "def hooked_ref(self, *args, **kwargs):\n"
            "    if not swapped[0] and self._release is not None and self._release.parked_now is not None:\n"
            "        swapped[0] = True\n"
            "        decoy.rename(root)\n"
            "        return 'in_use'\n"
            "    return real_ref(self, *args, **kwargs)\n"
            "sc.Sweep._refusal = hooked_ref\n"
        )
        self.assertEqual(self.cycle(inject, hours=999), 0)
        # Foreign decoy at original path must remain untouched, and pending must stay for recovery.
        self.assertEqual((root / "decoy.txt").read_text(encoding="utf-8"), "keep decoy\n")
        self.assertTrue((self.report_dir / "release-pending.json").exists())

    def test_occupancy_general_alias_retargeted_and_slashless_relative(self) -> None:
        e1 = self.fill(self.tmp("alias-t1"))
        e2 = self.fill(self.tmp("alias-t2"))
        rel_entry = self.fill(self.tmp("rel-entry"))
        alias = self.home / "plain-alias"
        alias.symlink_to(e1)
        p1 = self.proc / "201"
        (p1 / "fd").mkdir(parents=True)
        (p1 / "cwd").symlink_to(self.home)
        (p1 / "exe").symlink_to(sys.executable)
        (p1 / "cmdline").write_bytes(b"tool\0" + os.fsencode(str(alias)) + b"\0")
        p2 = self.proc / "202"
        (p2 / "fd").mkdir(parents=True)
        (p2 / "cwd").symlink_to(self.root)
        (p2 / "exe").symlink_to(sys.executable)
        (p2 / "cmdline").write_bytes(b"tool\0" + os.fsencode(rel_entry.name) + b"\0")
        p3 = self.proc / "203"
        (p3 / "fd").mkdir(parents=True)
        (p3 / "cwd").symlink_to(self.home)
        (p3 / "exe").symlink_to(sys.executable)
        env_entry = self.fill(self.tmp("env-rel"))
        (p3 / "cwd").unlink()
        (p3 / "cwd").symlink_to(self.root)
        (p3 / "environ").write_bytes(b"TARGET=" + os.fsencode(env_entry.name) + b"\0SECRET=never-print-me\0")
        sw = self.make(hours=999)
        sw._entries()
        first = sw.busy(refresh=True)
        self.assertIn(f"tmp/{e1.name}", first)
        self.assertIn(f"tmp/{rel_entry.name}", first)
        self.assertIn(f"tmp/{env_entry.name}", first)
        # Retarget alias across scans on the same Sweep instance.
        alias.unlink()
        alias.symlink_to(e2)
        second = sw.busy(refresh=True)
        self.assertIn(f"tmp/{e2.name}", second)
        self.assertNotIn(f"tmp/{e1.name}", second)
        self.assertEqual(self.cycle(hours=999), 0)
        self.assertEqual(len(files_in(e2)), len(self.FILES))
        self.assertEqual(len(files_in(rel_entry)), len(self.FILES))
        self.assertEqual(len(files_in(env_entry)), len(self.FILES))
        for artifact in self.report_dir.iterdir():
            if artifact.is_file():
                self.assertNotIn(b"never-print-me", artifact.read_bytes())

    def test_occupancy_unreadable_sources_fail_closed_without_leaking_secrets(self) -> None:
        for source in ("environ", "fd", "cmdline"):
            with self.subTest(source=source):
                copy = self.unpacked(f"unred-{source}")
                pdir = self.proc / "301"
                if pdir.exists():
                    for item in pdir.rglob("*"):
                        with contextlib.suppress(OSError):
                            os.chmod(item, 0o700)
                    subprocess.run(["rm", "-rf", str(pdir)], check=True)
                (pdir / "fd").mkdir(parents=True)
                (pdir / "cwd").symlink_to(self.home)
                (pdir / "exe").symlink_to(sys.executable)
                (pdir / "cmdline").write_bytes(b"tool\0secret-arg-do-not-leak\0")
                (pdir / "environ").write_bytes(b"TOKEN=secret-env-do-not-leak\0")
                target = pdir / source
                os.chmod(target, 0o000)
                try:
                    self.assertEqual(self.cycle(hours=999), 0)
                    self.assertEqual(len(files_in(copy)), len(self.FILES))
                    report = json.loads((self.report_dir / "last-report.json").read_text(encoding="utf-8"))
                    self.assertGreaterEqual(report["kept"].get("occupancy_unknown", 0), 1)
                    raw_report = json.dumps(report)
                    self.assertNotIn("secret-arg-do-not-leak", raw_report)
                    self.assertNotIn("secret-env-do-not-leak", raw_report)
                finally:
                    os.chmod(target, 0o700 if source == "fd" else 0o600)
                    subprocess.run(["rm", "-rf", str(pdir)], check=True)

    def test_recovery_nested_empty_dir_kill_books_audit_and_incomplete_preserves_pending(self) -> None:
        # (a) Nested empty dir removed before SIGKILL with root intact & 0 files missing.
        copy = self.unpacked("nested-dir-kill")
        empty_sub = copy / "empty_sub"
        empty_sub.mkdir()
        root_info = copy.lstat()
        parent_info = copy.parent.lstat()
        sub_info = empty_sub.lstat()
        empty_sub.rmdir()
        self.report_dir.mkdir(parents=True, exist_ok=True)
        pending = self.report_dir / "release-pending.json"
        pending.write_text(json.dumps({
            "id": "nested-kill-v6", "name": "run/claude-1/nested-dir-kill", "checkout": "files",
            "root": str(copy),
            "root_identity": [root_info.st_dev, root_info.st_ino],
            "root_parent_identity": [parent_info.st_dev, parent_info.st_ino],
            "kept_files": 0,
            "evidence": {"run": "claude-1", "task": "T-1", "task_status": "done"},
            "files": [["README.md", 4096, (copy / "README.md").lstat().st_dev, (copy / "README.md").lstat().st_ino]],
            "dirs": [["empty_sub", sub_info.st_dev, sub_info.st_ino], ["", root_info.st_dev, root_info.st_ino]],
        }), encoding="utf-8")
        self.assertEqual(self.cycle(hours=0), 0)
        # Legacy v1 pending lacks quarantine identity: must fail closed, preserve pending, and book 0 unknown bytes.
        self.assertTrue(pending.exists())
        rows = [r for r in self.rows() if r["id"] == "nested-kill-v6"]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["dirs"], rows[0]["files"], rows[0]["bytes"], rows[0]["reclaimed_unknown"]), (0, 0, 0, True))

        # (b) Incomplete recovery (destination recreated) leaves parked file untouched and preserves pending.
        copy2 = self.unpacked("incomplete-rec")
        r2_info = copy2.lstat()
        p2_info = copy2.parent.lstat()
        readme = copy2 / "README.md"
        readme_info = readme.lstat()
        parked = copy2 / scratch._parked_name("incomplete-v6", 0)
        readme.rename(parked)
        readme.write_text("RECREATED FILE\n", encoding="utf-8")
        pending.write_text(json.dumps({
            "id": "incomplete-v6", "name": "run/claude-1/incomplete-rec", "checkout": "files",
            "root": str(copy2),
            "root_identity": [r2_info.st_dev, r2_info.st_ino],
            "root_parent_identity": [p2_info.st_dev, p2_info.st_ino],
            "kept_files": 0,
            "evidence": {"run": "claude-1", "task": "T-1", "task_status": "done"},
            "files": [["README.md", 4096, readme_info.st_dev, readme_info.st_ino]],
            "dirs": [["", r2_info.st_dev, r2_info.st_ino]],
        }), encoding="utf-8")
        self.assertEqual(self.cycle(hours=0), 0)
        self.assertTrue(pending.exists())
        self.assertTrue(parked.exists())
        self.assertEqual(readme.read_text(encoding="utf-8"), "RECREATED FILE\n")

    def test_git_replace_and_grafts_cannot_fake_published_objects(self) -> None:
        c1 = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True, env=GIT_ENV,
        ).stdout.strip()
        (self.repo / "local_only.txt").write_text("UNPUSHED SECRET\n", encoding="utf-8")
        git(self.repo, "add", "local_only.txt")
        git(self.repo, "commit", "-q", "-m", "unpushed")
        c2 = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True, env=GIT_ENV,
        ).stdout.strip()
        pub_blob = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", f"{c1}:README.md"],
            check=True, capture_output=True, text=True, env=GIT_ENV,
        ).stdout.strip()
        unpub_blob = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", f"{c2}:local_only.txt"],
            check=True, capture_output=True, text=True, env=GIT_ENV,
        ).stdout.strip()
        for label, setup, teardown in (
            ("replace-commit", lambda: git(self.repo, "replace", c1, c2), lambda: git(self.repo, "replace", "-d", c1)),
            ("replace-blob", lambda: git(self.repo, "replace", pub_blob, unpub_blob), lambda: git(self.repo, "replace", "-d", pub_blob)),
            ("graft", lambda: (self.repo / ".git/info/grafts").write_text(f"{c1} {c2}\n"), lambda: (self.repo / ".git/info/grafts").unlink(missing_ok=True)),
        ):
            with self.subTest(label=label):
                setup()
                try:
                    copy = self.unpacked(f"hist-{label}")
                    (copy / "local_only.txt").write_text("UNPUSHED SECRET\n", encoding="utf-8")
                    self.assertEqual(self.cycle(hours=999), 0)
                    self.assertTrue((copy / "local_only.txt").exists())
                finally:
                    teardown()

    def test_archive_corrections_and_strict_schema_validation(self) -> None:
        # (a) Valid correction invalidating archived done -> blocked.
        arch_tasks = self.repo / "ai-task-archive" / "tasks"
        arch_corr = self.repo / "ai-task-archive" / "corrections"
        arch_tasks.mkdir(parents=True, exist_ok=True)
        arch_corr.mkdir(parents=True, exist_ok=True)
        snap_bytes = json.dumps({
            "version": 1, "task_id": "T-ARCH", "terminal_status": "done",
            "task": {"id": "T-ARCH", "status": "done"},
        }).encode("utf-8")
        (arch_tasks / "T-ARCH.json").write_bytes(snap_bytes)
        (arch_corr / "T-ARCH.json").write_text(json.dumps({
            "schema_version": 1, "type": scratch.task_archive.CORRECTION_TYPE_INVALIDATION,
            "task_id": "T-ARCH", "actor": "Codex", "coordination_task_id": "C-1",
            "reason": "reopened", "evidence_ref": "ev://1",
            "invalidated_at": "2027-01-01T00:00:00Z",
            "snapshot_sha256": hashlib.sha256(snap_bytes).hexdigest(),
        }), encoding="utf-8")
        self.receipt("claude-arch", task="T-ARCH")
        arch_copy = self.fill(self.runs / "claude-arch" / "base")
        self.truth(tasks={})
        self.assertEqual(self.cycle(hours=999), 0)
        self.assertEqual(len(files_in(arch_copy)), len(self.FILES))
        # (b) Corrupt correction file still fails closed.
        (arch_corr / "T-ARCH.json").write_text("{corrupt", encoding="utf-8")
        self.assertEqual(self.cycle(hours=999), 0)
        self.assertEqual(len(files_in(arch_copy)), len(self.FILES))
        # (c) Invalid live/runtime schemas fail closed as state_unknown.
        for bad_state, bad_board in (
            ({"workers": None}, {"tasks": []}),
            ({"workers": []}, {"tasks": []}),
            ({}, {"tasks": []}),
            ({"workers": {}}, {"tasks": None}),
            ({"workers": {}}, {"tasks": {}}),
            ({"workers": {}}, {}),
        ):
            with self.subTest(state=bad_state, board=bad_board):
                (self.repo / ".orchestrator/state.json").write_text(json.dumps(bad_state), encoding="utf-8")
                (self.repo / "ai-status.json").write_text(json.dumps(bad_board), encoding="utf-8")
                sw = self.make(hours=999)
                self.assertFalse(sw._refresh_truth())

    def test_listing_fairness_all_reasons_cursor_resume_and_unreadable_null(self) -> None:
        # Settled reason item gets measured when budget remains.
        excl = self.fill(self.root / "claude-4242")
        locked_entry = self.fill(self.root / "locked-entry")
        locked_dir = locked_entry / "secret-dir"
        locked_dir.mkdir()
        (locked_dir / "x.txt").write_text("x\n", encoding="utf-8")
        os.chmod(locked_dir, 0o000)
        try:
            self.assertEqual(self.cycle(hours=999), 0)
            rows = [json.loads(line) for line in scratch.read_latest_publication(self.report_dir)[1].splitlines()]
            excl_row = next(r for r in rows if r["path"] == f"tmp/{excl.name}")
            self.assertEqual(excl_row["files"], len(self.FILES))
            locked_row = next(r for r in rows if r["path"] == f"tmp/{locked_entry.name}/secret-dir")
            self.assertIsNone(locked_row["files"])
            self.assertIsNone(locked_row["bytes"])
            self.assertTrue(locked_row["unreadable"])
        finally:
            os.chmod(locked_dir, 0o700)

        # Resumable cursor completes a multi-step item across short-budget rounds.
        big = self.fill(self.root / "resume-me")
        (big / "extra").mkdir()
        for i in range(6):
            (big / "extra" / f"f{i}.txt").write_text(f"data-{i}\n", encoding="utf-8")
        big_st = big.lstat()
        inject_cursor = (
            "real_m = sc.Sweep._measure\n"
            "def wrapped(self, entry, end, cursor=None):\n"
            "    if entry.name == 'tmp/resume-me' and cursor is None:\n"
            "        r_sig = sorted([['' if p == entry.path else str(p)[len(str(entry.path)) + 1:], r] for p, r in entry.reasons.items()])\n"
            f"        root_id = [{big_st.st_dev}, {big_st.st_ino}, {big_st.st_mode}]\n"
            f"        root_sig = {list(scratch._signature(big_st))!r}\n"
            "        return None, True, {\n"
            "            'reasons_sig': r_sig, 'root_dev': root_id[0], 'root_identity': root_id, 'root_sig': root_sig,\n"
            "            'dir_sigs': {'': root_sig}, 'file_sigs': {}, 'cacheable': True, 'cursor_resumable': True, 'sigs_complete': True,\n"
            "            'pending': [['extra', '', None]],\n"
            f"            'totals': {{'': {{'files': {len(self.FILES)}, 'apparent_bytes': 0, 'allocated_bytes': 0, 'hardlink_duplicates': 0, 'hardlink_duplicate_bytes': 0, 'submounts_excluded': 0, 'unreadable': False, 'submount_excluded': False, 'multi_links': []}}}},\n"
            "            'seen_inodes': [], 'repositories': {}, 'repo_results': {}, 'repo_progress': {}, 'extra_reasons': [],\n"
            "        }\n"
            "    return real_m(self, entry, end, cursor)\n"
            "sc.Sweep._measure = wrapped\n"
        )
        (self.report_dir / "progress.json").unlink(missing_ok=True)
        self.assertEqual(self.cycle(inject_cursor, hours=999), 0)
        rows1 = [json.loads(line) for line in scratch.read_latest_publication(self.report_dir)[1].splitlines()]
        r1 = next(r for r in rows1 if r["path"] == "tmp/resume-me")
        self.assertIsNone(r1["files"])
        self.assertTrue(r1.get("partial_scan"))
        self.assertEqual(self.cycle(inject_cursor, hours=999), 0)
        rows2 = [json.loads(line) for line in scratch.read_latest_publication(self.report_dir)[1].splitlines()]
        r2 = next(r for r in rows2 if r["path"] == "tmp/resume-me")
        self.assertEqual(r2["files"], len(self.FILES) + 6)
        self.assertFalse(r2.get("partial_scan"))

    def test_listing_git_obeys_remaining_budget(self) -> None:
        clone = self.root / "slow-clone"
        git(self.repo, "clone", "-q", str(self.repo), str(clone))
        sw = self.make(apply=False, listing_seconds=0.1)
        sw.apply = False
        real_git = sw._git

        def slow_git(*args, timeout=120.0, deadline=None):
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise subprocess.TimeoutExpired(["git", *args], 0.0)
            return subprocess.CompletedProcess(["git", *args], 0, "", "") if "status" in args else real_git(*args, timeout=timeout, deadline=deadline)

        sw._git = slow_git
        res = sw._git_state(clone, deadline=time.monotonic() - 0.1)
        self.assertEqual(res, {"unknown": "no time"})

    def test_listing_apparent_vs_allocated_hardlinks_and_submounts(self) -> None:
        holder = self.root / "sizes-case"
        holder.mkdir()
        sparse = holder / "sparse.bin"
        with sparse.open("wb") as handle:
            handle.seek(1024 * 1024)
            handle.write(b"1")
        hard_a = holder / "a.txt"
        hard_a.write_bytes(b"Z" * 8192)
        hard_b = holder / "b.txt"
        os.link(hard_a, hard_b)
        sub = holder / "submount"
        sub.mkdir()
        (sub / "inside.txt").write_bytes(b"NEVER DESCEND\n")
        sw = self.make(apply=False)
        sw.apply = False
        with mock.patch.object(scratch._MOUNTS, "points", return_value=["/", str(sub)]):
            sw.run()
        rows = sw.listing
        parent_row = next(r for r in rows if r["path"] == "tmp/sizes-case")
        sub_row = next(r for r in rows if r["path"] == "tmp/sizes-case/submount")
        self.assertGreater(parent_row["apparent_bytes"], parent_row["allocated_bytes"])
        self.assertEqual(parent_row["hardlink_duplicates"], 1)
        self.assertGreater(parent_row["hardlink_duplicate_bytes"], 0)
        self.assertEqual(parent_row["submounts_excluded"], 1)
        self.assertIsNone(sub_row["files"])
        self.assertTrue(sub_row["submount_excluded"])

    def test_concurrent_write_kept_list_publishes_consistent_jsonl(self) -> None:
        for i in range(10):
            self.fill(self.root / f"item-{i}")
        request = {
            "settings": scratch.worker_scratch_cleanup_settings(self.config),
            "repo_root": str(self.repo),
            "run_scratch_root": str(self.runs),
            "state_file": str(self.repo / ".orchestrator/state.json"),
            "status_file": str(self.repo / "ai-status.json"),
            "report_dir": str(self.report_dir),
        }
        env = {**os.environ, "HOME": str(self.home), "ORCH_STATUS_ROOT": str(self.repo)}
        cmd = [sys.executable, str(THIS_DIR / "scratch_cleanup.py"), "--request", json.dumps(request), "--write-kept-list"]
        p1 = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p2 = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out1, _ = p1.communicate(timeout=60)
        out2, _ = p2.communicate(timeout=60)
        self.assertEqual((p1.returncode, p2.returncode), (0, 0))
        out1_json = json.loads(out1.splitlines()[-1])
        out2_json = json.loads(out2.splitlines()[-1])
        self.assertNotEqual(out1_json["run_id"], out2_json["run_id"])
        for rep in (out1_json, out2_json):
            kept_bytes = (self.report_dir / rep["kept_list"]["path"]).read_bytes()
            summary = json.loads((self.report_dir / rep["summary_path"]).read_text(encoding="utf-8"))
            self.assertEqual(hashlib.sha256(kept_bytes).hexdigest(), rep["kept_list"]["sha256"])
            self.assertEqual(summary["kept_list"]["sha256"], rep["kept_list"]["sha256"])
        manual_summary, raw = scratch.read_latest_publication(self.report_dir, manual=True)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), manual_summary["kept_list"]["sha256"])
        self.assertIn(hashlib.sha256(raw).hexdigest(), {out1_json["kept_list"]["sha256"], out2_json["kept_list"]["sha256"]})
        for line in raw.splitlines():
            json.loads(line)

    def test_report_write_failure_exits_nonzero(self) -> None:
        self.fill(self.root / "item-fail")
        self.report_dir.mkdir(parents=True, exist_ok=True)
        (self.report_dir / "last-manual-summary.json").mkdir()
        request = {
            "settings": scratch.worker_scratch_cleanup_settings(self.config),
            "repo_root": str(self.repo),
            "run_scratch_root": str(self.runs),
            "state_file": str(self.repo / ".orchestrator/state.json"),
            "status_file": str(self.repo / "ai-status.json"),
            "report_dir": str(self.report_dir),
        }
        env = {**os.environ, "HOME": str(self.home), "ORCH_STATUS_ROOT": str(self.repo)}
        proc = subprocess.run(
            [sys.executable, str(THIS_DIR / "scratch_cleanup.py"), "--request", json.dumps(request), "--write-kept-list"],
            env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 1)
        rep = json.loads(proc.stderr.splitlines()[-1])
        self.assertTrue(rep.get("write_failed"))
        self.assertFalse(rep["kept_list"]["written"])


class V7RegressionTests(CheckoutCase):
    """Comprehensive v21 regressions covering all six PR #2322 rejection categories."""

    def setUp(self) -> None:
        super().setUp()
        self.truth()

    def test_normal_sweep_restore_failure_preserves_pending_and_resumes_next_round(self) -> None:
        """Foreign file or empty dir recreated at original name via Barrier(2) blocks restore and preserves pending."""
        for foreign_kind in ("file", "empty_dir"):
            with self.subTest(foreign_kind=foreign_kind):
                root = self.unpacked(f"rf-{foreign_kind}")
                before = files_in(root)
                enter_barrier = threading.Barrier(2, timeout=5.0)
                done_barrier = threading.Barrier(2, timeout=5.0)
                thread_errors: list[BaseException] = []
                triggered = [False]
                real_ref = scratch.Sweep._refusal

                def intruder(
                    root=root,
                    foreign_kind=foreign_kind,
                    enter_barrier=enter_barrier,
                    done_barrier=done_barrier,
                    thread_errors=thread_errors,
                ) -> None:
                    try:
                        enter_barrier.wait()
                        if foreign_kind == "file":
                            root.write_text("FOREIGN FILE\n", encoding="utf-8")
                        else:
                            root.mkdir()
                    except BaseException as exc:
                        thread_errors.append(exc)
                    finally:
                        with contextlib.suppress(threading.BrokenBarrierError):
                            done_barrier.wait()

                worker = threading.Thread(target=intruder, daemon=True)

                def hook_ref(
                    sw_self,
                    *args,
                    triggered=triggered,
                    enter_barrier=enter_barrier,
                    done_barrier=done_barrier,
                    real_ref=real_ref,
                    worker=worker,
                    **kwargs,
                ):
                    if not triggered[0] and sw_self._release is not None and sw_self._release.parked_now is not None:
                        triggered[0] = True
                        worker.start()  # Introduce concurrency only at the recovery boundary.
                        enter_barrier.wait()
                        done_barrier.wait()
                        return "in_use"
                    return real_ref(sw_self, *args, **kwargs)

                self.offset = 999 * 3600.0
                sw = self.make(hours=999)
                sw.report_dir = self.report_dir
                try:
                    with mock.patch.object(scratch.Sweep, "_refusal", hook_ref):
                        report = sw.run()
                finally:
                    if worker.ident is not None:
                        worker.join(timeout=5.0)
                self.assertEqual(thread_errors, [])
                self.assertTrue(triggered[0])
                self.assertEqual(len(report["errors"]), 1, report["errors"])
                self.assertIn("File exists", report["errors"][0])
                pending = self.report_dir / "release-pending.json"
                self.assertTrue(pending.exists())
                pend_data = json.loads(pending.read_text(encoding="utf-8"))
                self.assertEqual(pend_data["stage"], "restore_failed")
                self.assertTrue(pend_data["restore_failed"])
                q_item = Path(pend_data["quarantine_dir"]) / pend_data["quarantine_name"]
                self.assertTrue(q_item.exists())
                self.assertEqual(files_in(q_item), before)
                self.assertEqual((report["bytes"], report["removed"], report["copies"]), (0, 0, 0))
                if foreign_kind == "file":
                    self.assertEqual(root.read_text(encoding="utf-8"), "FOREIGN FILE\n")
                    root.unlink()
                else:
                    self.assertTrue(root.is_dir() and not list(root.iterdir()))
                    root.rmdir()

                # Next round restores cleanly from quarantine and clears pending without crediting false bytes.
                sw_next = self.make(hours=999)
                sw_next.report_dir = self.report_dir
                sw_next.recover_release()
                self.assertFalse(pending.exists())
                self.assertEqual(files_in(root), before)
                self.assertEqual([r for r in self.rows() if r["name"].endswith(f"rf-{foreign_kind}")], [])
                subprocess.run(["rm", "-rf", str(root)], check=True)

    def test_final_change_barriers_before_quarantine_and_before_restore(self) -> None:
        """Concurrent Barrier(2) swaps right before quarantine/restore leave foreign items untouched."""
        # (a) Swap root right before quarantine renameat2 via a real concurrent thread + Barrier(2).
        root = self.unpacked("barrier-q")
        saved = self.repo.parent / "barrier-q-saved"
        real_r2 = scratch._renameat2_noreplace
        enter_q = threading.Barrier(2, timeout=5.0)
        done_q = threading.Barrier(2, timeout=5.0)
        q_errors: list[BaseException] = []
        swapped = [False]

        def q_swapper() -> None:
            try:
                enter_q.wait()
                root.rename(saved)
                root.mkdir()
                (root / "foreign.txt").write_text("KEEP ME\n", encoding="utf-8")
            except BaseException as exc:
                q_errors.append(exc)
            finally:
                with contextlib.suppress(threading.BrokenBarrierError):
                    done_q.wait()

        def swap_before_quarantine(src_fd, src, dst_fd, dst):
            if not swapped[0] and src == root.name:
                swapped[0] = True
                t_q.start()  # No concurrent writer exists until this boundary.
                enter_q.wait()
                done_q.wait()
            return real_r2(src_fd, src, dst_fd, dst)

        t_q = threading.Thread(target=q_swapper, daemon=True)
        try:
            with mock.patch.object(scratch, "_renameat2_noreplace", swap_before_quarantine):
                report = self.release(hours=999)
        finally:
            if t_q.ident is not None:
                t_q.join(timeout=5.0)
        self.assertEqual(q_errors, [])
        self.assertTrue(swapped[0])
        self.assertEqual((root / "foreign.txt").read_text(encoding="utf-8"), "KEEP ME\n")
        self.assertEqual(len(files_in(saved)), len(self.FILES))
        self.assertEqual((report["copies"], report["removed"], report["bytes"]), (0, 0, 0))

        # (b) Create empty dir right before atomic restore renameat2 via Barrier(2).
        parent = self.tmp("barrier-r-parent")
        parent.mkdir()
        orig = parent / "slot"
        orig.mkdir()
        parked = parent / "parked-slot"
        parked_id = (orig.lstat().st_dev, orig.lstat().st_ino)
        orig.rename(parked)
        sw = self.make(hours=999)
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        enter_r = threading.Barrier(2, timeout=5.0)
        done_r = threading.Barrier(2, timeout=5.0)
        r_errors: list[BaseException] = []
        created_ino: list[int] = []

        def r_creator() -> None:
            try:
                enter_r.wait()
                os.mkdir("slot", dir_fd=fd)
                created_ino.append(os.stat("slot", dir_fd=fd, follow_symlinks=False).st_ino)
            except BaseException as exc:
                r_errors.append(exc)
            finally:
                with contextlib.suppress(threading.BrokenBarrierError):
                    done_r.wait()

        t_r = threading.Thread(target=r_creator, daemon=True)
        t_r.start()
        try:
            def race_restore(src_fd, src, dst_fd, dst):
                enter_r.wait()
                done_r.wait()
                return real_r2(src_fd, src, dst_fd, dst)

            with mock.patch.object(scratch, "_renameat2_noreplace", side_effect=race_restore):
                ok = sw._put_back(parked.name, orig, fd, expected_identity=parked_id, expected_is_dir=True)
            t_r.join(timeout=5.0)
            self.assertEqual(r_errors, [])
            self.assertFalse(ok)
            self.assertEqual(orig.lstat().st_ino, created_ino[0])
            self.assertEqual(parked.lstat().st_ino, parked_id[1])
        finally:
            t_r.join(timeout=5.0)
            os.close(fd)

    def test_sigkill_during_quarantined_and_deleting_stages_never_credits_unknown_bytes(self) -> None:
        # (a) SIGKILL during quarantined stage restores item intact with 0 unknown bytes booked.
        root1 = self.unpacked("kill-quarantined")
        before1 = files_in(root1)
        inject_q = (
            "real_ref = sc.Sweep._refusal\n"
            "def hook(self, *args, **kwargs):\n"
            "    if self._release is not None and self._release.stage == 'quarantined':\n"
            "        os.kill(os.getpid(), signal.SIGKILL)\n"
            "    return real_ref(self, *args, **kwargs)\n"
            "sc.Sweep._refusal = hook\n"
        )
        self.assertEqual(self.cycle(inject_q), -signal.SIGKILL)
        pending = self.report_dir / "release-pending.json"
        self.assertEqual(json.loads(pending.read_text(encoding="utf-8"))["stage"], "quarantined")
        sw_rec = self.make(hours=999)
        sw_rec.report_dir = self.report_dir
        sw_rec.recover_release()
        self.assertFalse(pending.exists())
        self.assertEqual(files_in(root1), before1)
        self.assertEqual([r for r in self.rows() if r["name"].endswith("kill-quarantined")], [])
        subprocess.run(["rm", "-rf", str(root1)], check=True)

        # (b) SIGKILL during deleting stage books reclaimed_unknown=True, bytes=0, files=0, dirs=0,
        # then verifiably resumes and finishes safe quarantined leftovers.
        self.unpacked("kill-deleting")
        inject_d = (
            "real_del = sc.Sweep._delete_quarantined_contents\n"
            "def hook(self, *args, **kwargs):\n"
            "    os.kill(os.getpid(), signal.SIGKILL)\n"
            "sc.Sweep._delete_quarantined_contents = hook\n"
        )
        self.assertEqual(self.cycle(inject_d), -signal.SIGKILL)
        self.assertEqual(json.loads(pending.read_text(encoding="utf-8"))["stage"], "deleting")
        self.assertEqual(self.cycle(hours=30), 0)
        rows = [r for r in self.rows() if r["name"].endswith("kill-deleting")]
        self.assertEqual(len(rows), 2)
        unknown_row = next(r for r in rows if r.get("reclaimed_unknown"))
        cont_row = next(r for r in rows if r.get("continued_from") == unknown_row["id"])
        self.assertEqual((unknown_row["bytes"], unknown_row["files"], unknown_row["dirs"], unknown_row["stopped"]), (0, 0, 0, "killed"))
        self.assertEqual(cont_row["files"], len(self.FILES))
        self.assertGreater(cont_row["bytes"], 0)
        # The remainder was booked, but that cannot reconcile unknown earlier
        # mutations. The next empty-directory recovery retains the same receipt.
        self.assertTrue(pending.exists())
        self.assertEqual(self.cycle(hours=30), 0)
        self.assertTrue(pending.exists())
        self.assertEqual([r for r in self.rows() if r["name"].endswith("kill-deleting")], rows)

    def test_multilayer_relative_alias_in_argv_and_environ(self) -> None:
        t1 = self.fill(self.tmp("ml-arg"))
        t2 = self.fill(self.tmp("ml-env"))
        sub = self.home / "sub"
        sub.mkdir()
        (self.home / "link-arg").symlink_to(t1)
        (sub / "link-env").symlink_to(t2)
        p1 = self.proc / "701"
        (p1 / "fd").mkdir(parents=True)
        (p1 / "cwd").symlink_to(self.home)
        (p1 / "exe").symlink_to(sys.executable)
        (p1 / "cmdline").write_bytes(b"tool\0././link-arg\0")
        p2 = self.proc / "702"
        (p2 / "fd").mkdir(parents=True)
        (p2 / "cwd").symlink_to(self.home)
        (p2 / "exe").symlink_to(sys.executable)
        (p2 / "environ").write_bytes(b"TARGET=.//./sub/./link-env\0SECRET=hidden-v7\0")
        report = self.sweep(hours=999)
        self.assertEqual(report["removed"], 0)
        self.assertEqual(report["kept"].get("in_use"), 2)
        self.assertEqual(len(files_in(t1)), len(self.FILES))
        self.assertEqual(len(files_in(t2)), len(self.FILES))
        self.assertNotIn("hidden-v7", json.dumps(report))

    def test_same_uid_nondumpable_and_root_owned_proc_fail_closed_without_leak(self) -> None:
        # (a) Real same-UID nondumpable child via prctl(PR_SET_DUMPABLE=4, 0).
        copy = self.unpacked("nondumpable")
        ready = self.repo.parent / "nd.ready"
        child_code = (
            "import ctypes, pathlib, sys\n"
            "ctypes.CDLL('libc.so.6').prctl(4, 0, 0, 0, 0)\n"
            f"pathlib.Path({str(ready)!r}).write_text('1')\n"
            "sys.stdin.read()\n"
        )
        child = subprocess.Popen(
            [sys.executable, "-c", child_code],
            cwd=str(self.home),
            env={**os.environ, "SECRET_ND": "nd-secret-never-leak"},
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 10.0
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(ready.exists())
            iso = self.iso_proc(child.pid)
            self.assertEqual(self.cycle(hours=999, proc=iso), 0)
            self.assertEqual(len(files_in(copy)), len(self.FILES))
            rep = json.loads((self.report_dir / "last-report.json").read_text(encoding="utf-8"))
            self.assertGreaterEqual(rep["kept"].get("occupancy_unknown", 0), 1)
            self.assertNotIn("nd-secret-never-leak", json.dumps(rep))
        finally:
            if child.stdin:
                child.stdin.close()
            child.terminate()
            child.wait(timeout=5)

        # (b) Simulated same-UID process whose /proc/<pid>/environ is owned by root.
        sw = self.make(hours=999)
        sw.proc = Path("/proc")
        self.assertFalse(sw._is_kernel_restricted("/proc/999999/", "environ", os.getuid()))
        self.assertTrue(sw._is_kernel_restricted("/proc/999999/", "environ", os.getuid() + 1))

    def test_inventory_unified_git_for_all_reasons_and_unknown_on_unmeasured(self) -> None:
        excl = self.root / "claude-7777"
        git(self.root, "clone", "-q", str(self.repo), str(excl))
        in_use_repo = self.root / "in-use-repo"
        git(self.root, "clone", "-q", str(self.repo), str(in_use_repo))
        (in_use_repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        self.process(77, cwd=in_use_repo)
        self.receipt("claude-open", task="T-OPEN")
        open_repo = self.runs / "claude-open" / "repo"
        git(self.runs, "clone", "-q", str(self.repo), str(open_repo))
        self.truth(tasks={"T-1": "done", "T-OPEN": "in_progress"})
        sw = self.make(apply=False)
        sw.apply = False
        sw.run()
        rows = {r["path"]: r for r in sw.listing}
        for target in (f"tmp/{excl.name}", f"tmp/{in_use_repo.name}", "run/claude-open/repo"):
            self.assertIn("git", rows[target], target)
            self.assertEqual(rows[target]["git"]["unpushed"], 0, target)
        self.assertEqual(rows[f"tmp/{in_use_repo.name}"]["git"]["untracked"], 1)

    def test_inventory_snapshot_invalidates_cursor_and_cache_on_replace_or_edit(self) -> None:
        item = self.fill(self.root / "snap-item")
        sw = self.make(apply=False)
        sw.apply = False
        sw.run()
        snap = sw.progress["measured"][str(item)]["snapshot"]
        self.assertTrue(sw._snapshot_valid(item, snap))
        # In-place file edit invalidates snapshot.
        (item / "README.md").write_text("modified content\n", encoding="utf-8")
        self.assertFalse(sw._snapshot_valid(item, snap))
        # Directory replacement invalidates snapshot.
        sw2 = self.make(apply=False)
        sw2.apply = False
        sw2.run()
        snap2 = sw2.progress["measured"][str(item)]["snapshot"]
        aside = self.repo.parent / "snap-aside"
        item.rename(aside)
        self.fill(item)
        self.assertFalse(sw2._snapshot_valid(item, snap2))

    def test_inventory_cross_entry_hardlink_and_nested_submount_dedup(self) -> None:
        e1 = self.root / "cross-a"
        e2 = self.root / "cross-b"
        e1.mkdir()
        e2.mkdir()
        f1 = e1 / "shared.bin"
        f1.write_bytes(b"H" * 8192)
        os.link(f1, e2 / "shared.bin")
        sub = e1 / "nested-mnt"
        sub.mkdir()
        (sub / "secret.txt").write_text("do not descend\n", encoding="utf-8")
        sw = self.make(apply=False)
        sw.apply = False
        with mock.patch.object(scratch._MOUNTS, "points", return_value=["/", str(sub)]):
            rep = sw.run()
        rows = {r["path"]: r for r in sw.listing}
        expected_one = f1.lstat().st_blocks * 512
        self.assertEqual(rows["tmp/cross-a"]["allocated_bytes"] + rows["tmp/cross-b"]["allocated_bytes"], expected_one)
        self.assertEqual(rows["tmp/cross-a"]["hardlink_duplicates"] + rows["tmp/cross-b"]["hardlink_duplicates"], 1)
        self.assertEqual(rep["kept_list"]["submounts_excluded"], 1)
        self.assertEqual(rows["tmp/cross-a/nested-mnt"]["git"], {"unknown": "submount_excluded"})

    def test_deadline_propagated_to_worktrees_and_project_tree_and_staged_git_progress(self) -> None:
        seen_deadlines: list[tuple[tuple[str, ...], float | None]] = []
        sw = self.make(apply=False)
        real_git = sw._git

        def spy_git(*args, timeout=120.0, deadline=None):
            seen_deadlines.append((args, deadline))
            return real_git(*args, timeout=timeout, deadline=deadline)

        sw._git = spy_git
        sw._registered_worktrees()
        sw._project_tree()
        self.assertTrue(any("worktree" in args and dl is not None for args, dl in seen_deadlines))
        self.assertTrue(any("ls-tree" in args and dl is not None for args, dl in seen_deadlines))

        # Staged _git_state preserves status across rounds and marks git_incomplete when retry cap reached.
        clone = self.root / "staged-clone"
        git(self.repo, "clone", "-q", str(self.repo), str(clone))
        call_count = [0]

        def slow_refs(*args, timeout=120.0, deadline=None):
            if "for-each-ref" in args and str(clone) in args:
                call_count[0] += 1
                raise subprocess.TimeoutExpired(["git", *args], 0.0)
            return real_git(*args, timeout=timeout, deadline=deadline)

        sw2 = self.make(apply=False, listing_seconds=60.0)
        sw2.apply = False
        sw2._git = slow_refs
        entry = scratch.Entry("tmp", clone, f"tmp/{clone.name}", {clone: "owner_unknown"})
        rows1, visited1, cursor1 = sw2._measure(entry, time.monotonic() + 30.0)
        self.assertIsNone(rows1)
        self.assertTrue(visited1)
        self.assertTrue(cursor1["repo_progress"][""]["status_done"])
        self.assertEqual(cursor1["repo_progress"][""]["attempts"], 1)
        rows2, _visited2, _meta2 = sw2._measure(entry, time.monotonic() + 30.0, cursor1)
        self.assertIsNotNone(rows2)
        repo_row = next(r for r in rows2 if r["path"] == f"tmp/{clone.name}")
        self.assertTrue(repo_row.get("git_incomplete"))
        self.assertEqual(repo_row["git"]["unknown"], "git_query_incomplete")
        self.assertTrue(repo_row["git"]["incomplete"])
        self.assertEqual(repo_row["git"]["stage"], "refs")

    def test_concurrent_apply_and_manual_publish_produce_independent_reconcilable_pairs(self) -> None:
        self.fill(self.root / "shared-item")
        alt_root = self.repo.parent / "alt-tmp"
        alt_root.mkdir()
        self.fill(alt_root / "different-item-a", {"a.txt": "alpha\n" * 20})
        self.fill(alt_root / "different-item-b", {"b.txt": "beta\n" * 40})
        empty_proc = self.iso_proc()
        req_apply = {
            "settings": scratch.worker_scratch_cleanup_settings(self.config),
            "repo_root": str(self.repo),
            "run_scratch_root": str(self.runs),
            "state_file": str(self.repo / ".orchestrator/state.json"),
            "status_file": str(self.repo / "ai-status.json"),
            "report_dir": str(self.report_dir),
        }
        req_manual_1 = {
            **req_apply,
            "settings": {**req_apply["settings"], "root": str(alt_root)},
        }
        req_manual_2 = dict(req_apply)
        code_tpl = (
            "import sys; sys.path.insert(0, {this_dir!r}); import scratch_cleanup as sc; "
            "from pathlib import Path; sc.Sweep.__init__.__kwdefaults__['proc'] = Path({proc!r}); "
            "sys.argv = ['scratch_cleanup.py', '--request', {req!r}, {flag!r}]; "
            "raise SystemExit(sc.main())"
        )
        env = {**os.environ, "HOME": str(self.home), "ORCH_STATUS_ROOT": str(self.repo)}
        p_apply = subprocess.Popen(
            [sys.executable, "-c", code_tpl.format(this_dir=str(THIS_DIR), proc=str(empty_proc), req=json.dumps(req_apply), flag="--apply")],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        p_m1 = subprocess.Popen(
            [sys.executable, "-c", code_tpl.format(this_dir=str(THIS_DIR), proc=str(empty_proc), req=json.dumps(req_manual_1), flag="--write-kept-list")],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        p_m2 = subprocess.Popen(
            [sys.executable, "-c", code_tpl.format(this_dir=str(THIS_DIR), proc=str(empty_proc), req=json.dumps(req_manual_2), flag="--write-kept-list")],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        out_a, err_a = p_apply.communicate(timeout=60)
        out_m1, err_m1 = p_m1.communicate(timeout=60)
        out_m2, err_m2 = p_m2.communicate(timeout=60)
        self.assertEqual((p_apply.returncode, p_m1.returncode, p_m2.returncode), (0, 0, 0), f"a={err_a}\nm1={err_m1}\nm2={err_m2}")
        rep_a = json.loads(out_a.splitlines()[-1])
        rep_m1 = json.loads(out_m1.splitlines()[-1])
        rep_m2 = json.loads(out_m2.splitlines()[-1])
        # Distinct run IDs and distinct content digests between the two manual roots.
        self.assertEqual(len({rep_a["run_id"], rep_m1["run_id"], rep_m2["run_id"]}), 3)
        self.assertNotEqual(rep_m1["kept_list"]["sha256"], rep_m2["kept_list"]["sha256"])
        for rep in (rep_a, rep_m1, rep_m2):
            kbytes = (self.report_dir / rep["kept_list"]["path"]).read_bytes()
            rows = [json.loads(ln) for ln in kbytes.splitlines()]
            ssum = json.loads((self.report_dir / rep["summary_path"]).read_text(encoding="utf-8"))
            self.assertEqual(hashlib.sha256(kbytes).hexdigest(), rep["kept_list"]["sha256"])
            self.assertEqual(ssum["kept_list"]["sha256"], rep["kept_list"]["sha256"])
            self.assertEqual(ssum["run_id"], rep["run_id"])
            self.assertEqual(len(rows), ssum["kept_list"]["items"])
            self.assertEqual(sum(r["bytes"] or 0 for r in rows), ssum["kept_list"]["bytes"])
        last_rep, last_kept = scratch.read_latest_publication(self.report_dir, manual=False)
        self.assertEqual(hashlib.sha256(last_kept).hexdigest(), last_rep["kept_list"]["sha256"])
        last_m_sum, last_m_kept = scratch.read_latest_publication(self.report_dir, manual=True)
        self.assertEqual(hashlib.sha256(last_m_kept).hexdigest(), last_m_sum["kept_list"]["sha256"])
        self.assertIn(last_m_sum["kept_list"]["sha256"], {rep_m1["kept_list"]["sha256"], rep_m2["kept_list"]["sha256"]})

    def test_apply_report_write_failure_exits_nonzero(self) -> None:
        self.fill(self.root / "item-fail-apply")
        self.report_dir.mkdir(parents=True, exist_ok=True)
        (self.report_dir / "last-report.json").mkdir()
        empty_proc = self.iso_proc()
        req = {
            "settings": scratch.worker_scratch_cleanup_settings(self.config),
            "repo_root": str(self.repo),
            "run_scratch_root": str(self.runs),
            "state_file": str(self.repo / ".orchestrator/state.json"),
            "status_file": str(self.repo / "ai-status.json"),
            "report_dir": str(self.report_dir),
        }
        code = (
            f"import sys; sys.path.insert(0, {str(THIS_DIR)!r}); import scratch_cleanup as sc; "
            f"from pathlib import Path; sc.Sweep.__init__.__kwdefaults__['proc'] = Path({str(empty_proc)!r}); "
            f"sys.argv = ['scratch_cleanup.py', '--request', {json.dumps(req)!r}, '--apply']; "
            "raise SystemExit(sc.main())"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 1)
        rep = json.loads(proc.stderr.splitlines()[-1])
        self.assertTrue(rep.get("write_failed"))
        self.assertFalse(rep["kept_list"]["written"])

    def test_disk_pressure_aligns_with_watchdog_root_across_mounts_and_85_boundary(self) -> None:
        import supervisor_watchdog as watchdog

        self.assertEqual(scratch.ROOT, watchdog.ROOT)
        wd_settings = watchdog.watchdog_settings({})
        self.assertEqual(wd_settings["max_disk_used_percent"], 95.0)
        self.assertGreater(wd_settings["min_disk_free_gb"], 0)
        self.assertGreater(wd_settings["max_load_1m"], 0)

        wd_root = watchdog.ROOT.resolve()
        state_parent = (self.repo / ".orchestrator").resolve()
        for label, wd_used, state_used, expect_pressure in (
            ("root_90_state_20", 90.0, 20.0, True),
            ("root_96_state_20", 96.0, 20.0, True),
            ("root_20_state_90", 20.0, 90.0, True),
            ("boundary_84_9", 84.9, 20.0, False),
            ("boundary_85_0", 85.0, 20.0, True),
        ):
            with self.subTest(label=label):
                state: dict = {"worker_scratch_cleanup": {}}
                # Simulate distinct st_dev values for ROOT vs state_file.parent without recursing through Path.resolve().
                real_stat = os.stat
                wd_root_s = str(wd_root)
                state_parent_s = str(state_parent)

                def fake_stat(path, *args, real_stat=real_stat, wd_root_s=wd_root_s, state_parent_s=state_parent_s, **kwargs):
                    st = real_stat(path, *args, **kwargs)
                    p = os.path.normpath(os.fspath(path))
                    if p == wd_root_s:
                        return os.stat_result((st.st_mode, st.st_ino, 101, st.st_nlink, st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
                    if p == state_parent_s:
                        return os.stat_result((st.st_mode, st.st_ino, 202, st.st_nlink, st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
                    return st

                def fake_used(path, wd_used=wd_used, state_used=state_used, wd_root=wd_root, state_parent=state_parent):
                    p = Path(path).resolve()
                    if p == wd_root:
                        return wd_used
                    if p == state_parent:
                        return state_used
                    return 20.0

                with mock.patch.object(scratch.os, "stat", side_effect=fake_stat), \
                     mock.patch.object(scratch, "_disk_used_percent", side_effect=fake_used), \
                     mock.patch.object(scratch, "_start_sweep", return_value=False) as m_start:
                    scratch.maintain_worker_scratch(self.config, state)
                self.assertEqual(m_start.call_args.kwargs.get("pressure"), expect_pressure)
                self.assertEqual("disk_pressure" in state["worker_scratch_cleanup"], expect_pressure)


class V8RegressionTests(CheckoutCase):
    """Comprehensive v24 regressions covering all six REOPEN #7 gaps."""

    def setUp(self) -> None:
        super().setUp()
        self.truth()

    def test_barrier_cwd_after_deleting_receipt_stops_before_unlink_and_rmdir(self) -> None:
        """Real child process entering quarantine cwd after `deleting` receipt stops deletion with 0 bytes."""
        for phase in ("before_unlink", "before_rmdir"):
            with self.subTest(phase=phase):
                root = self.unpacked(f"cwd-{phase}")
                before = files_in(root)
                ready = self.repo.parent / f"cwd-{phase}.ready"
                enter_b = threading.Barrier(2, timeout=10.0)
                done_b = threading.Barrier(2, timeout=10.0)
                child_proc: list[subprocess.Popen] = []
                triggered = [False]
                errors: list[BaseException] = []

                def attach_child(
                    target_dir: Path,
                    enter_b=enter_b,
                    done_b=done_b,
                    ready=ready,
                    child_proc=child_proc,
                    phase=phase,
                    errors=errors,
                ) -> None:
                    try:
                        enter_b.wait()
                        proc = subprocess.Popen(
                            [sys.executable, "-c", f"import pathlib, sys; pathlib.Path({str(ready)!r}).write_text('1'); sys.stdin.read()"],
                            cwd=str(target_dir),
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        )
                        child_proc.append(proc)
                        deadline = time.monotonic() + 10.0
                        while not ready.exists() and time.monotonic() < deadline:
                            time.sleep(0.01)
                        self.process(910 if phase == "before_unlink" else 911, cwd=target_dir)
                    except BaseException as exc:
                        errors.append(exc)
                    finally:
                        with contextlib.suppress(threading.BrokenBarrierError):
                            done_b.wait()

                sw = self.make(hours=999)
                sw.report_dir = self.report_dir
                real_ref = sw._refusal

                def hook_ref(
                    *args,
                    sw=sw,
                    triggered=triggered,
                    phase=phase,
                    attach_child=attach_child,
                    enter_b=enter_b,
                    done_b=done_b,
                    real_ref=real_ref,
                    **kwargs,
                ):
                    rel = sw._release
                    if (
                        not triggered[0]
                        and rel is not None
                        and rel.stage == "deleting"
                        and rel.quarantine_dir is not None
                        and (phase == "before_unlink" or rel.files == rel.planned)
                    ):
                        triggered[0] = True
                        target = rel.quarantine_dir / scratch.QUARANTINE_ITEM_NAME
                        t = threading.Thread(target=attach_child, args=(target,), daemon=True)
                        t.start()
                        enter_b.wait()
                        done_b.wait()
                    return real_ref(*args, **kwargs)

                sw._refusal = hook_ref
                try:
                    self.offset = 999 * 3600.0
                    rep = sw.run()
                finally:
                    for p in child_proc:
                        if p.stdin:
                            p.stdin.close()
                        p.terminate()
                        p.wait(timeout=5)
                    subprocess.run(["rm", "-rf", str(self.proc / "910"), str(self.proc / "911")], check=True)
                self.assertEqual(errors, [])
                self.assertTrue(triggered[0])
                self.assertEqual(rep["kept"].get("in_use", 0), 1)
                if phase == "before_unlink":
                    self.assertEqual(rep["bytes"], 0)
                    self.assertEqual(files_in(root), before)
                else:
                    self.assertTrue(root.exists() or (self.report_dir / "release-pending.json").exists())

    def test_barrier_name_swap_before_final_mutation_preserves_foreign_item(self) -> None:
        """Swapping a file, symlink, or empty dir with a foreign item right before staging preserves foreign item."""
        for mode in ("file", "symlink", "dir"):
            with self.subTest(mode=mode):
                root = self.unpacked(f"swap24-{mode}")
                if mode == "symlink":
                    sym = root / "src" / "app.py"
                    sym.unlink()
                    sym.symlink_to("../README.md")
                    repo_sym = self.repo / "src" / "app.py"
                    repo_sym.unlink()
                    repo_sym.symlink_to("../README.md")
                    self.publish()
                foreign = self.repo.parent / f"foreign24-{mode}"
                if mode == "dir":
                    foreign.mkdir()
                    (foreign / "keep.txt").write_text("FOREIGN DIR\n", encoding="utf-8")
                elif mode == "symlink":
                    foreign.symlink_to("/nonexistent-foreign-24")
                else:
                    foreign.write_text("FOREIGN UNSAVED 24\n", encoding="utf-8")
                foreign_ino = foreign.lstat().st_ino
                sw = self.make(hours=999)
                sw.report_dir = self.report_dir
                enter_b = threading.Barrier(2, timeout=5.0)
                done_b = threading.Barrier(2, timeout=5.0)
                swapped = [False]
                errors: list[BaseException] = []

                def swapper(
                    q_item: Path,
                    enter_b=enter_b,
                    done_b=done_b,
                    mode=mode,
                    foreign=foreign,
                    errors=errors,
                ) -> None:
                    try:
                        enter_b.wait()
                        target = (q_item / "src" / "app.py") if mode != "dir" else (q_item / "src")
                        saved = self.repo.parent / f"saved24-{mode}"
                        target.rename(saved)
                        foreign.rename(target)
                    except BaseException as exc:
                        errors.append(exc)
                    finally:
                        with contextlib.suppress(threading.BrokenBarrierError):
                            done_b.wait()

                # With a pre-started concurrent peer thread / swapper, mutation isolation MUST
                # refuse before unlink/rmdir, so verify directly via _refusal hook right before
                # deleting (where the swapper runs on Barrier(2)).
                real_ref_s = sw._refusal

                def hook_ref_swap(*args, sw=sw, swapped=swapped, swapper=swapper, enter_b=enter_b, done_b=done_b, real_ref_s=real_ref_s, **kwargs):
                    rel = sw._release
                    if not swapped[0] and rel is not None and rel.stage == "deleting" and rel.quarantine_dir is not None:
                        swapped[0] = True
                        t = threading.Thread(target=swapper, args=(rel.quarantine_dir / scratch.QUARANTINE_ITEM_NAME,), daemon=True)
                        t.start()
                        enter_b.wait()
                        done_b.wait()
                    return real_ref_s(*args, **kwargs)

                sw._refusal = hook_ref_swap
                self.offset = 999 * 3600.0
                try:
                    sw.run()
                finally:
                    if mode == "symlink":
                        repo_sym = self.repo / "src" / "app.py"
                        repo_sym.unlink()
                        repo_sym.write_text(self.FILES["src/app.py"], encoding="utf-8")
                        self.publish()
                self.assertEqual(errors, [])
                self.assertTrue(swapped[0])
                all_inodes = {p.lstat().st_ino for p in self.repo.parent.rglob("*")}
                self.assertIn(foreign_ino, all_inodes)

    def test_barrier_same_length_mtime_preserving_rewrite_between_leases_never_deletes(self) -> None:
        """Same-length in-place rewrite restoring exact mtime between lease 1 and lease 2 is rejected."""
        root = self.unpacked("samelen-rw")
        orig_bytes = (root / "README.md").read_bytes()
        unsaved_bytes = b"X" * (len(orig_bytes) - 1) + b"\n"
        self.assertEqual(len(orig_bytes), len(unsaved_bytes))
        enter_b = threading.Barrier(2, timeout=5.0)
        done_b = threading.Barrier(2, timeout=5.0)
        rewritten = [False]
        errors: list[BaseException] = []
        sw = self.make(hours=999)
        sw.report_dir = self.report_dir
        real_del = sw._delete_quarantined_contents

        def rewriter(target: Path) -> None:
            try:
                enter_b.wait()
                st = target.lstat()
                with target.open("r+b") as fh:
                    fh.seek(0)
                    fh.write(unsaved_bytes)
                    fh.flush()
                os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
            except BaseException as exc:
                errors.append(exc)
            finally:
                with contextlib.suppress(threading.BrokenBarrierError):
                    done_b.wait()

        def hook_del(release, entry, q_dir, q_fd, q_dir_id, orig_root, root_is_dir, *args, **kwargs):
            if not rewritten[0]:
                rewritten[0] = True
                target = q_dir / scratch.QUARANTINE_ITEM_NAME / "README.md"
                t = threading.Thread(target=rewriter, args=(target,), daemon=True)
                t.start()
                enter_b.wait()
                done_b.wait()
            return real_del(release, entry, q_dir, q_fd, q_dir_id, orig_root, root_is_dir, *args, **kwargs)

        sw._delete_quarantined_contents = hook_del
        self.offset = 999 * 3600.0
        rep = sw.run()
        self.assertEqual(errors, [])
        self.assertTrue(rewritten[0])
        self.assertEqual(rep["bytes"], 0)
        self.assertTrue((root / "README.md").exists())
        self.assertEqual((root / "README.md").read_bytes(), unsaved_bytes)
        self.assertFalse((self.report_dir / "release-pending.json").exists())

    def test_normal_deadline_in_deleting_restores_zero_deleted_and_allows_independent_progress(self) -> None:
        # (a) Deadline expires in deleting stage before ANY file is unlinked: restored & pending cleared.
        c0 = self.unpacked("dl-zero")
        before0 = files_in(c0)
        sw0 = self.make(hours=999)
        sw0.report_dir = self.report_dir
        real_del0 = sw0._delete_quarantined_contents

        def expire_before_first(*args, **kwargs):
            sw0.deadline = 0.0
            return real_del0(*args, **kwargs)

        sw0._delete_quarantined_contents = expire_before_first
        self.offset = 999 * 3600.0
        rep0 = sw0.run()
        self.assertEqual(rep0["bytes"], 0)
        self.assertEqual(files_in(c0), before0)
        self.assertFalse((self.report_dir / "release-pending.json").exists())

        # (b) Unresolved occupied deleting pending blocks ONLY its own root; independent safe candidate proceeds.
        c_blocked = self.unpacked("dl-blocked")
        c_indep = self.runs / "claude-indep" / "copy"
        self.receipt("claude-indep")
        self.fill(c_indep)
        old = time.time() - 999 * 3600.0
        for p in [c_indep, *c_indep.rglob("*")]:
            os.utime(p, (old, old))
        sw_partial = self.make(hours=999)
        sw_partial.report_dir = self.report_dir
        real_del_p = sw_partial._delete_quarantined_contents
        real_ref_p = sw_partial._refusal
        stopped_once = [False]

        def stop_after_one(*args, **kwargs):
            rel = sw_partial._release
            if rel is not None and rel.name.endswith("dl-blocked") and rel.files >= 1 and not stopped_once[0]:
                stopped_once[0] = True
                return "out_of_time"
            return real_ref_p(*args, **kwargs)

        def only_blocked_del(release, *args, **kwargs):
            if not release.name.endswith("dl-blocked"):
                return "out_of_time"
            return real_del_p(release, *args, **kwargs)

        # Simulate deleting leftover whose quarantine dir is occupied by a foreign-UID live process
        # so the blocked root stays preserved as `in_use` while the independent safe candidate progresses.
        sw_partial._delete_quarantined_contents = only_blocked_del
        sw_partial._refusal = stop_after_one
        self.offset = 999 * 3600.0
        sw_partial.run()
        pend = self.report_dir / "release-pending.json"
        self.assertTrue(pend.exists())
        q_dir = Path(json.loads(pend.read_text(encoding="utf-8"))["quarantine_dir"])
        self.process(920, cwd=q_dir / scratch.QUARANTINE_ITEM_NAME)
        p920_str = str(self.proc / "920")
        real_stat = os.stat

        def foreign_uid_920(path, *args, **kwargs):
            st = real_stat(path, *args, **kwargs)
            if os.path.normpath(os.fspath(path)) == p920_str:
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, os.getuid() + 1, *st[5:]))
            return st

        sw_next = self.make(hours=999)
        sw_next.report_dir = self.report_dir
        with mock.patch.object(scratch.os, "stat", side_effect=foreign_uid_920):
            rep_next = sw_next.run()
        self.assertTrue(pend.exists())  # Blocked item remains preserved.
        self.assertFalse(c_indep.exists())  # Independent candidate PROGRESSED!
        self.assertGreater(rep_next["bytes"], 0)
        self.assertFalse(c_blocked.exists())

    def test_inventory_over_20000_entries_resumes_cursor_and_bounded_revalidation(self) -> None:
        huge = self.root / "huge-20k"
        huge.mkdir()
        try:
            for d in range(20):
                sub = huge / f"d{d}"
                sub.mkdir()
                for f in range(1001):
                    (sub / f"f{f}").touch()
            # Round 1: build cursor past MAX_SNAPSHOT_FILES (20,020 files -> cacheable=False, cursor_resumable=True).
            sw1 = self.make(apply=False, listing_seconds=60.0)
            entry1 = scratch.Entry("tmp", huge, f"tmp/{huge.name}", {huge: "owner_unknown"})
            orig_calls = [0]
            real_lstat = Path.lstat

            def pause_after_20010(p_self, *args, **kwargs):
                orig_calls[0] += 1
                if orig_calls[0] == 20010:
                    pass
                return real_lstat(p_self, *args, **kwargs)

            # Force cursor return once file_sigs reaches MAX_SNAPSHOT_FILES.
            sw1._measure(entry1, time.monotonic() + 60.0)
            entry2 = scratch.Entry("tmp", huge, f"tmp/{huge.name}", {huge: "owner_unknown"})
            sw2 = self.make(apply=False, listing_seconds=60.0)
            rows_r1, visited_r1, cur_r1 = sw2._measure(entry2, time.monotonic() - 1.0)
            self.assertIsNone(rows_r1)
            self.assertFalse(visited_r1)
            self.assertTrue(cur_r1["cacheable"])
            # Simulate a persisted cursor that exceeded MAX_SNAPSHOT_FILES.
            st = huge.lstat()
            big_cursor = {
                "reasons_sig": [["", "owner_unknown"]],
                "root_dev": st.st_dev,
                "root_identity": [st.st_dev, st.st_ino, st.st_mode],
                "root_sig": list(scratch._signature(st)),
                "dir_sigs": {"": list(scratch._signature(st))},
                "file_sigs": {},
                "git_meta_sigs": {},
                "cacheable": False,
                "cursor_resumable": True,
                "pending": [["", "", None]],
                "totals": {"": {
                    "files": 0, "apparent_bytes": 0, "allocated_bytes": 0,
                    "hardlink_duplicates": 0, "hardlink_duplicate_bytes": 0,
                    "submounts_excluded": 0, "unreadable": False, "submount_excluded": False,
                    "multi_links": [],
                }},
                "seen_inodes": [],
                "repositories": {},
                "repo_results": {},
                "repo_progress": {},
                "extra_reasons": [],
            }
            # Cursor MUST stay valid for continuation even though cacheable=False!
            self.assertTrue(sw2._snapshot_valid(huge, big_cursor, deadline=time.monotonic() + 10.0, for_cursor=True))
            self.assertFalse(sw2._snapshot_valid(huge, big_cursor, deadline=time.monotonic() + 10.0, for_cursor=False))
            # Expired deadline MUST return None (not False, so cursor is NOT discarded).
            self.assertIsNone(sw2._snapshot_valid(huge, big_cursor, deadline=time.monotonic() - 0.1, for_cursor=True))
            # Measure full 20,020 files -> cacheable is False (exceeds MAX_SNAPSHOT_FILES), cursor_resumable is True.
            rows_full, _v, meta_full = sw2._measure(entry2, time.monotonic() + 120.0, big_cursor)
            self.assertIsNotNone(rows_full)
            self.assertEqual(rows_full[0]["files"], 20020)
            self.assertFalse(meta_full["cacheable"])
            self.assertTrue(meta_full["cursor_resumable"])
        finally:
            subprocess.run(["rm", "-rf", str(huge)], check=True)

    def test_git_meta_invalidation_and_linked_worktree_stash_count(self) -> None:
        wt = self.runs / "claude-wt-meta" / "wt"
        self.receipt("claude-wt-meta")
        wt.parent.mkdir(parents=True, exist_ok=True)
        git(self.repo, "worktree", "add", "-q", "-b", "task/T-META", str(wt))
        sw = self.make(apply=False)
        sw.busy(refresh=True)
        # (a) Linked worktree stash is actually counted (not hardcoded 0).
        (wt / "README.md").write_text("stash-me\n", encoding="utf-8")
        git(wt, "stash", "push", "-q", "-m", "wt-stash")
        gs = sw._git_state(wt)
        self.assertEqual(gs["stashes"], 1)
        # Unreadable/failing stash command reports None + unknown, never 0.
        real_git = sw._git

        def fail_stash(*args, **kwargs):
            if "stash" in args:
                return subprocess.CompletedProcess(["git", *args], 128, "", "stash unreadable")
            return real_git(*args, **kwargs)

        sw._git = fail_stash
        gs_fail = sw._git_state(wt)
        self.assertIsNone(gs_fail["stashes"])
        self.assertEqual(gs_fail["unknown"], "stash_unknown")
        sw._git = real_git

        # (b) Changes to linked worktree HEAD, index, refs, stash, and canonical origin refs invalidate snapshot.
        def snap_for_wt() -> dict:
            sw._registered_worktrees()
            sigs, ok = sw._git_meta_signatures([wt])
            self.assertTrue(ok)
            st = wt.lstat()
            return {
                "root_identity": [st.st_dev, st.st_ino, st.st_mode],
                "root_sig": list(scratch._signature(st)),
                "dir_sigs": {}, "file_sigs": {}, "git_meta_sigs": sigs,
                "cacheable": True, "cursor_resumable": True,
            }

        s_index = snap_for_wt()
        self.assertTrue(sw._snapshot_valid(wt, s_index))
        (wt / "staged.txt").write_text("idx\n", encoding="utf-8")
        git(wt, "add", "staged.txt")
        self.assertFalse(sw._snapshot_valid(wt, s_index))

        s_head = snap_for_wt()
        git(wt, "commit", "-q", "-m", "advance wt head")
        self.assertFalse(sw._snapshot_valid(wt, s_head))

        s_ref = snap_for_wt()
        git(wt, "branch", "side-ref")
        self.assertFalse(sw._snapshot_valid(wt, s_ref))

        s_stash = snap_for_wt()
        (wt / "README.md").write_text("stash-2\n", encoding="utf-8")
        git(wt, "stash", "push", "-q", "-m", "wt-stash-2")
        self.assertFalse(sw._snapshot_valid(wt, s_stash))

        s_origin = snap_for_wt()
        (self.repo / "upstream.txt").write_text("new upstream\n", encoding="utf-8")
        git(self.repo, "add", "upstream.txt")
        git(self.repo, "commit", "-q", "-m", "origin advance")
        git(self.repo, "update-ref", "refs/remotes/origin/dev", "HEAD")
        self.assertFalse(sw._snapshot_valid(wt, s_origin))

    def test_v5_original_preserved_prune_keeps_runs_and_concurrent_reader_consistency(self) -> None:
        self.report_dir.mkdir(parents=True, exist_ok=True)
        v5_path = self.report_dir / "last-kept.jsonl"
        v5_data = b'{"historical":"v5","rows":6768}\n'
        v5_path.write_bytes(v5_data)
        v5_sha = hashlib.sha256(v5_data).hexdigest()
        self.fill(self.root / "pub-item-1")
        # Apply run preserves v5 original byte-for-byte.
        self.assertEqual(self.cycle(hours=999), 0)
        self.assertEqual(hashlib.sha256(v5_path.read_bytes()).hexdigest(), v5_sha)
        # prune_sweep_logs removes old daily logs but NEVER removes runs/ or last-kept.jsonl.
        old_log = self.report_dir / "20200101.jsonl"
        old_log.write_text("{}\n", encoding="utf-8")
        old_t = time.time() - 30 * 86400
        os.utime(old_log, (old_t, old_t))
        runs_dir = self.report_dir / "runs"
        before_runs = sorted(p.name for p in runs_dir.iterdir())
        self.assertGreaterEqual(len(before_runs), 2)
        scratch.prune_sweep_logs(self.report_dir, 0)
        self.assertFalse(old_log.exists())
        self.assertEqual(sorted(p.name for p in runs_dir.iterdir()), before_runs)
        self.assertEqual(hashlib.sha256(v5_path.read_bytes()).hexdigest(), v5_sha)

        # Concurrent reader sees 100% consistent immutable pairs during concurrent apply & manual publishes.
        stop_reader = threading.Event()
        read_errors: list[str] = []
        read_count = [0]

        def reader() -> None:
            while not stop_reader.is_set():
                for manual in (False, True):
                    ptr_name = "last-manual-summary.json" if manual else "last-report.json"
                    if not (self.report_dir / ptr_name).exists():
                        continue
                    try:
                        ptr, raw = scratch.read_latest_publication(self.report_dir, manual=manual)
                        for line in raw.splitlines():
                            json.loads(line)
                        self.assertEqual(hashlib.sha256(raw).hexdigest(), ptr["kept_list"]["sha256"])
                        read_count[0] += 1
                    except Exception as exc:
                        read_errors.append(f"{manual}: {type(exc).__name__}: {exc}")

        alt_root = self.repo.parent / "alt-v8"
        alt_root.mkdir()
        self.fill(alt_root / "alt-entry", {"x.txt": "alt-content\n" * 10})
        empty_proc = self.iso_proc()
        req_apply = {
            "settings": scratch.worker_scratch_cleanup_settings(self.config),
            "repo_root": str(self.repo), "run_scratch_root": str(self.runs),
            "state_file": str(self.repo / ".orchestrator/state.json"),
            "status_file": str(self.repo / "ai-status.json"),
            "report_dir": str(self.report_dir),
        }
        req_man = {**req_apply, "settings": {**req_apply["settings"], "root": str(alt_root)}}
        tpl = (
            "import sys; sys.path.insert(0, {td!r}); import scratch_cleanup as sc; "
            "from pathlib import Path; sc.Sweep.__init__.__kwdefaults__['proc'] = Path({pr!r}); "
            "sys.argv = ['scratch_cleanup.py', '--request', {rq!r}, {fl!r}]; "
            "raise SystemExit(sc.main())"
        )
        t_r = threading.Thread(target=reader, daemon=True)
        t_r.start()
        try:
            procs = [
                subprocess.Popen(
                    [sys.executable, "-c", tpl.format(td=str(THIS_DIR), pr=str(empty_proc), rq=json.dumps(rq), fl=fl)],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                for rq, fl in ((req_apply, "--apply"), (req_man, "--write-kept-list"), (req_apply, "--write-kept-list"))
            ]
            for p in procs:
                _o, err = p.communicate(timeout=60)
                self.assertEqual(p.returncode, 0, err)
        finally:
            stop_reader.set()
            t_r.join(timeout=5.0)
        self.assertEqual(read_errors, [])
        self.assertGreater(read_count[0], 0)
        self.assertEqual(hashlib.sha256(v5_path.read_bytes()).hexdigest(), v5_sha)

        # Partial publication failure leaves prior valid atomic pointer 100% intact and reconcilable.
        prev_ptr, prev_raw = scratch.read_latest_publication(self.report_dir, manual=False)
        sw_fail = self.make(hours=999)
        sw_fail.report_dir = self.report_dir
        real_aw = scratch.Sweep._atomic_write_bytes

        def fail_summary(target, data, mode=0o644):
            if str(target).endswith("-summary.json") and Path(target).parent.name == "runs":
                raise OSError("disk full during summary write")
            return real_aw(target, data, mode)

        with mock.patch.object(scratch.Sweep, "_atomic_write_bytes", side_effect=fail_summary):
            sw_fail.run()
        self.assertTrue(sw_fail._write_failed)
        after_ptr, after_raw = scratch.read_latest_publication(self.report_dir, manual=False)
        self.assertEqual(after_ptr["run_id"], prev_ptr["run_id"])
        self.assertEqual(after_raw, prev_raw)

    def test_disk_pressure_secondary_mount_statvfs_error_still_alerts_on_root(self) -> None:
        import supervisor_watchdog as watchdog

        wd_root = watchdog.ROOT.resolve()
        state_parent = (self.repo / ".orchestrator").resolve()
        real_stat = os.stat
        for label, wd_used, expect_pressure in (
            ("root_90_sec_fail", 90.0, True),
            ("root_85_sec_fail", 85.0, True),
            ("root_84_9_sec_fail", 84.9, False),
        ):
            with self.subTest(label=label):
                state: dict = {"worker_scratch_cleanup": {}}

                def fake_stat(path, *args, real_stat=real_stat, wd_root=wd_root, state_parent=state_parent, **kwargs):
                    st = real_stat(path, *args, **kwargs)
                    p = os.path.normpath(os.fspath(path))
                    if p == str(wd_root):
                        return os.stat_result((st.st_mode, st.st_ino, 101, *st[3:]))
                    if p == str(state_parent):
                        return os.stat_result((st.st_mode, st.st_ino, 202, *st[3:]))
                    return st

                def fake_used(path, wd_used=wd_used, wd_root=wd_root):
                    if Path(path).resolve() == wd_root:
                        return wd_used
                    raise OSError("secondary mount statvfs failed")

                with mock.patch.object(scratch.os, "stat", side_effect=fake_stat), \
                     mock.patch.object(scratch, "_disk_used_percent", side_effect=fake_used), \
                     mock.patch.object(scratch, "_start_sweep", return_value=False) as m_start:
                    scratch.maintain_worker_scratch(self.config, state)
                self.assertEqual(m_start.call_args.kwargs.get("pressure"), expect_pressure)
                self.assertEqual("disk_pressure" in state["worker_scratch_cleanup"], expect_pressure)
                self.assertIn("statvfs failed", state["worker_scratch_cleanup"].get("last_error", ""))


class V9RegressionTests(CheckoutCase):
    """Ruling v27 regressions covering final mutation isolation, pending binding,
    chunked >20k inventory & resumable revalidation, quarantine kept rows & publish
    error safety, and per-mount tmp/run disk pressure prioritization.
    """

    def setUp(self) -> None:
        super().setUp()
        self.truth()

    def test_v27_1_expired_formal_child_reports_unknown_and_same_uid_stop(self) -> None:
        # Real Popen, inherited sweep.lock and --apply, via maintain_worker_scratch.
        # Only the proc view and clock are controlled: never inspect host environments.
        root_peer = self.unpacked("v27-peer")
        before_peer = files_in(root_peer)
        parent_pid = os.getpid()
        self.process(parent_pid)
        real_popen = subprocess.Popen
        for unknown in (True, False):
            with self.subTest(unknown=unknown):
                expected = "occupancy_unknown" if unknown else "unisolated_same_uid"
                started = []

                def launch(args, unknown=unknown, started=started, **kwargs):
                    code = (
                        f"import sys; sys.path.insert(0, {str(THIS_DIR)!r}); "
                        "import scratch_cleanup as sc; from pathlib import Path; "
                        "import os; from unittest import mock; "
                        f"assert os.getppid() == {parent_pid}; "
                        f"sc.Sweep.__init__.__kwdefaults__['proc'] = Path({str(self.proc)!r}); "
                        "real_time = sc.time.time; sc.time.time = lambda: real_time() + 999 * 3600; "
                        f"sys.argv = {args[1:]!r}; "
                        "real_listdir = sc.os.listdir; "
                        f"blocked = {str(self.proc / str(parent_pid) / 'fd')!r}; "
                        "\n"
                        "def controlled_listdir(path):\n"
                        f"    if {unknown!r} and os.fspath(path) == blocked:\n"
                        "        raise PermissionError('controlled unreadable proc source')\n"
                        "    return real_listdir(path)\n"
                        "with mock.patch.object(sc.os, 'listdir', side_effect=controlled_listdir), "
                        "mock.patch.object(sc.Sweep, '_prove', side_effect=AssertionError('entered mutation proof')), "
                        "mock.patch.object(sc.Sweep, '_delete', side_effect=AssertionError('entered mutation')):\n"
                        "    raise SystemExit(sc.main())\n"
                    )
                    started.append(real_popen([sys.executable, "-c", code], **kwargs))
                    return started[-1]

                state = {}
                with mock.patch.object(scratch.subprocess, "Popen", side_effect=launch), \
                     mock.patch.object(scratch, "_ACTIVE_SWEEP_PROCS", []):
                    self.assertTrue(scratch.maintain_worker_scratch(self.config, state))
                    self.assertEqual(len(started), 1)
                    self.assertEqual(started[0].wait(timeout=60), 0, (self.report_dir / "stderr.log").read_text())
                report, raw = scratch.read_latest_publication(self.report_dir)
                self.assertEqual(report["bytes"], 0)
                self.assertEqual(report["kept"], {expected: 1})  # recent is NOT acceptable
                cap = report["isolation_capability"]
                self.assertEqual(cap["status"], "occupancy_unknown" if unknown else "missing_same_uid_isolation")
                self.assertEqual(cap["retained_items"], 1)
                self.assertGreater(cap["retained_allocated_bytes"], 0)
                self.assertEqual(cap["unmeasured_items"], 0)
                self.assertEqual({r["because"] for r in map(json.loads, raw.splitlines())}, {expected})
                self.assertEqual(files_in(root_peer), before_peer)
                self.assertFalse((self.report_dir / "release-pending.json").exists())
                self.assertFalse((self.report_dir / ".quarantine").exists())
                with mock.patch.object(scratch, "write_activity_log") as activity:
                    self.assertTrue(scratch._collect_report(self.config, {}))
                self.assertEqual(activity.call_args.args[1]["isolation_capability"], cap)
                self.assertIn("stopped", activity.call_args.args[1]["message"])

    def test_simulated_distinct_uid_positive_is_not_host_recovery(self) -> None:
        # Model only: stat UID is synthetic; no distinct-UID isolation is available
        # on this host. This demonstrates the conditional deletion path, NOT live recovery.
        root_peer = self.unpacked("v27-model")
        self.process(os.getpid())
        p_node_str = str(self.proc / str(os.getpid()))
        real_stat = os.stat

        def distinct_uid_parent(path, *args, **kwargs):
            st = real_stat(path, *args, **kwargs)
            norm = os.path.normpath(os.fspath(path))
            if norm == p_node_str or norm.startswith(f"{p_node_str}/"):
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, os.getuid() + 1, *st[5:]))
            return st

        self.offset = 999 * 3600.0
        sw = self.make()
        sw.report_dir = self.report_dir
        with mock.patch.object(scratch.os, "stat", side_effect=distinct_uid_parent):
            report = sw.run()
        self.assertGreater(report["bytes"], 0)
        self.assertFalse(root_peer.exists())
        self.assertEqual(report["error_count"], 0)

    def test_v27_2_pending_binding_interrupts_foreign_u_reoccupancy_and_audit_failure(self) -> None:
        # (a) Post-rename stat failure after whole-dir rename preserves pending and blocks only that root.
        c_whole = self.unpacked("v27-poststat-dir")
        c_indep = self.unpacked("v27-poststat-indep")
        real_stat = os.stat
        failed_once = [False]

        def fail_post_rename_stat(path, *args, dir_fd=None, follow_symlinks=True, **kwargs):
            if not failed_once[0] and str(path) == scratch.QUARANTINE_ITEM_NAME and dir_fd is not None:
                failed_once[0] = True
                raise OSError(errno.EIO, "injected EIO after rename")
            return real_stat(path, *args, dir_fd=dir_fd, follow_symlinks=follow_symlinks, **kwargs)

        self.offset = 999 * 3600.0
        sw = self.make(hours=999)
        sw.report_dir = self.report_dir
        with mock.patch.object(scratch.os, "stat", side_effect=fail_post_rename_stat):
            sw.run()
        pend = self.report_dir / "release-pending.json"
        self.assertTrue(pend.exists())
        pdata = json.loads(pend.read_text(encoding="utf-8"))
        self.assertEqual(pdata["stage"], "quarantined")
        self.assertIsNotNone(pdata["quarantined_identity"])
        self.assertIn("occupancy_paths", pdata)
        self.assertIn("tracked_items", pdata)
        blocked_path = Path(pdata["root"])
        other_path = c_indep if blocked_path == c_whole else c_whole
        self.assertFalse(other_path.exists())  # Independent candidate progressed!
        self.assertFalse(blocked_path.exists())
        # Next round restores blocked_path cleanly and clears pending.
        sw_rec = self.make(hours=999)
        sw_rec.report_dir = self.report_dir
        sw_rec._entries()
        sw_rec._refresh_truth()
        sw_rec.recover_release()
        self.assertFalse(pend.exists())
        self.assertTrue(blocked_path.exists())
        subprocess.run(["rm", "-rf", str(blocked_path)], check=True)

        # (b) Foreign `.u-*` item inside quarantine during deleting recovery is preserved untouched.
        c_fu = self.unpacked("v27-foreign-u")
        q_dir = self.report_dir / ".quarantine" / "rel-fu"
        q_dir.mkdir(parents=True, mode=0o700)
        q_item = q_dir / scratch.QUARANTINE_ITEM_NAME
        c_fu.rename(q_item)
        foreign_u = q_dir / ".u-foreign-evil"
        foreign_u.write_text("UNMAPPED FOREIGN\n", encoding="utf-8")
        p_st, q_st, qi_st = c_fu.parent.lstat(), q_dir.lstat(), q_item.lstat()
        pend.write_text(json.dumps({
            "version": 2, "stage": "deleting", "id": "rel-fu", "name": f"tmp/{c_fu.name}",
            "checkout": "entry", "root": str(c_fu),
            "root_identity": [qi_st.st_dev, qi_st.st_ino], "root_is_dir": True,
            "root_parent_identity": [p_st.st_dev, p_st.st_ino],
            "quarantine_dir": str(q_dir), "quarantine_dir_identity": [q_st.st_dev, q_st.st_ino],
            "quarantine_name": scratch.QUARANTINE_ITEM_NAME,
            "quarantined_identity": [qi_st.st_dev, qi_st.st_ino],
            "kept_files": 0, "files": [], "dirs": [], "evidence": {},
        }), encoding="utf-8")
        sw_fu = self.make(hours=999)
        sw_fu.report_dir = self.report_dir
        sw_fu._entries()
        sw_fu._refresh_truth()
        sw_fu.recover_release()
        self.assertTrue(foreign_u.exists())
        self.assertTrue(q_item.exists())
        self.assertTrue(pend.exists())
        subprocess.run(["rm", "-rf", str(q_dir)], check=True)
        pend.unlink()

        def manifest_for(item_root: Path) -> tuple[list[list], list[list]]:
            mf_files: list[list] = []
            mf_dirs: list[list] = []
            for p in sorted(item_root.rglob("*")):
                rel = str(p.relative_to(item_root))
                st = p.lstat()
                if stat.S_ISDIR(st.st_mode):
                    mf_dirs.append([rel, st.st_dev, st.st_ino])
                else:
                    mf_files.append([rel, st.st_blocks * 512, st.st_dev, st.st_ino, stat.S_IFMT(st.st_mode)])
            rst = item_root.lstat()
            mf_dirs.append(["", rst.st_dev, rst.st_ino])
            return mf_files, mf_dirs

        # (c) Multi-leftover continuation (tracked staged_item + item) keeps q_dir in occupancy
        # scan even after leftover 1 finishes, refusing leftover 2 if re-occupied.
        c_ml = self.unpacked("v27-multi")
        q_dir2 = self.report_dir / ".quarantine" / "rel-ml"
        q_dir2.mkdir(parents=True, mode=0o700)
        q_item2 = q_dir2 / scratch.QUARANTINE_ITEM_NAME
        c_ml.rename(q_item2)
        u_file = q_dir2 / ".u-tracked1"
        (q_item2 / "README.md").rename(u_file)
        u_st = u_file.lstat()
        ml_files, ml_dirs = manifest_for(q_item2)
        ml_files.append(["README.md", u_st.st_blocks * 512, u_st.st_dev, u_st.st_ino, stat.S_IFMT(u_st.st_mode)])
        p_st2, q_st2, qi_st2 = c_ml.parent.lstat(), q_dir2.lstat(), q_item2.lstat()
        pend.write_text(json.dumps({
            "version": 2, "stage": "deleting", "id": "rel-ml", "name": f"tmp/{c_ml.name}",
            "checkout": "entry", "root": str(c_ml),
            "root_identity": [qi_st2.st_dev, qi_st2.st_ino], "root_is_dir": True,
            "root_parent_identity": [p_st2.st_dev, p_st2.st_ino],
            "quarantine_dir": str(q_dir2), "quarantine_dir_identity": [q_st2.st_dev, q_st2.st_ino],
            "quarantine_name": scratch.QUARANTINE_ITEM_NAME,
            "quarantined_identity": [qi_st2.st_dev, qi_st2.st_ino],
            "staged_item": [u_file.name, "", "README.md", [u_st.st_dev, u_st.st_ino], False],
            "kept_files": 0, "files": ml_files, "dirs": ml_dirs, "evidence": {},
        }), encoding="utf-8")
        sw_ml = self.make(hours=999)
        sw_ml.report_dir = self.report_dir
        real_del_ml = sw_ml._delete_quarantined_contents
        occ_added = [False]

        def inject_occ_between(release, entry, q_d, q_fd, q_dir_id, orig_root, root_is_dir, *args, item_name="", **kwargs):
            res = real_del_ml(release, entry, q_d, q_fd, q_dir_id, orig_root, root_is_dir, *args, item_name=item_name, **kwargs)
            if item_name == u_file.name and not occ_added[0]:
                occ_added[0] = True
                self.process(991, cwd=q_item2)
            return res

        sw_ml._delete_quarantined_contents = inject_occ_between
        sw_ml._entries()
        sw_ml._refresh_truth()
        sw_ml.recover_release()
        self.assertTrue(occ_added[0])
        self.assertTrue(q_item2.exists())
        self.assertTrue(pend.exists())
        subprocess.run(["rm", "-rf", str(self.proc / "991")], check=True)

        # (d) Partial continuation audit write failure must NOT set settled_before_exit=True.
        pend_obj = json.loads(pend.read_text(encoding="utf-8"))
        pend_obj["settled_before_exit"] = False
        pend.write_text(json.dumps(pend_obj), encoding="utf-8")
        sw_af = self.make(hours=999)
        sw_af.report_dir = self.report_dir
        calls = [0]

        def fail_partial_book(row):
            calls[0] += 1
            return False

        def partial_del(release, *args, **kwargs):
            release.files = 1
            return "out_of_time"

        sw_af._delete_quarantined_contents = partial_del
        sw_af._book = fail_partial_book
        sw_af._entries()
        sw_af._refresh_truth()
        sw_af.recover_release()
        self.assertGreaterEqual(calls[0], 1)
        self.assertFalse(json.loads(pend.read_text(encoding="utf-8")).get("settled_before_exit"))
        self.assertTrue(any("audit log cannot be written" in e for e in sw_af.errors))
        subprocess.run(["rm", "-rf", str(q_dir2)], check=True)
        pend.unlink()

        # (e) Restore destination occupied (EEXIST) preserves foreign item and pending.
        c_rd = self.unpacked("v27-restore-col")
        q_dir3 = self.report_dir / ".quarantine" / "rel-rd"
        q_dir3.mkdir(parents=True, mode=0o700)
        q_item3 = q_dir3 / scratch.QUARANTINE_ITEM_NAME
        c_rd.rename(q_item3)
        c_rd.mkdir()
        (c_rd / "new.txt").write_text("FOREIGN DEST\n", encoding="utf-8")
        p_st3, q_st3, qi_st3 = c_rd.parent.lstat(), q_dir3.lstat(), q_item3.lstat()
        pend.write_text(json.dumps({
            "version": 2, "stage": "restore_failed", "id": "rel-rd", "name": f"tmp/{c_rd.name}",
            "checkout": "entry", "root": str(c_rd),
            "root_identity": [qi_st3.st_dev, qi_st3.st_ino], "root_is_dir": True,
            "root_parent_identity": [p_st3.st_dev, p_st3.st_ino],
            "quarantine_dir": str(q_dir3), "quarantine_dir_identity": [q_st3.st_dev, q_st3.st_ino],
            "quarantine_name": scratch.QUARANTINE_ITEM_NAME,
            "quarantined_identity": [qi_st3.st_dev, qi_st3.st_ino],
            "kept_files": 0, "files": [], "dirs": [], "evidence": {},
        }), encoding="utf-8")
        sw_rd = self.make(hours=999)
        sw_rd.report_dir = self.report_dir
        sw_rd._entries()
        sw_rd._refresh_truth()
        sw_rd.recover_release()
        self.assertEqual((c_rd / "new.txt").read_text(encoding="utf-8"), "FOREIGN DEST\n")
        self.assertTrue(q_item3.exists())
        self.assertTrue(pend.exists())

    def test_v27_3_cross_round_20k_resumable_reval_inplace_mod_and_budget_expiry(self) -> None:
        # (a) Budget-expired cached row is NEVER reported as exact current-round value.
        item = self.root / "cached-exp"
        item.mkdir()
        (item / "a.txt").write_text("real\n", encoding="utf-8")
        sw_exp = self.make(apply=True)
        sw_exp.listing_seconds = 0.0
        sw_exp.report_dir = self.report_dir
        now_ts = time.time()
        sw_exp.progress["measured"][str(item)] = {
            "at": now_ts, "attempted_at": now_ts, "measured_at": now_ts,
            "because": "owner_unknown",
            "rows": [{"path": "tmp/cached-exp", "because": "owner_unknown", "files": 999, "bytes": 999, "allocated_bytes": 999, "apparent_bytes": 999}],
            "snapshot": {"root_identity": [0, 0, 0], "root_sig": [0] * 6, "dir_sigs": {}, "chunk_sigs": [], "file_sigs": {}, "git_meta_sigs": {}, "cacheable": True, "sigs_complete": True},
        }
        sw_exp.survivors = [scratch.Entry("tmp", item, "tmp/cached-exp", {item: "owner_unknown"})]
        sw_exp._list_survivors()
        self.assertIsNone(sw_exp.listing[0]["files"])
        self.assertFalse(sw_exp.kept_list["reconciliation"]["complete"])
        item.joinpath("a.txt").unlink()
        item.rmdir()

        # (b) >20,000 files across 3+ rounds with persistent cursor, resumable reval_pos,
        # in-place modification detection, and final exact match against fresh inventory.
        huge = self.root / "huge-v27"
        huge.mkdir()
        try:
            for d in range(20):
                sub = huge / f"d{d:02d}"
                sub.mkdir()
                for f in range(1001):
                    (sub / f"f{f:04d}").touch()
            entry = scratch.Entry("tmp", huge, f"tmp/{huge.name}", {huge: "owner_unknown"})
            sw1 = self.make(apply=True, listing_seconds=120.0)
            sw1.report_dir = self.report_dir
            rows_full, _v, snap = sw1._measure(entry, time.monotonic() + 120.0)
            self.assertIsNotNone(rows_full)
            self.assertEqual(rows_full[0]["files"], 20020)
            self.assertTrue(snap["cacheable"])
            self.assertTrue(snap["sigs_complete"])
            self.assertGreaterEqual(len(snap["chunk_sigs"]), 80)

            # Force timeout during cursor revalidation -> reval_pos advances without resetting to 0.
            snap["reval_pos"] = 20
            res_timeout = sw1._snapshot_valid(huge, snap, deadline=time.monotonic() - 0.01, for_cursor=True)
            self.assertIsNone(res_timeout)
            self.assertEqual(snap["reval_pos"], 20)

            # In-place edit on file past 20,000 invalidates snapshot immediately.
            target = huge / "d19" / "f1000"
            target.write_text("modified-past-20k\n", encoding="utf-8")
            self.assertFalse(sw1._snapshot_valid(huge, snap, deadline=time.monotonic() + 30.0, for_cursor=True))
            self.assertEqual(snap["reval_pos"], 0)

            # Fresh full re-measure matches item-for-item (20,020 files, exact updated byte total).
            rows_after, _v2, snap_after = sw1._measure(entry, time.monotonic() + 120.0)
            self.assertIsNotNone(rows_after)
            self.assertEqual(rows_after[0]["files"], 20020)
            self.assertEqual(rows_after[0]["apparent_bytes"], len("modified-past-20k\n"))
            self.assertTrue(sw1._snapshot_valid(huge, snap_after, deadline=time.monotonic() + 30.0, for_cursor=False))

            # (c) Linked worktree git_meta_sigs bound BEFORE Stage 1.
            wt = self.runs / "claude-v27-wt" / "wt"
            self.receipt("claude-v27-wt")
            wt.parent.mkdir(parents=True, exist_ok=True)
            git(self.repo, "worktree", "add", "-q", "-b", "task/T-V27-META", str(wt))
            sw_wt = self.make(apply=False, listing_seconds=60.0)
            real_gs = sw_wt._git_state
            seen_bound = [False]

            def check_bound_before_gs(root_p, **kwargs):
                seen_bound[0] = bool(sw_wt._git_meta_signatures([root_p])[1])
                return real_gs(root_p, **kwargs)

            sw_wt._git_state = check_bound_before_gs
            wt_entry = scratch.Entry("run", wt.parent, f"run/{wt.parent.name}", {wt.parent: "worktree"})
            rows_wt, _vw, snap_wt = sw_wt._measure(wt_entry, time.monotonic() + 60.0)
            self.assertTrue(seen_bound[0])
            self.assertTrue(snap_wt["git_meta_sigs"])
            (wt / "staged-v27.txt").write_text("s\n", encoding="utf-8")
            git(wt, "add", "staged-v27.txt")
            self.assertFalse(sw_wt._snapshot_valid(wt.parent, snap_wt))
            self.assertIsNotNone(rows_wt)
        finally:
            subprocess.run(["rm", "-rf", str(huge)], check=True)

    def test_v27_4_quarantine_in_kept_list_apply_failures_preserve_pointer_and_verify_publications(self) -> None:
        self.report_dir.mkdir(parents=True, exist_ok=True)
        v5_orig = self.report_dir / "last-kept.jsonl"
        v5_bytes = b'{"v5":true,"rows":6768}\n'
        v5_orig.write_bytes(v5_bytes)

        # Round 1: successful publish.
        self.assertEqual(self.cycle(hours=999), 0)
        good_ptr, good_raw = scratch.read_latest_publication(self.report_dir)
        good_run_id = good_ptr["run_id"]

        # Unresolved quarantined pending is listed in kept list and marks complete=False.
        c_q = self.unpacked("v27-kept-q")
        q_dir = self.report_dir / ".quarantine" / "rel-kq"
        q_dir.mkdir(parents=True, mode=0o700)
        q_item = q_dir / scratch.QUARANTINE_ITEM_NAME
        c_q.rename(q_item)
        p_st, q_st, qi_st = c_q.parent.lstat(), q_dir.lstat(), q_item.lstat()
        pend = self.report_dir / "release-pending.json"
        pend.write_text(json.dumps({
            "version": 2, "stage": "deleting", "id": "rel-kq", "name": f"tmp/{c_q.name}",
            "checkout": "entry", "root": str(c_q),
            "root_identity": [qi_st.st_dev, qi_st.st_ino], "root_is_dir": True,
            "root_parent_identity": [p_st.st_dev, p_st.st_ino],
            "quarantine_dir": str(q_dir), "quarantine_dir_identity": [q_st.st_dev, q_st.st_ino],
            "quarantine_name": scratch.QUARANTINE_ITEM_NAME,
            "quarantined_identity": [qi_st.st_dev, qi_st.st_ino],
            "settled_before_exit": True, "kept_files": 0, "files": [], "dirs": [], "evidence": {},
        }), encoding="utf-8")
        sw_q = self.make(apply=True, listing_seconds=30.0)
        sw_q.report_dir = self.report_dir
        sw_q.survivors = []
        sw_q._list_survivors()
        recon_q = sw_q.kept_list["reconciliation"]
        self.assertEqual(recon_q["quarantine_pending_items"], 1)
        self.assertGreater(recon_q["quarantine_pending_bytes"], 0)
        self.assertEqual(recon_q["reclaimed_unknown_items"], 1)
        self.assertFalse(recon_q["complete"])
        self.assertTrue(any(r.get("because") == "quarantine_pending" for r in sw_q.listing))

        # Round 2: --apply fails with corrupt ai-status.json -> last-report.json MUST remain untouched!
        good_ptr2, good_raw2 = scratch.read_latest_publication(self.report_dir)
        saved_status = (self.repo / "ai-status.json").read_text(encoding="utf-8")
        (self.repo / "ai-status.json").write_text("{corrupt", encoding="utf-8")
        try:
            self.assertEqual(self.cycle(hours=999), 1)
        finally:
            (self.repo / "ai-status.json").write_text(saved_status, encoding="utf-8")
        self.assertTrue((self.report_dir / "last-error-report.json").exists())
        after_ptr, after_raw = scratch.read_latest_publication(self.report_dir)
        self.assertEqual(after_ptr["run_id"], good_ptr2["run_id"])
        self.assertEqual(after_raw, good_raw2)
        self.assertTrue(pend.exists())

        # Official publication audit verifies latest pair, all round pairs, and v5 original.
        audit = scratch.verify_publications(self.report_dir)
        self.assertEqual(audit["latest_run_id"], good_ptr2["run_id"])
        self.assertGreaterEqual(len(audit["rounds"]), 2)
        self.assertTrue(any(r["run_id"] == good_run_id for r in audit["rounds"]))
        self.assertTrue(audit["historical"]["last-kept.jsonl"]["exists"])
        self.assertEqual(audit["historical"]["last-kept.jsonl"]["sha256"], hashlib.sha256(v5_bytes).hexdigest())
        subprocess.run(["rm", "-rf", str(q_dir)], check=True)
        pend.unlink()

    def test_v27_6_tmp_only_mount_pressure_alerts_and_prioritizes_tmp_entries(self) -> None:
        tmp_dev, run_dev, root_dev = 9101, 9102, 9103
        real_stat = os.stat
        tmp_str = str(self.root)
        run_str = str(self.runs)

        def fake_stat(path, *args, **kwargs):
            st = real_stat(path, *args, **kwargs)
            p = os.path.normpath(os.fspath(path))
            dev = root_dev
            if p == tmp_str or p.startswith(f"{tmp_str}/"):
                dev = tmp_dev
            elif p == run_str or p.startswith(f"{run_str}/"):
                dev = run_dev
            return os.stat_result((st.st_mode, st.st_ino, dev, *st[3:]))

        def tmp_high_used(path: Path) -> float:
            p = str(path)
            return 88.0 if (p == tmp_str or p.startswith(f"{tmp_str}/")) else 20.0

        state: dict = {"worker_scratch_cleanup": {}}
        with mock.patch.object(scratch.os, "stat", side_effect=fake_stat), \
             mock.patch.object(scratch, "_disk_used_percent", side_effect=tmp_high_used), \
             mock.patch.object(scratch, "_start_sweep", return_value=True) as m_start:
            scratch.maintain_worker_scratch(self.config, state)
        self.assertTrue(m_start.call_args.kwargs.get("pressure"))
        self.assertEqual(m_start.call_args.kwargs.get("pressured_places"), ["tmp"])
        self.assertIn("disk_pressure", state["worker_scratch_cleanup"])
        self.assertEqual(state["worker_scratch_cleanup"]["disk_pressure"]["pressured_places"], ["tmp"])

        # Sweep._entries prioritizes tmp ahead of run when pressured_places={"tmp"}.
        tmp_e = self.entry("tmp-first", self.root)
        run_e = self.entry("run-second", self.runs)
        sw = scratch.Sweep(
            scratch.worker_scratch_cleanup_settings(self.config),
            repo_root=self.repo, run_root=self.runs,
            state_file=self.repo / ".orchestrator/state.json",
            status_file=self.repo / "ai-status.json",
            pressure=True, pressured_places=("tmp",), proc=self.proc,
        )
        ordered = sw._entries()
        self.assertLess(
            [p for _pl, p in ordered].index(tmp_e),
            [p for _pl, p in ordered].index(run_e),
        )


class V10RegressionTests(CheckoutCase):
    """Ruling v30 regressions covering all 6 defect groups:
    1. Honest formal parent-child topology, distinct-UID positive control, and real Barrier(2) races.
    2. Strict recursive pending manifest binding, post-restore verification, rmdir failure & unreachable q_dir.
    3. Real 3-round formal Sweep across >20,000 files with chunk edit detection, single-file stat failure, and resumable reval.
    4. Formal --apply audit failure exit 1 preserving last-report.json + quarantine apparent/allocated/hardlink/submount/unreadable.
    6. Cross-round pressure-first ordering with visited history, independent tmp/run/ROOT alerts, and anti-starvation.
    """

    def setUp(self) -> None:
        super().setUp()
        self.truth()

    @staticmethod
    def _manifest_for(item_root: Path) -> tuple[list[list], list[list]]:
        mf_files: list[list] = []
        mf_dirs: list[list] = []
        for p in sorted(item_root.rglob("*")):
            rel = str(p.relative_to(item_root))
            st = p.lstat()
            if stat.S_ISDIR(st.st_mode):
                mf_dirs.append([rel, st.st_dev, st.st_ino])
            else:
                mf_files.append([rel, st.st_blocks * 512, st.st_dev, st.st_ino, stat.S_IFMT(st.st_mode)])
        rst = item_root.lstat()
        mf_dirs.append(["", rst.st_dev, rst.st_ino])
        return mf_files, mf_dirs

    def _write_deleting_pending(self, rel_id: str, orig_root: Path, q_dir: Path, q_item: Path, *, mf_files=None, mf_dirs=None) -> Path:
        p_st, q_st, qi_st = orig_root.parent.lstat(), q_dir.lstat(), q_item.lstat()
        if mf_files is None or mf_dirs is None:
            mf_files, mf_dirs = self._manifest_for(q_item)
        pend = self.report_dir / "release-pending.json"
        pend.parent.mkdir(parents=True, exist_ok=True)
        pend.write_text(json.dumps({
            "version": 2, "stage": "deleting", "id": rel_id, "name": f"tmp/{orig_root.name}",
            "checkout": "entry", "root": str(orig_root),
            "root_identity": [qi_st.st_dev, qi_st.st_ino], "root_is_dir": True,
            "root_parent_identity": [p_st.st_dev, p_st.st_ino],
            "quarantine_dir": str(q_dir), "quarantine_dir_identity": [q_st.st_dev, q_st.st_ino],
            "quarantine_name": scratch.QUARANTINE_ITEM_NAME,
            "quarantined_identity": [qi_st.st_dev, qi_st.st_ino],
            "kept_files": 0, "files": mf_files, "dirs": mf_dirs, "evidence": {},
        }), encoding="utf-8")
        return pend

    def test_v30_1_real_barrier_cwd_swap_and_samelen_lease_break(self) -> None:
        # Real Barrier(2) same-length mtime-preserving rewrite delivered via F_SETLEASE/SIGURG.
        root = self.unpacked("v30-samelen")
        target = root / "README.md"
        orig = target.read_bytes()
        unsaved = b"Z" * (len(orig) - 1) + b"\n"
        self.assertEqual(len(orig), len(unsaved))
        sw = self.make(hours=999)
        sw.report_dir = self.report_dir
        enter_b = threading.Barrier(2, timeout=5.0)
        done_b = threading.Barrier(2, timeout=5.0)
        rewritten = [False]
        errors: list[BaseException] = []

        def rewriter(q_target: Path) -> None:
            try:
                enter_b.wait()
                st = q_target.lstat()
                with q_target.open("r+b") as fh:
                    fh.seek(0)
                    fh.write(unsaved)
                    fh.flush()
                os.utime(q_target, ns=(st.st_atime_ns, st.st_mtime_ns))
            except BaseException as exc:
                errors.append(exc)
            finally:
                with contextlib.suppress(threading.BrokenBarrierError):
                    done_b.wait()

        real_del = sw._delete_quarantined_contents

        def hook_del(release, entry, q_dir, q_fd, q_dir_id, orig_root, root_is_dir, *args, **kwargs):
            if not rewritten[0]:
                rewritten[0] = True
                t = threading.Thread(target=rewriter, args=(q_dir / scratch.QUARANTINE_ITEM_NAME / "README.md",), daemon=True)
                t.start()
                enter_b.wait()
                done_b.wait()
                t.join(timeout=5.0)
            return real_del(release, entry, q_dir, q_fd, q_dir_id, orig_root, root_is_dir, *args, **kwargs)

        sw._delete_quarantined_contents = hook_del
        self.offset = 999 * 3600.0
        rep = sw.run()
        self.assertEqual(errors, [])
        self.assertTrue(rewritten[0])
        self.assertEqual(rep["bytes"], 0)
        self.assertEqual(target.read_bytes(), unsaved)
        self.assertFalse((self.report_dir / "release-pending.json").exists())

        # Real Barrier(2) name-swap check on first leaf (README.md): zero bytes deleted and foreign inode survives.
        self.unpacked("v30-swap")
        foreign = self.repo.parent / "v30-foreign.txt"
        foreign.write_text("FOREIGN-V30\n", encoding="utf-8")
        foreign_ino = foreign.lstat().st_ino
        sw2 = self.make(hours=999)
        sw2.report_dir = self.report_dir
        swapped = [False]
        enter_s = threading.Barrier(2, timeout=5.0)
        done_s = threading.Barrier(2, timeout=5.0)
        real_ref = sw2._refusal

        def swapper(q_item: Path) -> None:
            try:
                enter_s.wait()
                src_f = q_item / "README.md"
                saved = self.repo.parent / "v30-saved-readme.md"
                src_f.rename(saved)
                foreign.rename(src_f)
            except BaseException as exc:
                errors.append(exc)
            finally:
                with contextlib.suppress(threading.BrokenBarrierError):
                    done_s.wait()

        def hook_ref(*args, **kwargs):
            rel = sw2._release
            if not swapped[0] and rel is not None and rel.stage == "deleting" and rel.quarantine_dir is not None:
                swapped[0] = True
                t = threading.Thread(target=swapper, args=(rel.quarantine_dir / scratch.QUARANTINE_ITEM_NAME,), daemon=True)
                t.start()
                enter_s.wait()
                done_s.wait()
                t.join(timeout=5.0)
            return real_ref(*args, **kwargs)

        sw2._refusal = hook_ref
        rep2 = sw2.run()
        self.assertEqual(errors, [])
        self.assertTrue(swapped[0])
        self.assertEqual(rep2["bytes"], 0)
        self.assertIn(foreign_ino, {p.lstat().st_ino for p in self.repo.parent.rglob("*")})

        # Real Barrier(2) cwd injection right after quarantine: child stays alive with cwd inside
        # q_item, sweep refuses with in_use, deletes 0 bytes, and restores root_cwd intact.
        root_cwd = self.unpacked("v30-cwd")
        before_cwd = files_in(root_cwd)
        sw3 = self.make(hours=999)
        sw3.report_dir = self.report_dir
        cwd_injected = [False]
        enter_c = threading.Barrier(2, timeout=5.0)
        done_c = threading.Barrier(2, timeout=5.0)
        child_holder: list[subprocess.Popen] = []
        ready_c = self.repo.parent / "v30-cwd.ready"
        real_ref3 = sw3._refusal

        def cwd_attacher(q_item: Path) -> None:
            try:
                enter_c.wait()
                p = subprocess.Popen(
                    [sys.executable, "-c", f"import pathlib, sys; pathlib.Path({str(ready_c)!r}).write_text('1'); sys.stdin.read()"],
                    cwd=str(q_item), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                child_holder.append(p)
                dl = time.monotonic() + 5.0
                while not ready_c.exists() and time.monotonic() < dl:
                    time.sleep(0.01)
                self.process(930, cwd=q_item)
            except BaseException as exc:
                errors.append(exc)
            finally:
                with contextlib.suppress(threading.BrokenBarrierError):
                    done_c.wait()

        def hook_ref3(*args, **kwargs):
            rel = sw3._release
            if not cwd_injected[0] and rel is not None and rel.stage == "deleting" and rel.quarantine_dir is not None:
                cwd_injected[0] = True
                t = threading.Thread(target=cwd_attacher, args=(rel.quarantine_dir / scratch.QUARANTINE_ITEM_NAME,), daemon=True)
                t.start()
                enter_c.wait()
                done_c.wait()
                t.join(timeout=5.0)
            return real_ref3(*args, **kwargs)

        sw3._refusal = hook_ref3
        try:
            rep3 = sw3.run()
        finally:
            for p in child_holder:
                if p.stdin:
                    p.stdin.close()
                p.terminate()
                p.wait(timeout=5)
            subprocess.run(["rm", "-rf", str(self.proc / "930")], check=True)
        self.assertEqual(errors, [])
        self.assertTrue(cwd_injected[0])
        self.assertEqual(rep3["bytes"], 0)
        self.assertGreaterEqual(rep3["kept"].get("in_use", 0), 1)
        self.assertEqual(files_in(root_cwd), before_cwd)

    def test_v30_2_nested_untracked_swapped_rmdir_fail_and_unreachable_preserve_pending(self) -> None:
        for case in ("extra_pub_file", "extra_empty_dir", "swapped_file", "nested_u_name"):
            with self.subTest(case=case):
                c = self.unpacked(f"v30-n-{case}")
                indep = self.unpacked(f"v30-ind-{case}")
                q_dir = self.report_dir / ".quarantine" / f"rel-n-{case}"
                q_dir.mkdir(parents=True, mode=0o700)
                q_item = q_dir / scratch.QUARANTINE_ITEM_NAME
                c.rename(q_item)
                mf_files, mf_dirs = self._manifest_for(q_item)
                if case == "extra_pub_file":
                    injected = q_item / "extra_pub.md"
                    injected.write_bytes((self.repo / "README.md").read_bytes())
                elif case == "extra_empty_dir":
                    injected = q_item / "extra_empty"
                    injected.mkdir()
                elif case == "swapped_file":
                    orig_f = q_item / "README.md"
                    saved_orig = self.repo.parent / "v30-saved-orig-readme"
                    orig_f.rename(saved_orig)  # keep original inode alive so replacement gets a distinct inode
                    injected = orig_f
                    injected.write_bytes((self.repo / "README.md").read_bytes())
                else:
                    injected = q_item / ".u-nested-evil"
                    injected.write_bytes((self.repo / "README.md").read_bytes())
                pend = self._write_deleting_pending(f"rel-n-{case}", c, q_dir, q_item, mf_files=mf_files, mf_dirs=mf_dirs)
                self.offset = 999 * 3600.0
                sw = self.make(hours=999)
                sw.report_dir = self.report_dir
                sw.run()
                self.assertTrue(pend.exists())
                self.assertTrue(injected.exists())
                self.assertFalse(indep.exists())  # Independent safe candidate progressed!
                subprocess.run(["rm", "-rf", str(q_dir)], check=True)
                pend.unlink()

        # rmdir failure on restore preserves pending.
        c_rm = self.unpacked("v30-rmdir-fail")
        q_rm = self.report_dir / ".quarantine" / "rel-rmdir"
        q_rm.mkdir(parents=True, mode=0o700)
        qi_rm = q_rm / scratch.QUARANTINE_ITEM_NAME
        c_rm.rename(qi_rm)
        pend = self._write_deleting_pending("rel-rmdir", c_rm, q_rm, qi_rm)
        pdata = json.loads(pend.read_text(encoding="utf-8"))
        pdata["stage"] = "quarantined"
        pend.write_text(json.dumps(pdata), encoding="utf-8")
        real_rmdir = os.rmdir

        def fail_q_rm(p, *a, **kw):
            if Path(p) == q_rm or (str(p) == q_rm.name and kw.get("dir_fd") is not None):
                raise OSError(errno.EIO, "rmdir failed")
            return real_rmdir(p, *a, **kw)

        sw_rm = self.make(hours=999)
        sw_rm.report_dir = self.report_dir
        with mock.patch.object(scratch.os, "rmdir", side_effect=fail_q_rm):
            sw_rm._entries()
            sw_rm._refresh_truth()
            sw_rm.recover_release()
        self.assertTrue(pend.exists())
        self.assertTrue(q_rm.exists())
        self.assertTrue(c_rm.exists())
        subprocess.run(["rm", "-rf", str(q_rm), str(c_rm)], check=True)
        pend.unlink()

        # Unreachable quarantine dir and missing unbooked q_dir in deleting preserve pending.
        c_unr = self.unpacked("v30-unreach")
        q_unr = self.report_dir / ".quarantine" / "rel-unreach"
        q_unr.mkdir(parents=True, mode=0o700)
        qi_unr = q_unr / scratch.QUARANTINE_ITEM_NAME
        c_unr.rename(qi_unr)
        pend = self._write_deleting_pending("rel-unreach", c_unr, q_unr, qi_unr)
        real_lstat = os.lstat

        def eacces_lstat(p, *a, **kw):
            if Path(p) == q_unr:
                raise PermissionError(errno.EACCES, "unreachable")
            return real_lstat(p, *a, **kw)

        sw_unr = self.make(hours=999)
        sw_unr.report_dir = self.report_dir
        with mock.patch.object(scratch.os, "lstat", side_effect=eacces_lstat):
            sw_unr._entries()
            sw_unr._refresh_truth()
            sw_unr.recover_release()
        self.assertTrue(pend.exists())
        subprocess.run(["rm", "-rf", str(q_unr)], check=True)
        pend.unlink()

        # Missing unbooked q_dir in deleting stage preserves pending.
        c_miss = self.root / "v30-miss"
        q_miss = self.report_dir / ".quarantine" / "rel-miss-unbooked"
        p_st = c_miss.parent.lstat()
        pend.write_text(json.dumps({
            "version": 2, "stage": "deleting", "id": "rel-miss-unbooked", "name": f"tmp/{c_miss.name}",
            "checkout": "entry", "root": str(c_miss),
            "root_identity": [1, 2], "root_is_dir": True,
            "root_parent_identity": [p_st.st_dev, p_st.st_ino],
            "quarantine_dir": str(q_miss), "quarantine_dir_identity": [1, 3],
            "quarantine_name": scratch.QUARANTINE_ITEM_NAME,
            "quarantined_identity": [1, 2],
            "settled_before_exit": True,
            "kept_files": 0, "files": [], "dirs": [["", 1, 2]], "evidence": {},
        }), encoding="utf-8")
        sw_miss = self.make(hours=999)
        sw_miss.report_dir = self.report_dir
        sw_miss._entries()
        sw_miss._refresh_truth()
        sw_miss.recover_release()
        self.assertTrue(pend.exists())
        pend.unlink()

        # Post-restore destination identity mismatch fails _put_back cleanly.
        c_bad_dst = self.unpacked("v30-post-restore")
        q_pr = self.report_dir / ".quarantine" / "rel-pr"
        q_pr.mkdir(parents=True, mode=0o700)
        qi_pr = q_pr / scratch.QUARANTINE_ITEM_NAME
        c_bad_dst.rename(qi_pr)
        pfd = os.open(c_bad_dst.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        qfd = os.open(q_pr, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            q_st_pr = qi_pr.lstat()
            sw_pr = self.make(hours=999)
            real_os_stat = os.stat
            calls = [0]

            def spoof_dst_stat(p, *a, dir_fd=None, follow_symlinks=True, **kw):
                st = real_os_stat(p, *a, dir_fd=dir_fd, follow_symlinks=follow_symlinks, **kw)
                if p == c_bad_dst.name and dir_fd == pfd:
                    calls[0] += 1
                    return os.stat_result((st.st_mode, st.st_ino + 99999, st.st_dev, *st[3:]))
                return st

            with mock.patch.object(scratch.os, "stat", side_effect=spoof_dst_stat):
                ok = sw_pr._put_back(
                    scratch.QUARANTINE_ITEM_NAME, c_bad_dst, pfd,
                    src_dir_fd=qfd,
                    expected_identity=(q_st_pr.st_dev, q_st_pr.st_ino),
                    expected_is_dir=True,
                )
            self.assertFalse(ok)
            self.assertGreaterEqual(calls[0], 1)
        finally:
            os.close(qfd)
            os.close(pfd)
            subprocess.run(["rm", "-rf", str(q_pr), str(c_bad_dst)], check=True)

    def test_v30_3_formal_three_round_20k_cursor_chunk_edit_and_stat_failure(self) -> None:
        huge = self.root / "huge-v30"
        huge.mkdir()
        try:
            for d in range(20):
                sub = huge / f"d{d:02d}"
                sub.mkdir()
                for f in range(1001):
                    (sub / f"f{f:04d}").write_bytes(b"a")
            # Control full scan baseline (pure read-only, must not seed progress.json).
            sw_ref = self.make(listing_seconds=120.0)
            sw_ref.apply = False
            sw_ref.report_dir = None
            sw_ref.run()
            ref_row = next(r for r in sw_ref.listing if r["path"] == f"tmp/{huge.name}")
            self.assertEqual(ref_row["files"], 20020)
            self.assertEqual(ref_row["apparent_bytes"], 20020)

            # Real 3-round formal Sweep using persisted progress.json (NO hand-filled cursor!).
            # Strictly increasing virtual clock forces Rounds 1 & 2 to truncate mid-walk
            # and persist a real resumable cursor; Round 3 finishes with real monotonic clock.
            rounds_rows = []
            progress_path = self.report_dir / "progress.json"
            for rnd in (1, 2, 3):
                sw = self.make(apply=True, listing_seconds=120.0)
                sw.report_dir = self.report_dir
                if rnd < 3:
                    vclock = [1000.0]

                    def tick_mono(vclock=vclock):
                        vclock[0] += 1.0
                        return vclock[0]

                    with mock.patch.object(scratch.time, "monotonic", side_effect=tick_mono):
                        sw.run()
                else:
                    sw.run()
                row = next(r for r in sw.listing if r["path"] == f"tmp/{huge.name}")
                rounds_rows.append(row)
                if rnd < 3:
                    self.assertIsNone(row["files"])
                    self.assertTrue(row.get("partial_scan"))
                    saved_prog = json.loads(progress_path.read_text(encoding="utf-8"))
                    cur = (saved_prog.get("measured") or {}).get(str(huge), {}).get("cursor")
                    self.assertIsInstance(cur, dict)
                    self.assertTrue(cur.get("cursor_resumable"))
                    self.assertTrue(cur.get("sigs_complete"))
            self.assertEqual(rounds_rows[-1]["files"], ref_row["files"])
            self.assertEqual(rounds_rows[-1]["apparent_bytes"], ref_row["apparent_bytes"])
            self.assertEqual(rounds_rows[-1]["allocated_bytes"], ref_row["allocated_bytes"])

            # Single-file stat failure invalidates snapshot/cursor and reports parent as unknown (None).
            sf_dir = self.root / "statfail-v30"
            sf_dir.mkdir()
            (sf_dir / "ok.txt").write_bytes(b"ok")
            (sf_dir / "gone.txt").write_bytes(b"gone")
            real_lstat = Path.lstat

            def fail_gone(p_self):
                if p_self.name == "gone.txt":
                    raise FileNotFoundError("vanished")
                return real_lstat(p_self)

            sw_sf = self.make(apply=False, listing_seconds=30.0)
            with mock.patch.object(Path, "lstat", fail_gone):
                rows_sf, _v, snap_sf = sw_sf._measure(
                    scratch.Entry("tmp", sf_dir, "tmp/statfail-v30", {sf_dir: "owner_unknown"}),
                    time.monotonic() + 30.0,
                )
            self.assertIsNone(rows_sf[0]["files"])
            self.assertTrue(rows_sf[0].get("partial_scan"))
            self.assertFalse(snap_sf["sigs_complete"])
            self.assertFalse(snap_sf["cursor_resumable"])
            subprocess.run(["rm", "-rf", str(sf_dir)], check=True)

            # Earlier chunk edit missed by partial reval_pos MUST be caught at completion
            # using a real cursor returned by _measure() (no hand-filled reasons_sig).
            chunks = self.root / "chunks-v30"
            chunks.mkdir()
            for i in range(600):
                (chunks / f"f{i:04d}.txt").write_bytes(b"b" * 10)
            sw_c = self.make(listing_seconds=30.0)
            sw_c.apply = False
            c_entry = scratch.Entry("tmp", chunks, "tmp/chunks-v30", {chunks: "owner_unknown"})
            cclock = [100.0]

            def ctick(cclock=cclock):
                cclock[0] += 1.0
                return cclock[0]

            with mock.patch.object(scratch.time, "monotonic", side_effect=ctick):
                _r1, _v1, cur_c = sw_c._measure(c_entry, cclock[0] + 3.0)
            self.assertIsNone(_r1)
            self.assertGreaterEqual(len(cur_c["chunk_sigs"]), 1)
            (chunks / "f0000.txt").write_bytes(b"CHANGED-CHUNK-0\n")
            cur_c["reval_pos"] = len(cur_c["chunk_sigs"])
            r_stale, _vs, next_cur = sw_c._measure(c_entry, time.monotonic() + 30.0, cur_c)
            self.assertIsNone(r_stale)
            self.assertIsNone(next_cur)
            # Clean rescan after invalidation matches full scan exact updated byte count (6006).
            r_fixed, _vf, _sf = sw_c._measure(c_entry, time.monotonic() + 30.0)
            self.assertEqual(r_fixed[0]["files"], 600)
            self.assertEqual(r_fixed[0]["apparent_bytes"], 6006)
            subprocess.run(["rm", "-rf", str(chunks)], check=True)
        finally:
            subprocess.run(["rm", "-rf", str(huge)], check=True)

    def test_v30_4_apply_audit_failure_and_quarantine_accounting(self) -> None:
        self.report_dir.mkdir(parents=True, exist_ok=True)
        # Round 1: establish valid publication pair.
        self.assertEqual(self.cycle(hours=999), 0)
        good_ptr, good_raw = scratch.read_latest_publication(self.report_dir)

        # Round 2: formal --apply with audit failure exits 1 and preserves last-report.json.
        self.unpacked("v30-audit-fail")
        self.assertEqual(self.cycle("sc.Sweep._append_log = lambda self, entry: False", hours=999), 1)
        self.assertTrue((self.report_dir / "last-error-report.json").exists())
        after_ptr, after_raw = scratch.read_latest_publication(self.report_dir)
        self.assertEqual(after_ptr["run_id"], good_ptr["run_id"])
        self.assertEqual(after_raw, good_raw)
        pending = self.report_dir / "release-pending.json"
        self.assertTrue(pending.exists())
        original_pending = pending.read_bytes()
        # No manual reconciliation: the next formal --apply must retain unbooked evidence.
        self.assertEqual(self.cycle(hours=999), 0)
        self.assertEqual(pending.read_bytes(), original_pending)
        self.assertFalse(any(not row.get("partial") for row in self.rows()))

        # Quarantine accounting: sparse file (apparent != allocated), hardlink dedup, submount, unreadable orphan base.
        q_acc = self.report_dir / ".quarantine" / "rel-v30-acc"
        q_acc.mkdir(parents=True, mode=0o700)
        sp = q_acc / "sparse.bin"
        with sp.open("wb") as fh:
            fh.truncate(1024 * 1024)
        hl1 = q_acc / "hl1.bin"
        hl1.write_bytes(b"H" * 8192)
        os.link(hl1, q_acc / "hl2.bin")
        sub = q_acc / "submnt"
        sub.mkdir()
        (sub / "hidden.bin").write_bytes(b"S" * 4096)

        sw_acc = self.make(apply=True, listing_seconds=30.0)
        sw_acc.report_dir = self.report_dir
        real_scandir = os.scandir

        def scandir_fail_run(p):
            if Path(p) == self.runs:
                raise PermissionError(errno.EACCES, "unreadable run root")
            return real_scandir(p)

        with mock.patch.object(scratch._MOUNTS, "points", return_value=["/", str(sub)]), \
             mock.patch.object(scratch.os, "scandir", side_effect=scandir_fail_run):
            sw_acc._collect_pending_quarantine_rows(time.monotonic() + 30.0, set())
        q_row = next(r for r in sw_acc.listing if r.get("entry") == "rel-v30-acc")
        self.assertEqual(q_row["apparent_bytes"], 1024 * 1024 + 8192 * 2)
        self.assertEqual(q_row["allocated_bytes"], hl1.lstat().st_blocks * 512)
        self.assertEqual(q_row["hardlink_duplicates"], 1)
        self.assertEqual(q_row["submounts_excluded"], 1)
        self.assertTrue(any(r.get("submount_excluded") for r in sw_acc.listing))
        self.assertTrue(any(r.get("pending_stage") == "orphan_unreadable" and r.get("unreadable") for r in sw_acc.listing))
        subprocess.run(["rm", "-rf", str(q_acc)], check=True)

    def test_v41_empty_quarantine_requires_audit_and_final_identity(self) -> None:
        for fault in ("unbooked", "missing", "swap", "occupied", "isolation", "rmdir", "filled", "complete", "continued", "missing_complete"):
            with self.subTest(fault=fault):
                root = self.entry("empty-" + fault)
                q_dir = self.report_dir / ".quarantine" / ("empty-" + fault)
                q_dir.mkdir(mode=0o700, parents=True)
                item = q_dir / scratch.QUARANTINE_ITEM_NAME
                root.rename(item)
                pending = self._write_deleting_pending("empty-" + fault, root, q_dir, item)
                (item / "file").unlink()
                item.rmdir()
                sw = self.make()
                sw.report_dir = self.report_dir
                if fault not in {"unbooked", "missing"}:
                    self.assertTrue(sw._append_log({"id": "empty-" + fault, "name": "test", "checkout": "entry", "bytes": 128, "partial": fault == "continued"}))
                if fault == "continued":
                    self.assertTrue(sw._append_log({"id": "continuation", "continued_from": "empty-" + fault, "bytes": 64}))
                if fault == "filled":
                    (q_dir / "unknown").write_text("preserve me", encoding="utf-8")
                if fault in {"missing", "missing_complete"}:
                    q_dir.rmdir()
                real_listdir, real_rmdir = os.listdir, os.rmdir
                changed = []

                def listdir(path, real_listdir=real_listdir, q_dir=q_dir, changed=changed, fault=fault):
                    result = real_listdir(path)
                    if isinstance(path, int) and os.fstat(path).st_ino == q_dir.lstat().st_ino and not changed:
                        changed.append(True)
                        if fault == "swap":
                            q_dir.rename(q_dir.with_name(q_dir.name + "-original"))
                            q_dir.mkdir(mode=0o700)
                    return result

                def rmdir(path, *args, fault=fault, real_rmdir=real_rmdir, **kwargs):
                    if fault == "rmdir":
                        raise OSError(errno.EIO, "injected")
                    return real_rmdir(path, *args, **kwargs)

                with mock.patch.object(scratch.os, "listdir", side_effect=listdir), \
                     mock.patch.object(scratch.os, "rmdir", side_effect=rmdir), \
                     mock.patch.object(sw, "busy", return_value={"__quarantine__"} if fault == "occupied" else set()), \
                     mock.patch.object(sw, "_mutation_isolation_refusal", return_value="unisolated_same_uid" if fault == "isolation" else None):
                    sw.recover_release()
                if fault in {"complete", "continued", "missing_complete"}:
                    self.assertFalse(pending.exists())
                    self.assertFalse(q_dir.exists())
                    count = len(self.rows())
                    sw.recover_release()
                    self.assertEqual(len(self.rows()), count)
                else:
                    self.assertTrue(pending.exists())
                    self.assertEqual(q_dir.exists(), fault != "missing")
                # Each subcase has its own isolated evidence directory.
                if pending.exists():
                    pending.rename(pending.with_name(fault + "-preserved.json"))

    def test_v30_6_cross_round_pressure_priority_and_anti_starvation(self) -> None:
        tmp_hi = self.entry("tmp-hi", self.root)
        tmp_hi_2 = self.entry("tmp-hi-2", self.root)
        run_lo = self.run_dir

        excluded = self.entry("node-compile-cache-v41", self.root)
        reached = []
        for _round in range(3):
            sw = scratch.Sweep(
                scratch.worker_scratch_cleanup_settings(self.config),
                repo_root=self.repo, run_root=self.runs,
                state_file=self.repo / ".orchestrator/state.json",
                status_file=self.repo / "ai-status.json", report_dir=self.report_dir, apply=True,
                pressure=True, pressured_places=("tmp",), proc=self.proc,
            )
            guarded = sw._guarded
            this_round = []

            def one_candidate(place, path, this_round=this_round, guarded=guarded, sw=sw):
                this_round.append(path)
                guarded(place, path)
                sw.deadline = 0  # deterministic truncation after one real candidate

            sw._guarded = one_candidate
            sw.run()
            reached.extend(this_round)
            persisted = json.loads(sw._progress_path.read_text(encoding="utf-8"))
            self.assertTrue(all(str(p) in persisted["visited"] for p in reached))
        self.assertEqual(reached, [tmp_hi, tmp_hi_2, run_lo])
        self.assertTrue(excluded.exists())


if __name__ == "__main__":
    unittest.main()
