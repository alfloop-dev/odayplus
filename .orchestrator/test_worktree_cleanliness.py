#!/usr/bin/env python3
from __future__ import annotations
# ruff: noqa: I001

import contextlib
import ctypes
import os
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

import supervisor
import status_transition
from runtime_state import migrate_state
import worktree_cleanliness as wc
from worktree_cleanliness import inspect_porcelain, inspect_worktree


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


class WorktreeCleanlinessPolicyTests(unittest.TestCase):
    def test_all_unknown_untracked_files_are_owner_dirt(self) -> None:
        inspection = inspect_porcelain(
            b"?? fix_probe.py\0"
            b"?? nested/test_probe.py\0"
            b"?? change.orig\0"
            b"?? change.patch\0"
            b"?? change.rej\0"
            b"?? .python-version\0"
        )

        self.assertEqual(inspection.kind, "owner_dirty")
        self.assertEqual(
            {path for _code, path in inspection.blocking_entries},
            {
                "fix_probe.py",
                "nested/test_probe.py",
                "change.orig",
                "change.patch",
                "change.rej",
                ".python-version",
            },
        )

    def test_an_unrecorded_orchestrator_path_is_still_owner_dirt(self) -> None:
        inspection = inspect_porcelain(
            b"?? .orchestrator/task-briefs/owner-notes.md\0"
        )

        self.assertEqual(inspection.kind, "owner_dirty")

    def test_only_supervisor_context_and_materialized_files_are_handoff_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            git(repo, "init", "--quiet")
            git(repo, "config", "user.email", "test@example.invalid")
            git(repo, "config", "user.name", "Test")
            (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
            git(repo, "add", "tracked.txt")
            git(repo, "commit", "--quiet", "-m", "base")
            (repo / ".orchestrator" / "skills").mkdir(parents=True)
            (repo / ".orchestrator" / "skills" / "guide.md").write_text("guide\n", encoding="utf-8")
            (repo / "external-context.md").write_text("context\n", encoding="utf-8")

            inspection = inspect_worktree(
                repo,
                materialized_paths=[".orchestrator/skills/guide.md", "external-context.md"],
            )

        self.assertEqual(inspection.kind, "orchestrator_seed_only")
        self.assertTrue(inspection.handoff_clean)

    def test_symlink_and_hardlink_context_paths_are_not_allowlisted(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "worktree"
            root.mkdir()
            outside = Path(tmpdir) / "outside-context.md"
            outside.write_text("outside\\n", encoding="utf-8")
            (root / "symlink-context.md").symlink_to(outside)
            (root / "tracked.md").write_text("tracked\\n", encoding="utf-8")
            os.link(root / "tracked.md", root / "hardlink-context.md")

            symlink = inspect_porcelain(
                b"?? symlink-context.md\0",
                worktree_path=root,
                materialized_paths=["symlink-context.md"],
            )
            hardlink = inspect_porcelain(
                b"?? hardlink-context.md\0",
                worktree_path=root,
                materialized_paths=["hardlink-context.md"],
            )

        self.assertEqual(symlink.kind, "owner_dirty")
        self.assertEqual(hardlink.kind, "owner_dirty")


GUARD = ["guarded/zone"]


def init_repo(repo: Path) -> str:
    git(repo, "init", "--quiet", "-b", "dev")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "user.name", "Test")
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    git(repo, "add", "tracked.txt")
    git(repo, "commit", "--quiet", "-m", "base")
    return git(repo, "rev-parse", "HEAD")


def synthetic_commit(repo: Path, parent: str, root_entry: str) -> str:
    """Add one synthetic tree entry without materializing anything."""
    listing = git(repo, "ls-tree", parent)
    tree = subprocess.run(
        ["git", "mktree"], cwd=repo, input=f"{listing}\n{root_entry}\n", text=True, capture_output=True, check=True
    ).stdout.strip()
    return git(repo, "commit-tree", tree, "-p", parent, "-m", "synthetic")


class ProtectedPathPolicyTests(unittest.TestCase):
    def test_literal_list_is_normalized_and_prose_or_patterns_are_rejected(self) -> None:
        self.assertEqual(wc.normalize_protected_paths(["guarded/zone/", "a/b", "a/b"]), ("a/b", "guarded/zone"))
        self.assertEqual(wc.normalize_protected_paths(None), ())
        for bad in ("guarded/zone", ["/abs"], ["a/../b"], ["a/*"], ["./a"], [""], [3], ["a/.git"], {"a": 1}):
            with self.subTest(bad=bad), self.assertRaises(wc.ProtectedPathPolicyError):
                wc.normalize_protected_paths(bad)

    def test_reduction_is_detected_but_widening_is_not(self) -> None:
        self.assertEqual(wc.protected_paths_reduction(["guarded/zone"], []), ("guarded/zone",))
        self.assertEqual(wc.protected_paths_reduction(["guarded/zone"], ["guarded/zone/inner"]), ("guarded/zone",))
        self.assertEqual(wc.protected_paths_reduction(["guarded/zone"], ["guarded"]), ())

    def test_direct_descendant_ancestor_and_root_selections_conflict(self) -> None:
        for path in ("guarded/zone", "guarded/zone/x.py", "guarded", ".", "", "./guarded/zone", "other/../guarded"):
            with self.subTest(path=path):
                self.assertEqual(wc.protected_path_conflict(path, GUARD), "guarded/zone")
        for path in ("guarded/zone2", "guarded/other", "tests/unit"):
            with self.subTest(path=path):
                self.assertIsNone(wc.protected_path_conflict(path, GUARD))


class ProtectedMetadataTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        # Host git config (e.g. a CI runner's global `git lfs install`) must
        # not leak into the synthetic fixtures; the rule itself still reads it.
        self.global_config = Path(self.tmp.name) / "gitconfig"
        self.global_config.touch()
        env = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(self.global_config), "GIT_CONFIG_NOSYSTEM": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        self.base = init_repo(self.repo)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_absent_and_plain_tree_entries_are_safe(self) -> None:
        blob = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"], cwd=self.repo, input="synthetic", text=True,
            capture_output=True, check=True,
        ).stdout.strip()
        zone = subprocess.run(
            ["git", "mktree"], cwd=self.repo, input=f"100644 blob {blob}\tfixture.txt\n", text=True,
            capture_output=True, check=True,
        ).stdout.strip()
        guarded = subprocess.run(
            ["git", "mktree"], cwd=self.repo, input=f"040000 tree {zone}\tzone\n", text=True,
            capture_output=True, check=True,
        ).stdout.strip()
        commit = synthetic_commit(self.repo, self.base, f"040000 tree {guarded}\tguarded")
        self.assertTrue(wc.inspect_protected_git_metadata(self.repo, self.base, GUARD).ok)
        verdict = wc.inspect_protected_git_metadata(self.repo, commit, GUARD)
        self.assertTrue(verdict.ok, verdict)
        self.assertFalse((self.repo / "guarded").exists())

    def test_symlink_ancestor_gitlink_and_bad_commit_fail_closed(self) -> None:
        blob = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"], cwd=self.repo, input="elsewhere", text=True,
            capture_output=True, check=True,
        ).stdout.strip()
        symlink = synthetic_commit(self.repo, self.base, f"120000 blob {blob}\tguarded")
        inner = subprocess.run(
            ["git", "mktree"], cwd=self.repo, input=f"160000 commit {self.base}\tzone\n", text=True,
            capture_output=True, check=True,
        ).stdout.strip()
        gitlink = synthetic_commit(self.repo, self.base, f"040000 tree {inner}\tguarded")
        self.assertEqual(wc.inspect_protected_git_metadata(self.repo, symlink, GUARD).reason, "ancestor_escape")
        self.assertEqual(wc.inspect_protected_git_metadata(self.repo, gitlink, GUARD).reason, "protected_entry_escape")
        self.assertEqual(wc.inspect_protected_git_metadata(self.repo, "f" * 40, GUARD).reason, "unverifiable_commit")

    def test_index_and_worktree_symlink_aliases_fail_closed(self) -> None:
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        (self.repo / "guarded").symlink_to(outside, target_is_directory=True)
        verdict = wc.inspect_protected_git_metadata(self.repo, "HEAD", GUARD, worktree_path=self.repo)
        self.assertEqual(verdict.reason, "worktree_escape")
        git(self.repo, "add", "guarded")
        verdict = wc.inspect_protected_git_metadata(self.repo, "HEAD", GUARD, check_index=True)
        self.assertEqual(verdict.reason, "index_escape")

    def test_content_filters_and_supervisor_side_hooks_fail_closed(self) -> None:
        git(self.repo, "config", "filter.synthetic.smudge", "cat")
        self.assertEqual(wc.inspect_protected_git_metadata(self.repo, "HEAD", GUARD).reason, "unsafe_git_execution")
        git(self.repo, "config", "--unset", "filter.synthetic.smudge")
        self.assertTrue(wc.inspect_protected_git_metadata(self.repo, "HEAD", GUARD).ok)
        # An inherited host-level driver is just as able to read protected bodies.
        self.global_config.write_text('[filter "lfs"]\n\tclean = git-lfs clean -- %f\n', encoding="utf-8")
        verdict = wc.inspect_protected_git_metadata(self.repo, "HEAD", GUARD)
        self.assertEqual(verdict.reason, "unsafe_git_execution")
        self.assertIn("filter.lfs.clean", verdict.detail)
        self.global_config.write_text("", encoding="utf-8")
        hooks = Path(self.tmp.name) / "hooks"
        hooks.mkdir()
        (hooks / "commit-msg").write_text("#!/bin/sh\n", encoding="utf-8")
        (hooks / "commit-msg").chmod(0o755)
        git(self.repo, "config", "core.hooksPath", str(hooks))
        self.assertTrue(wc.inspect_protected_git_metadata(self.repo, "HEAD", GUARD).ok)
        (hooks / "post-merge").write_text("#!/bin/sh\n", encoding="utf-8")
        (hooks / "post-merge").chmod(0o755)
        verdict = wc.inspect_protected_git_metadata(self.repo, "HEAD", GUARD)
        self.assertEqual(verdict.reason, "unsafe_git_execution")
        self.assertIn("post-merge", verdict.detail)

    def test_unreadable_metadata_fails_closed(self) -> None:
        with mock.patch.object(wc, "_git_metadata", return_value=None):
            self.assertFalse(wc.inspect_protected_git_metadata(self.repo, "HEAD", GUARD).ok)

    def test_context_paths_refuse_overlap_and_symlink_aliases_before_reading(self) -> None:
        root = Path(self.tmp.name) / "status"
        (root / "guarded" / "zone").mkdir(parents=True)
        (root / "docs").mkdir()
        (root / "docs" / "alias").symlink_to(root / "guarded" / "zone", target_is_directory=True)
        self.assertIn("overlaps", wc.context_path_protection_error(root, "guarded", GUARD))
        self.assertIn("overlaps", wc.context_path_protection_error(root, "guarded/zone/brief.md", GUARD))
        self.assertIn("symlink alias", wc.context_path_protection_error(root, "docs/alias/brief.md", GUARD))
        self.assertIsNone(wc.context_path_protection_error(root, "docs/readme.md", GUARD))
        self.assertFalse(wc.is_safe_context_destination(root, "guarded/zone/seed.md", GUARD))

    def test_dirty_protected_entry_is_fingerprinted_without_opening_its_body(self) -> None:
        (self.repo / "guarded" / "zone").mkdir(parents=True)
        (self.repo / "guarded" / "zone" / "synthetic.txt").write_text("synthetic\n", encoding="utf-8")
        (self.repo / "owner.txt").write_text("owner\n", encoding="utf-8")
        opened: list[str] = []
        real_open = Path.open

        def recording_open(path, *args, **kwargs):
            opened.append(str(path))
            return real_open(path, *args, **kwargs)

        with mock.patch.object(Path, "open", recording_open):
            inspection = inspect_worktree(self.repo, protected_paths=GUARD)

        self.assertEqual(inspection.kind, "owner_dirty")
        self.assertTrue(any(name.endswith("owner.txt") for name in opened))
        self.assertFalse(any("guarded" in name for name in opened))


SYNTHETIC_DOMAIN = ("guarded/zone",)
SYNTHETIC_NAME = "synthetic_asset.py"
NESTED_COPY = "archive/untracked/guarded/zone/body.py.txt"
NAMED_COPY = "archive/untracked/synthetic_asset.py.txt"


class SyntheticBodyDomain:
    """Hold the shared domain to a synthetic namespace with an isolated Git config."""

    def enter_synthetic_domain(self, case: unittest.TestCase, root: Path) -> None:
        (root / "gitconfig").touch()
        for patcher in (
            mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(root / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"}),
            mock.patch.object(wc, "PROTECTED_BODY_PREFIXES", SYNTHETIC_DOMAIN),
            mock.patch.object(wc, "PROTECTED_BODY_NAMES", (SYNTHETIC_NAME,)),
        ):
            patcher.start()
            case.addCleanup(patcher.stop)


def domain_commit(repo: Path) -> str:
    """Root and nested copies of the synthetic domain beside ordinary files."""
    git(repo, "init", "--quiet", "-b", "dev")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "user.name", "Test")
    for relative, text in (
        ("keep/tracked.txt", "keep\n"),
        ("guarded/zone/root.txt", "synthetic root body\n"),
        (NESTED_COPY, "synthetic nested body\n"),
        (NAMED_COPY, "synthetic named body\n"),
        ("archive/untracked/guarded/zone2/sibling.txt", "not in the domain\n"),
    ):
        (repo / relative).parent.mkdir(parents=True, exist_ok=True)
        (repo / relative).write_text(text, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "--quiet", "-m", "domain")
    return git(repo, "rev-parse", "HEAD")


class ProductionBodyDomainTests(unittest.TestCase):
    """The one production domain every runtime, worker and CI checkout uses."""

    def test_production_domain_names_the_canonical_prefix_and_asset(self) -> None:
        self.assertEqual(wc.PROTECTED_BODY_PREFIXES, ("tests/sources",))
        self.assertEqual(wc.PROTECTED_BODY_NAMES, ("test_listing_production_asset.py",))
        self.assertEqual(
            wc.protected_body_sparse_patterns(),
            (
                "/*",
                "!**/tests/sources",
                "!**/tests/sources/**",
                "!**/test_listing_production_asset.py*",
                "!**/*\\\\*",
                "!**/*\\\\*/**",
            ),
        )
        self.assertTrue(
            wc.in_protected_body_domain(
                "docs/audits/external-source-ingestion-20260913/implementation-handoff/untracked/tests/sources/x.py.txt"
            )
        )


class ProtectedBodyDomainTests(SyntheticBodyDomain, unittest.TestCase):
    """Synthetic namespace only; every domain verdict is reached without its body."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.enter_synthetic_domain(self, self.root)
        self.seed = self.root / "seed"
        self.seed.mkdir()
        self.commit = domain_commit(self.seed)
        self.worktree = self.root / "worktree"

    def prepared(self) -> Path:
        """Register, exclude, then materialize, exactly as the runtime and workers do."""
        git(self.seed, "worktree", "add", "--quiet", "--no-checkout", "-b", "task/x", str(self.worktree), self.commit)
        self.assertIsNone(wc.install_protected_body_sparse(self.worktree))
        git(self.worktree, "read-tree", "--reset", "-u", self.commit)
        return self.worktree

    def test_domain_is_decided_from_the_name_at_any_depth(self) -> None:
        for path in (
            "guarded/zone",
            "guarded/zone/x.py",
            NESTED_COPY,
            "a/b/guarded/zone/",
            NAMED_COPY,
            SYNTHETIC_NAME,
            f"x/{SYNTHETIC_NAME}.bak/inner.txt",
            # POSIX Git keeps a backslash inside one name; the domain reads a separator.
            "archive/guarded\\zone/body.txt",
            "archive\\guarded/zone/body.txt",
            f"x\\{SYNTHETIC_NAME}",
        ):
            with self.subTest(path=path):
                self.assertTrue(wc.in_protected_body_domain(path))
        for path in ("guarded/zone2/x", "guarded/other", "x/guarded", "zone/guarded/x", "keep/tracked.txt", ""):
            with self.subTest(path=path):
                self.assertFalse(wc.in_protected_body_domain(path))
        self.assertEqual(
            wc.protected_body_sparse_patterns(),
            ("/*", "!**/guarded/zone", "!**/guarded/zone/**", f"!**/{SYNTHETIC_NAME}*", "!**/*\\\\*", "!**/*\\\\*/**"),
        )

    def test_exclusion_before_materialization_keeps_root_and_nested_copies_out(self) -> None:
        worktree = self.prepared()
        self.assertTrue((worktree / "keep" / "tracked.txt").is_file())
        self.assertTrue((worktree / "archive/untracked/guarded/zone2/sibling.txt").is_file())
        for path in ("guarded/zone/root.txt", NESTED_COPY, NAMED_COPY):
            with self.subTest(path=path):
                self.assertFalse(os.path.lexists(worktree / path))
        flags = dict(line.split(" ", 1)[::-1] for line in git(worktree, "ls-files", "-t").splitlines())
        self.assertEqual({flags["guarded/zone/root.txt"], flags[NESTED_COPY], flags[NAMED_COPY]}, {"S"})
        self.assertIsNone(wc.protected_body_checkout_refusal(worktree, require_sparse=True))
        self.assertEqual(inspect_worktree(worktree).kind, "clean")
        self.assertEqual(
            [entry[2] for entry in wc.protected_body_tree_entries(worktree, self.commit)],
            sorted(["guarded/zone/root.txt", NESTED_COPY, NAMED_COPY]),
        )

    def test_exclusion_never_follows_a_materialization(self) -> None:
        worktree = self.prepared()
        self.assertIn("already_materialized", wc.install_protected_body_sparse(worktree))
        self.assertTrue((worktree / "keep" / "tracked.txt").is_file())

    def test_unexcluded_checkout_is_refused_before_status_can_compare_a_body(self) -> None:
        commands: list[list[str]] = []
        real_run = subprocess.run

        def recording_run(args, *a, **kw):
            commands.append(list(args))
            return real_run(args, *a, **kw)

        with mock.patch.object(wc.subprocess, "run", side_effect=recording_run):
            inspection = inspect_worktree(self.seed)
        self.assertEqual(inspection.kind, "protected_metadata_refused")
        self.assertIn("sparse checkout is not enabled", inspection.detail)
        self.assertFalse(inspection.handoff_clean)
        self.assertFalse([command for command in commands if "status" in command])
        refusal = wc.protected_body_checkout_refusal(self.seed)
        self.assertIsNotNone(refusal)
        self.assertIn("sparse checkout is not enabled", refusal)
        self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)

    def test_every_weakened_exclusion_refuses(self) -> None:
        def patterns_replaced(worktree: Path) -> None:
            Path(git(worktree, "rev-parse", "--git-path", "info/sparse-checkout")).write_text("/*\n", encoding="utf-8")

        def unflagged(worktree: Path) -> None:
            git(worktree, "update-index", "--no-skip-worktree", NESTED_COPY)

        def recreated(worktree: Path) -> None:
            (worktree / NESTED_COPY).parent.mkdir(parents=True)
            (worktree / NESTED_COPY).write_text("synthetic again\n", encoding="utf-8")

        def aliased(worktree: Path) -> None:
            outside = self.root / "outside"
            outside.mkdir(exist_ok=True)
            (worktree / "archive/untracked/guarded/zone").symlink_to(outside, target_is_directory=True)

        cases = {
            "sparse off": (lambda w: git(w, "config", "--worktree", "core.sparseCheckout", "false"), wc.SPARSE_CHECKOUT_DISABLED, True),
            "cone on": (lambda w: git(w, "config", "--worktree", "core.sparseCheckoutCone", "true"), "cone mode", False),
            "patterns replaced": (patterns_replaced, wc.SPARSE_PATTERN_DRIFT, True),
            "skip-worktree cleared": (unflagged, "not skip-worktree", False),
            # Git itself clears skip-worktree from a present file when it loads
            # the index, so a recreated body is seen either way.
            "body recreated": (recreated, f"{NESTED_COPY} is not skip-worktree", False),
            "ancestor alias": (aliased, "symlink above", False),
        }
        self.assertEqual(wc.REBUILDABLE_SPARSE_REFUSALS, frozenset({wc.SPARSE_PATTERN_DRIFT, wc.SPARSE_CHECKOUT_DISABLED}))
        for label, (damage, reason, rebuildable) in cases.items():
            with self.subTest(label=label):
                if self.worktree.exists():
                    git(self.seed, "worktree", "remove", "--force", str(self.worktree))
                    git(self.seed, "branch", "-D", "task/x")
                worktree = self.prepared()
                damage(worktree)
                refusal = wc.protected_body_checkout_refusal(worktree)
                self.assertIsNotNone(refusal)
                self.assertIn(reason, refusal)
                self.assertEqual(refusal in wc.REBUILDABLE_SPARSE_REFUSALS, rebuildable)
                self.assertEqual(inspect_worktree(worktree).kind, "protected_metadata_refused")

    def test_unreadable_sparse_config_flags_fail_closed_and_are_not_rebuildable(self) -> None:
        for key in ("core.sparseCheckout", "core.sparseCheckoutCone"):
            with self.subTest(f"corrupt {key}"):
                if self.worktree.exists():
                    git(self.seed, "worktree", "remove", "--force", str(self.worktree))
                    git(self.seed, "branch", "-D", "task/x")
                worktree = self.prepared()
                config_worktree = Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "config.worktree"))
                with config_worktree.open("a", encoding="utf-8") as handle:
                    handle.write(f"\n[core]\n\t{key.split('.')[1]} = notabool\n")
                # Git refuses to load the index when sparseCheckout is not a valid bool.
                refusal = wc.protected_body_checkout_refusal(worktree)
                self.assertEqual(refusal, "unreadable_metadata: index")
                self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)
                self.assertEqual(inspect_worktree(worktree).kind, "protected_metadata_refused")
        for key in ("core.sparseCheckout", "core.sparseCheckoutCone"):
            with self.subTest(f"mocked None for {key}"):
                if self.worktree.exists():
                    git(self.seed, "worktree", "remove", "--force", str(self.worktree))
                    git(self.seed, "branch", "-D", "task/x")
                worktree = self.prepared()
                real_flag = wc._git_flag

                def failing_flag(
                    cwd: Path, flag: str, _target: str = key, _real=real_flag,
                ) -> str | None:
                    return None if flag == _target else _real(cwd, flag)

                with mock.patch.object(wc, "_git_flag", side_effect=failing_flag):
                    refusal = wc.protected_body_checkout_refusal(worktree)
                self.assertEqual(refusal, f"unreadable_metadata: {key}")
                self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)

    def test_disabled_sparse_requires_absent_bodies_and_readable_metadata(self) -> None:
        def reset_prepared() -> Path:
            if self.worktree.exists():
                git(self.seed, "worktree", "remove", "--force", str(self.worktree))
                git(self.seed, "branch", "-D", "task/x")
            return self.prepared()

        with self.subTest("git sparse-checkout disable materializes tracked H body"):
            worktree = reset_prepared()
            git(worktree, "sparse-checkout", "disable")
            self.assertTrue((worktree / NESTED_COPY).is_file())
            refusal = wc.protected_body_checkout_refusal(worktree)
            self.assertIsNotNone(refusal)
            self.assertIn(wc.SPARSE_CHECKOUT_DISABLED, refusal)
            self.assertIn("protected_body_materialized", refusal)
            self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)

        with self.subTest("sparse off with recreated body on disk"):
            worktree = reset_prepared()
            git(worktree, "config", "--worktree", "core.sparseCheckout", "false")
            (worktree / NESTED_COPY).parent.mkdir(parents=True, exist_ok=True)
            (worktree / NESTED_COPY).write_text("synthetic recreated\n", encoding="utf-8")
            refusal = wc.protected_body_checkout_refusal(worktree)
            self.assertIsNotNone(refusal)
            self.assertIn(wc.SPARSE_CHECKOUT_DISABLED, refusal)
            self.assertIn(NESTED_COPY, refusal)
            self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)

        with self.subTest("sparse off with untracked domain content"):
            worktree = reset_prepared()
            git(worktree, "config", "--worktree", "core.sparseCheckout", "false")
            extra = worktree / "guarded" / "zone" / "extra.txt"
            extra.parent.mkdir(parents=True, exist_ok=True)
            extra.write_text("synthetic untracked\n", encoding="utf-8")
            refusal = wc.protected_body_checkout_refusal(worktree)
            self.assertIsNotNone(refusal)
            self.assertIn(wc.SPARSE_CHECKOUT_DISABLED, refusal)
            self.assertIn("untracked domain content", refusal)
            self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)

        with self.subTest("sparse off with cone mode enabled"):
            worktree = reset_prepared()
            git(worktree, "config", "--worktree", "core.sparseCheckout", "false")
            git(worktree, "config", "--worktree", "core.sparseCheckoutCone", "true")
            refusal = wc.protected_body_checkout_refusal(worktree)
            self.assertEqual(refusal, "protected_body_not_excluded: sparse checkout is in cone mode")
            self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)

        with self.subTest("sparse off with unreadable core.sparseCheckoutCone"):
            worktree = reset_prepared()
            git(worktree, "config", "--worktree", "core.sparseCheckout", "false")
            real_flag = wc._git_flag

            def failing_cone(cwd: Path, flag: str, _real=real_flag) -> str | None:
                return None if flag == "core.sparseCheckoutCone" else _real(cwd, flag)

            with mock.patch.object(wc, "_git_flag", side_effect=failing_cone):
                refusal = wc.protected_body_checkout_refusal(worktree)
            self.assertEqual(refusal, "unreadable_metadata: core.sparseCheckoutCone")
            self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)

        with self.subTest("sparse off with invalid UTF-8 sparse patterns"):
            worktree = reset_prepared()
            git(worktree, "config", "--worktree", "core.sparseCheckout", "false")
            sparse_file = Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "info/sparse-checkout"))
            sparse_file.write_bytes(b"\xff\xfe\n")
            refusal = wc.protected_body_checkout_refusal(worktree)
            self.assertEqual(refusal, "unreadable_metadata: sparse patterns")
            self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)

        with self.subTest("sparse off with mocked unreadable sparse patterns"):
            worktree = reset_prepared()
            git(worktree, "config", "--worktree", "core.sparseCheckout", "false")
            with mock.patch.object(wc, "_sparse_patterns", return_value=None):
                refusal = wc.protected_body_checkout_refusal(worktree)
            self.assertEqual(refusal, "unreadable_metadata: sparse patterns")
            self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)

        with self.subTest("sparse off with unreadable directory"):
            if os.geteuid() == 0:
                self.skipTest("root lists every directory")
            worktree = reset_prepared()
            git(worktree, "config", "--worktree", "core.sparseCheckout", "false")
            hidden = worktree / "hidden"
            hidden.mkdir()
            (hidden / "secret.txt").write_text("hidden\n", encoding="utf-8")
            hidden.chmod(0)
            self.addCleanup(hidden.chmod, 0o700)
            refusal = wc.protected_body_checkout_refusal(worktree)
            self.assertEqual(refusal, "unreadable_metadata: untracked entries")
            self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)

    def _record_all_opens(self):
        """Record every Python open() / Path.open() / os.open() call made inside the block."""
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

        @contextlib.contextmanager
        def _ctx():
            with (
                mock.patch("builtins.open", side_effect=spy_open),
                mock.patch.object(Path, "open", spy_path_open),
                mock.patch("os.open", side_effect=spy_os_open),
            ):
                yield py_opened, os_opened

        return _ctx()

    def test_unsafe_sparse_patterns_metadata_refuses_without_reading_body(self) -> None:
        def reset_prepared(sparse_enabled: bool) -> tuple[Path, Path, Path]:
            if self.worktree.exists():
                git(self.seed, "worktree", "remove", "--force", str(self.worktree))
                git(self.seed, "branch", "-D", "task/x")
            worktree = self.prepared()
            if not sparse_enabled:
                git(worktree, "config", "--worktree", "core.sparseCheckout", "false")
            sparse_file = Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "info/sparse-checkout"))
            return worktree, sparse_file, sparse_file.parent

        for sparse_enabled in (False, True):
            mode = "sparse=false" if not sparse_enabled else "sparse=true"

            with self.subTest(f"{mode}: symlink to protected body"):
                worktree, sparse_file, _info = reset_prepared(sparse_enabled)
                secret = self.root / f"secret-body-{int(sparse_enabled)}.txt"
                secret.write_text("synthetic protected body\n", encoding="utf-8")
                sparse_file.unlink()
                sparse_file.symlink_to(secret)
                with self._record_all_opens() as (py_opened, os_opened):
                    refusal = wc.protected_body_checkout_refusal(worktree)
                self.assertEqual(refusal, "unreadable_metadata: sparse patterns")
                self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)
                self.assertFalse(any(str(secret) in p or p.endswith("sparse-checkout") for p in py_opened))
                self.assertFalse(any(str(secret) in p or p.endswith("sparse-checkout") for p, _fd in os_opened))

            with self.subTest(f"{mode}: dangling symlink"):
                worktree, sparse_file, _info = reset_prepared(sparse_enabled)
                absent = worktree / NESTED_COPY
                self.assertFalse(os.path.lexists(absent))
                sparse_file.unlink()
                sparse_file.symlink_to(absent)
                with self._record_all_opens() as (py_opened, os_opened):
                    refusal = wc.protected_body_checkout_refusal(worktree)
                self.assertEqual(refusal, "unreadable_metadata: sparse patterns")
                self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)
                self.assertFalse(any(p.endswith("sparse-checkout") for p in py_opened))
                self.assertFalse(any(p.endswith("sparse-checkout") for p, _fd in os_opened))

            with self.subTest(f"{mode}: hard link to protected body"):
                worktree, sparse_file, _info = reset_prepared(sparse_enabled)
                secret = self.root / f"hardlink-body-{int(sparse_enabled)}.txt"
                secret.write_text("synthetic protected hardlink\n", encoding="utf-8")
                sparse_file.unlink()
                os.link(secret, sparse_file)
                self.assertEqual(sparse_file.lstat().st_nlink, 2)
                with self._record_all_opens() as (py_opened, os_opened):
                    refusal = wc.protected_body_checkout_refusal(worktree)
                self.assertEqual(refusal, "unreadable_metadata: sparse patterns")
                self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)
                self.assertFalse(any(str(secret) in p or p.endswith("sparse-checkout") for p in py_opened))
                self.assertFalse(any(str(secret) in p or p.endswith("sparse-checkout") for p, _fd in os_opened))

            with self.subTest(f"{mode}: FIFO"):
                worktree, sparse_file, _info = reset_prepared(sparse_enabled)
                sparse_file.unlink()
                os.mkfifo(sparse_file)
                with self._record_all_opens() as (py_opened, os_opened):
                    refusal = wc.protected_body_checkout_refusal(worktree)
                self.assertEqual(refusal, "unreadable_metadata: sparse patterns")
                self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)
                self.assertFalse(any(p.endswith("sparse-checkout") for p in py_opened))
                self.assertFalse(any(p.endswith("sparse-checkout") for p, _fd in os_opened))

            with self.subTest(f"{mode}: directory"):
                worktree, sparse_file, _info = reset_prepared(sparse_enabled)
                sparse_file.unlink()
                sparse_file.mkdir()
                with self._record_all_opens() as (py_opened, os_opened):
                    refusal = wc.protected_body_checkout_refusal(worktree)
                self.assertEqual(refusal, "unreadable_metadata: sparse patterns")
                self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)
                self.assertFalse(any(p.endswith("sparse-checkout") for p in py_opened))
                self.assertFalse(any(p.endswith("sparse-checkout") for p, _fd in os_opened))

            with self.subTest(f"{mode}: info parent symlink"):
                worktree, _sparse_file, info_dir = reset_prepared(sparse_enabled)
                redirect = self.root / f"redirect-info-{int(sparse_enabled)}"
                redirect.mkdir(exist_ok=True)
                target_file = redirect / "sparse-checkout"
                target_file.write_text("synthetic redirected protected body\n", encoding="utf-8")
                shutil.rmtree(info_dir)
                info_dir.symlink_to(redirect, target_is_directory=True)
                with self._record_all_opens() as (py_opened, os_opened):
                    refusal = wc.protected_body_checkout_refusal(worktree)
                self.assertEqual(refusal, "unreadable_metadata: sparse patterns")
                self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)
                self.assertFalse(any(str(redirect) in p or p.endswith("sparse-checkout") for p in py_opened))
                self.assertFalse(any(str(redirect) in p or p.endswith("sparse-checkout") for p, _fd in os_opened))

            with self.subTest(f"{mode}: info parent dangling symlink"):
                worktree, _sparse_file, info_dir = reset_prepared(sparse_enabled)
                shutil.rmtree(info_dir)
                info_dir.symlink_to(self.root / f"missing-info-{int(sparse_enabled)}", target_is_directory=True)
                with self._record_all_opens() as (py_opened, os_opened):
                    refusal = wc.protected_body_checkout_refusal(worktree)
                self.assertEqual(refusal, "unreadable_metadata: sparse patterns")
                self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)
                self.assertFalse(any(p.endswith("sparse-checkout") for p in py_opened))
                self.assertFalse(any(p.endswith("sparse-checkout") for p, _fd in os_opened))

            with self.subTest(f"{mode}: worktree .git symlink"):
                worktree, _sparse_file, _info = reset_prepared(sparse_enabled)
                dot_git = worktree / ".git"
                real_link = self.root / f"dotgit-target-{int(sparse_enabled)}"
                real_link.write_bytes(dot_git.read_bytes())
                dot_git.unlink()
                dot_git.symlink_to(real_link)
                with self._record_all_opens() as (py_opened, os_opened):
                    refusal = wc.protected_body_checkout_refusal(worktree)
                self.assertEqual(refusal, "unreadable_metadata: git directory")
                self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)
                self.assertFalse(any(p.endswith("sparse-checkout") for p in py_opened))
                self.assertFalse(any(p.endswith("sparse-checkout") for p, _fd in os_opened))

        with self.subTest("sparse=true: genuine missing info directory returns empty patterns / drift"):
            worktree, _sparse_file, info_dir = reset_prepared(True)
            shutil.rmtree(info_dir)
            self.assertEqual(wc._sparse_patterns(worktree), [])
            refusal = wc.protected_body_checkout_refusal(worktree)
            self.assertEqual(refusal, wc.SPARSE_PATTERN_DRIFT)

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

    def _record_subprocess_runs(self):
        commands: list[list[str]] = []
        real_run = subprocess.run

        def spy_run(args, *a, **kw):
            commands.append([str(part) for part in args])
            return real_run(args, *a, **kw)

        @contextlib.contextmanager
        def _ctx():
            with mock.patch.object(wc.subprocess, "run", side_effect=spy_run):
                yield commands

        return _ctx()

    def test_git_sources_are_judged_before_any_git_command(self) -> None:
        worktree = self.prepared()
        admin = Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-dir"))
        shared = Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        self.assertIsNone(wc.git_metadata_source_refusal(worktree))
        self.assertIsNone(wc.git_metadata_source_refusal(self.seed))
        self.assertTrue(wc.shares_git_common_dir(self.seed, worktree))
        secret = self.root / "aliased-body.txt"
        for source, checkout in (
            (admin / "config.worktree", worktree),
            (admin / "index", worktree),
            (shared / "config", worktree),
            (shared / "config", self.seed),
            (shared / "index", self.seed),
        ):
            with self.subTest(source=source.name, checkout=checkout.name):
                kept = source.read_bytes()
                secret.write_bytes(kept)
                source.unlink()
                source.symlink_to(secret)
                try:
                    with (
                        self._watch_kernel_file_opens([secret]) as events,
                        mock.patch.object(wc.subprocess, "run", side_effect=AssertionError("Git was asked")),
                    ):
                        refusal = f"unreadable_metadata: {source.name}"
                        self.assertEqual(wc.protected_body_checkout_refusal(checkout), refusal)
                        self.assertEqual(wc.inspect_worktree(checkout).detail, refusal)
                        self.assertEqual(
                            wc.inspect_worktree(checkout, protected_paths=("frozen/area",)).detail, refusal
                        )
                        self.assertFalse(wc.shares_git_common_dir(self.seed, checkout))
                    self.assertEqual(events, [])
                finally:
                    source.unlink()
                    source.write_bytes(kept)
        self.assertIsNone(wc.git_metadata_source_refusal(worktree))

    def test_whole_repository_sources_are_judged_without_git(self) -> None:
        worktree = self.prepared()
        shared = self.seed / ".git"
        registration = shared / "worktrees" / worktree.name
        for checkout in (self.seed, worktree):
            self.assertIsNone(wc.git_repository_source_refusal(checkout))
        # Nothing Git can open a registration through, and one it only finds incomplete.
        (shared / "worktrees" / "stray-file").write_text("no registration\n", encoding="utf-8")
        (shared / "worktrees" / "half-removed").mkdir()
        self.assertIsNone(wc.git_repository_source_refusal(self.seed))
        secret = self.root / "aliased-body.txt"
        for place, name, checkout in (
            (registration, "HEAD", self.seed),
            (registration, "commondir", self.seed),
            (registration, "logs/HEAD", self.seed),
            (shared, "refs/tags/v1", worktree),
            (shared, "logs/HEAD", worktree),
            (shared, "index", worktree),
            (shared / "worktrees" / "half-removed", "gitdir", self.seed),
        ):
            with self.subTest(source=name, checkout=checkout.name):
                source = place / name
                kept = source.read_bytes() if source.exists() else None
                secret.write_bytes(kept or b"0" * 40 + b"\n")
                source.unlink(missing_ok=True)
                source.symlink_to(secret)
                try:
                    with (
                        self._watch_kernel_file_opens([secret]) as events,
                        mock.patch.object(wc.subprocess, "run", side_effect=AssertionError("Git was asked")),
                    ):
                        refusal = wc.git_repository_source_refusal(checkout) or ""
                    self.assertIn("unreadable_metadata: ", refusal)
                    self.assertEqual(events, [])
                finally:
                    source.unlink()
                    if kept is not None:
                        source.write_bytes(kept)
        with self.subTest("a commondir naming another repository"):
            kept = (registration / "commondir").read_text(encoding="utf-8")
            (registration / "commondir").write_text(f"{self.root}\n", encoding="utf-8")
            self.assertIn("git directory", wc.git_repository_source_refusal(self.seed) or "")
            (registration / "commondir").write_text(kept, encoding="utf-8")
        self.assertIsNone(wc.git_repository_source_refusal(self.seed))

    def test_git_sources_follow_gits_own_discovery(self) -> None:
        self.assertIsNone(wc.git_metadata_source_refusal(self.root / "never-created"))
        nested = self.seed / "deeper"
        (nested / ".git").mkdir(parents=True)  # no repository: Git passes over it, and so does the check
        self.assertEqual(wc._git_directories(nested).git_dir, self.seed / ".git")
        shared_config = self.seed / ".git" / "config"
        kept = shared_config.read_bytes()
        looping = self.root / "loop.config"
        looping.write_text(f"[include]\n\tpath = {looping}\n", encoding="utf-8")
        for text, refused in (
            ("[include]\n\tpath = ../../ordinary.config\n", False),
            ('[includeIf "gitdir:/x/"]\n\tpath = ../guarded/zone/root.txt\n', True),
            (f"[include]\n\tpath = {looping}\n", True),
        ):
            with self.subTest(text):
                shared_config.write_bytes(kept + text.encode())
                self.assertEqual(bool(wc.git_metadata_source_refusal(self.seed)), refused)
        shared_config.write_bytes(kept)

    def test_link_files_are_parsed_as_git_parses_them(self) -> None:
        crossing = self.root / "crossing"
        (self.root / "far" / "away").mkdir(parents=True)
        crossing.symlink_to(self.root / "far" / "away")
        for content, expected in (
            (b"gitdir: /x/admin\n", Path("/x/admin")),
            (b"gitdir: /x/admin \r\n", Path("/x/admin ")),
            (b"gitdir:  /x/admin", self.root / " /x/admin"),
            (b"gitdir: ../sibling/admin\n", self.root.parent / "sibling" / "admin"),
            (b"gitdir: crossing/../admin\n", None),
            (b"gitdir: /x/admin\0/y\n", None),
            (b"gitdir: \n", None),
            (b" gitdir: /x/admin\n", None),
        ):
            with self.subTest(content):
                if expected is None:
                    self.assertRaises(ValueError, wc.git_link_target, self.root, content)
                else:
                    self.assertEqual(wc.git_link_target(self.root, content), expected)
        self.assertEqual(wc.git_registration_target(self.root, b"/x/wt /.git \n"), Path("/x/wt /.git"))
        for content in (b"", b" \n", b"/x/wt/.git\nbranch refs/heads/forged\n", b"crossing/../wt/.git\n"):
            with self.subTest(content):
                self.assertRaises(ValueError, wc.git_registration_target, self.root, content)

    def test_a_registration_that_proves_nothing_refuses(self) -> None:
        worktree = self.prepared()
        registration = self.seed / ".git" / "worktrees" / worktree.name
        for name, content, label in (
            *(("gitdir", content, "gitdir") for content in (b"", b" \n", None)),
            *(("HEAD", content, "HEAD") for content in (b"ref: refs/../config\n", None)),
            ("commondir", None, "git directory"),
        ):
            with self.subTest(name=name, content=content):
                source = registration / name
                kept = source.read_bytes()
                source.unlink()
                if content is not None:
                    source.write_bytes(content)
                refusal = wc.git_repository_source_refusal(self.seed)
                source.write_bytes(kept)
                self.assertEqual(refusal, f"{registration}: unreadable_metadata: {label}")
        self.assertIsNone(wc.git_repository_source_refusal(self.seed))

    def test_every_ref_a_symbolic_ref_leads_to_is_judged(self) -> None:
        shared = self.seed / ".git"
        heads = shared / "refs" / "heads"
        kept = (shared / "HEAD").read_bytes()
        secret = self.root / "aliased-body.txt"
        secret.write_bytes(b"0" * 40 + b"\n")
        (heads / "one").write_text("ref: refs/heads/two\n", encoding="utf-8")
        (heads / "two").write_text("ref: refs/heads/one\n", encoding="utf-8")
        (shared / "HEAD").write_text("ref:refs/heads/one\n", encoding="utf-8")
        # A loop ends, but tells nobody which branch is held.
        self.assertIn("unreadable_metadata: HEAD", wc.git_metadata_source_refusal(self.seed) or "")
        for name in ("one", "two"):
            (heads / name).unlink()
        # A pushed ``one`` leaves no room for a pushed ``one/below``: absent, not unsafe -- unless ``one`` is an alias.
        pushed = shared / "refs" / "remotes" / "origin" / "one"
        pushed.parent.mkdir(parents=True, exist_ok=True)
        (shared / "HEAD").write_text("ref: refs/heads/one/below\n", encoding="utf-8")
        pushed.write_bytes(secret.read_bytes())
        self.assertIsNone(wc.git_metadata_source_refusal(self.seed))
        pushed.unlink()
        pushed.symlink_to(secret)
        self.assertIn("refs/remotes/origin/one", wc.git_metadata_source_refusal(self.seed) or "")
        pushed.unlink()
        (shared / "HEAD").write_text("ref:refs/heads/one\n", encoding="utf-8")
        (heads / "one").write_text("ref: refs/heads/two\n", encoding="utf-8")
        (heads / "two").write_text("ref: refs/bisect/bad\n", encoding="utf-8")
        (shared / "refs" / "bisect").mkdir(exist_ok=True)
        (shared / "refs" / "bisect" / "bad").symlink_to(secret)
        with self._watch_kernel_file_opens([secret]) as events:
            self.assertEqual(wc.git_metadata_source_refusal(self.seed), "unreadable_metadata: refs/bisect/bad")
        self.assertEqual(events, [])
        (shared / "refs" / "bisect" / "bad").unlink()
        (shared / "HEAD").write_bytes(kept)
        (heads / "one").unlink()
        (heads / "two").write_text("ref: MERGE_AUTOSTASH\n", encoding="utf-8")
        self.assertIn("refs/heads/two", wc.git_metadata_source_refusal(self.seed) or "")
        self.assertIn("refs/heads/two", wc.git_repository_source_refusal(self.seed) or "")

    def test_a_head_is_told_apart_or_refuses(self) -> None:
        head = self.seed / ".git" / "HEAD"
        kept = head.read_bytes()
        commit = git(self.seed, "rev-parse", "HEAD").strip().encode()
        for content, known in (
            (commit, True), (commit + b"\n", True), (commit.upper() + b" trailing\n", True),
            (b"ref: refs/heads/unborn\n", True), (b"ref:refs/heads/a/b.c \n", True),
            (b"", False), (b"\n", False), (commit[:39] + b"\n", False), (commit + b"0\n", False),
            (commit + b"0" * 24 + b"\n", False),  # an id of the other length, which this repository does not use
            (b"ref:\n", False), (b"ref: HEAD\n", False), (b"refs/heads/main\n", False),
            *((b"ref: refs/heads/" + name + b"\n", False) for name in (
                b"", b"/x", b"x/", b".x", b"x/.y", b"x.lock", b"x.lock/y", b"x.", b"x..y", b"x@{y", b"x y", b"x\ny",
                b"x~", b"x^", b"x:", b"x?", b"x*", b"x[", b"x\\y", b"x\x7f",
            )),
        ):
            with self.subTest(content):
                head.write_bytes(content)
                refusal = wc.git_metadata_source_refusal(self.seed)
                if known:
                    self.assertIsNone(refusal)
                else:
                    self.assertIn("unreadable_metadata: HEAD", refusal or "")
                if content.startswith(b"ref: refs/heads/") and b"\n" not in content[:-1]:
                    named = content.removeprefix(b"ref: ").removesuffix(b"\n")
                    asked = subprocess.run([b"git", b"check-ref-format", named], check=False, capture_output=True)
                    self.assertEqual(asked.returncode == 0, known, "Git's own rule for a ref name")
        head.write_bytes(kept)

    def test_a_remote_leads_where_git_itself_goes(self) -> None:
        """The path Git hands to ``upload-pack``, or the host or helper it turns to, for every kind of URL."""
        root, home = self.root / "places", self.root / "places" / "home"
        for name in ("a b.git", "plain.git", "a%20b.git", "p%00q.git", "a+b.git", "col:on/x.git", "home/x.git"):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "-q", "--bare", str(root / name)], check=True, capture_output=True)
        asking = root / "asking"
        subprocess.run(["git", "init", "-q", str(asking)], check=True, capture_output=True)
        here, helper = (True, "upload-pack"), (False, "helper")
        elsewhere = (False, "host")
        for url, (local, kind) in (
            (f"{root}/plain.git", here), (f"{root}/plain", here), (f"file://{root}/plain/", here),
            (f"file://{root}/a%20b.git", here), (f"file://{root}/a b", here), (f"{root}/a%20b.git", here),
            (f"file://{root}/a%2520b", here), (f"file://{root}/p%00q.git", here), (f"file://{root}/a+b", here),
            (f"file://{root}/%70lain%2Egit", here), (f"file://localhost{root}/plain.git", here),
            ("../plain.git", here), ("~/x", here), (f"{root}/col:on/x.git", here),
            ("host:x", elsewhere), (f"file:{root}/plain.git", elsewhere), ("ssh://host/a%20b", elsewhere),
            (f"FILE://{root}/plain.git", helper), ("unheard://x/y", helper), (f"ext::git %s {root}/plain.git", helper),
        ):
            with self.subTest(url), mock.patch.dict(os.environ, {"HOME": str(home)}):
                git(asking, "config", "remote.origin.url", url)
                asked = subprocess.run(
                    ["git", "ls-remote", "origin"], cwd=asking, check=False, capture_output=True, text=True,
                    stdin=subprocess.DEVNULL, timeout=60,
                    env={**os.environ, "GIT_TRACE": "1", "GIT_SSH_COMMAND": "false"},
                )
                self.assertEqual(asked.returncode == 0, local, asked.stderr)
                if local:
                    place, _name = wc.git_remote_place(url)
                    self.assertRegex(asked.stderr, r"git-upload-pack \W+?" + re.escape(place) + "'")
                    self.assertIsNone(wc.git_origin_source_refusal(asking))
                elif kind == "host":
                    self.assertIsNone(wc.git_remote_place(url)[0])
                    self.assertIn("run_command: GIT_PROTOCOL=version=2 false", asked.stderr)
                    self.assertIsNone(wc.git_origin_source_refusal(asking))
                else:
                    self.assertEqual(wc.git_origin_source_refusal(asking), "unreadable_metadata: origin")

    def test_an_object_id_is_as_long_as_git_itself_takes_it_to_be(self) -> None:
        """Git answers for every configuration here, so the check cannot drift from what Git uses."""
        shared = self.seed / ".git"
        config, kept = shared / "config", (shared / "config").read_bytes()
        included = self.root / "included.config"
        included.write_text("[extensions]\n\tobjectFormat = sha256\n", encoding="utf-8")
        version = "[core]\n\trepositoryformatversion = {}\n"
        zero, one, two = (version.format(number) for number in (0, 1, 2))
        extension = "[extensions]\n\tobjectFormat = {}\n"
        sha1, sha256 = extension.format("sha1"), extension.format("sha256")
        for text, digits in (
            (zero, 40), (one, 40), ("", 40),
            (zero + "# objectFormat = sha256\n", 40), (one + "; [extensions] objectFormat = sha256\n", 40),
            (zero + "[demo]\n\tobjectformat = sha256\n", 40),
            (zero + '[extensions "demo"]\n\tobjectformat = sha256\n', 40),
            (one + '[demo]\n\tnote = "\\n[extensions]\\n objectFormat = sha256"\n', 40),
            (one + "[demo]\n\tnote = a \\\n[extensions]\n\tobjectFormat = sha256\n", 40),
            (one + f"[include]\n\tpath = {included}\n", 40),
            (one + sha1, 40), (one + sha256, 64), (sha256 + one, 64), (zero + sha256 + one, 64),
            (one + '[EXTENSIONS]\n\tOBJECTFORMAT = "sha"256 ; sha1\n', 64),
            (one + "[extensions] objectFormat = sha256\n", 64),
            (one + sha256 + sha1, 40), (one + sha1 + sha256, 64), (one + sha256 + "# objectFormat = sha1\n", 64),
            (sha256, 40),  # no version at all: Git ignores the extension
            # Git refuses each of these repositories.
            (zero + sha1, None), (zero + sha256, None), (one + zero + sha256, None), (two + sha256, None),
            (one + extension.format("SHA256"), None), (one + extension.format("sha512") + sha256, None),
            (extension.format("sha512"), None), (one + extension.format(""), None),
            (one + "[extensions]\n\tobjectFormat\n", None), (one + sha256 + "[broken\n", None),
            # The version is an integer, however Git lets one be spelled.
            *((version.format(spelled) + sha256, 64) for spelled in ("+1", "01", "0x1", "0X1", '" 1"', "-2")),
            *((version.format(spelled) + sha1, 40) for spelled in ("+1", "01", "0x1")),
            (version.format("-1") + sha256, 40), (one + version.format("-1") + sha256, 40),
            *(
                (version.format(spelled) + sha256, None)
                for spelled in ("00", "+0", "0x0", "0k", "02", "1k", "", "one", "08", "1.0", '"1 "', "4294967297")
            ),
            ("[core]\n\trepositoryformatversion\n" + sha256, None), (version.format("one") + one + sha256, None),
        ):
            with self.subTest(text):
                config.write_text(text, encoding="utf-8")
                asked = subprocess.run(
                    ["git", "rev-parse", "--show-object-format"], cwd=self.seed, check=False, capture_output=True
                )
                known = {b"sha1\n": 40, b"sha256\n": 64}.get(asked.stdout) if asked.returncode == 0 else None
                self.assertEqual(known, digits, "control: Git's own answer")
                self.assertEqual(wc._object_id_digits(shared), digits)
                refusal = wc.git_metadata_source_refusal(self.seed)
                if digits == 40:
                    self.assertIsNone(refusal)
                elif digits is None:
                    self.assertEqual(refusal, "unreadable_metadata: config")
                else:
                    self.assertIn("unreadable_metadata: HEAD", refusal or "")
        with self.subTest("a format Git refuses is never passed over for a blank HEAD"):
            head, kept_head = shared / "HEAD", (shared / "HEAD").read_bytes()
            config.write_text(zero + sha256, encoding="utf-8")
            head.write_bytes(b"\n")
            self.assertEqual(wc.git_metadata_source_refusal(self.seed), "unreadable_metadata: config")
            head.write_bytes(kept_head)
        config.write_bytes(kept)

        longer = self.root / "longer-ids"
        subprocess.run(["git", "init", "-q", "--object-format=sha256", str(longer)], check=True, capture_output=True)
        git(longer, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "x")
        commit = git(longer, "rev-parse", "HEAD").strip()
        self.assertEqual(len(commit), 64)
        self.assertIsNone(wc.git_repository_source_refusal(longer))
        (longer / ".git" / "HEAD").write_text(f"{commit}\n", encoding="utf-8")
        self.assertIsNone(wc.git_repository_source_refusal(longer))
        (longer / ".git" / "HEAD").write_text(f"{commit[:40]}\n", encoding="utf-8")
        self.assertIn("unreadable_metadata: HEAD", wc.git_repository_source_refusal(longer) or "")

    def test_only_an_include_git_follows_counts_as_one(self) -> None:
        worktree = self.prepared()
        own = self.seed / ".git" / "worktrees" / worktree.name / "config.worktree"
        body = self.seed / "guarded" / "zone" / "root.txt"
        self.assertTrue(body.is_file())
        for source in (own, self.seed / ".git" / "config"):
            kept = source.read_text(encoding="utf-8")
            for text, refused in (
                ("# [include] path = ../guarded/zone/root.txt\n", False),
                ("[includes]\n\tpath = ../guarded/zone/root.txt\n", False),
                ('[demo]\n\tnote = "[include]"\n', False),
                (f"[include]\n\tpath = {body}\n", True),
                (f'[INCLUDEIF "onbranch:none"] path = {body}\n', True),
                ("[include]\n\tpath\n", True),
                ("[include\n", True),
            ):
                with self.subTest(text, source=source.name):
                    source.write_text(kept + text, encoding="utf-8")
                    refusal = wc.git_metadata_source_refusal(worktree)
                    self.assertEqual(refusal, f"unreadable_metadata: {source.name} include" if refused else None)
            source.write_text(kept, encoding="utf-8")

    def test_object_stores_are_followed_to_the_end(self) -> None:
        objects = self.seed / ".git" / "objects"
        stores = [self.root / name / "objects" for name in ("lent-one", "lent-two")]
        for store in stores:
            (store / "info").mkdir(parents=True)
        (objects / "info" / "alternates").write_text(f"../../../lent-one/objects\n{self.root / 'gone'}\n", encoding="utf-8")
        (stores[0] / "info" / "alternates").write_text(f"{stores[1]}\n", encoding="utf-8")
        (stores[1] / "info" / "alternates").write_text(f"{objects}\n", encoding="utf-8")  # a loop ends
        self.assertIsNone(wc.git_metadata_source_refusal(self.seed))
        secret = self.root / "aliased-body.txt"
        secret.write_bytes(b"")
        pack = stores[1] / "pack"
        pack.mkdir()
        os.utime(pack, (0, 0))
        self.assertIsNone(wc.git_metadata_source_refusal(self.seed))
        (pack / "pack-0.idx").symlink_to(secret)
        self.assertEqual(wc.git_metadata_source_refusal(self.seed), "unreadable_metadata: objects/info/alternates")
        (pack / "pack-0.idx").unlink()
        for line in ('"quoted"', f"{self.root}/guarded/zone"):
            with self.subTest(line):
                (stores[1] / "info" / "alternates").write_text(f"{line}\n", encoding="utf-8")
                self.assertIsNotNone(wc.git_metadata_source_refusal(self.seed, protected_paths=("guarded/zone",)))
        (objects / "info" / "alternates").unlink()
        self.assertIsNone(wc.git_metadata_source_refusal(self.seed))

    def test_a_directory_of_objects_seen_plain_is_read_again_once_it_changed(self) -> None:
        place = self.root / "store"
        place.mkdir()
        (place / "one").write_bytes(b"")
        later = time.time_ns() + 5_000_000_000
        with mock.patch.object(wc.time, "time_ns", return_value=later):
            self.assertTrue(wc._plain_object_directory(place))
            with mock.patch.object(wc.os, "scandir", side_effect=AssertionError("read again")):
                self.assertTrue(wc._plain_object_directory(place))
            (place / "two").symlink_to(place / "one")
            self.assertFalse(wc._plain_object_directory(place))

    def test_a_bare_repository_is_judged_like_any_other(self) -> None:
        bare = self.root / "bare.git"
        git(self.root, "init", "-q", "--bare", str(bare))
        self.assertEqual(wc._git_directories(bare).git_dir, bare)
        self.assertIsNone(wc.git_metadata_source_refusal(bare))
        kept = self.root / "aliased-body.txt"
        (bare / "config").rename(kept)
        (bare / "config").symlink_to(kept)
        self.assertEqual(wc.git_metadata_source_refusal(bare), "unreadable_metadata: config")

    def test_untracked_nested_git_files_refuse_without_git_subprocess_opens(self) -> None:
        def reset_prepared(sparse_enabled: bool) -> Path:
            if self.worktree.exists():
                git(self.seed, "worktree", "remove", "--force", str(self.worktree))
                git(self.seed, "branch", "-D", "task/x")
            worktree = self.prepared()
            if not sparse_enabled:
                git(worktree, "config", "--worktree", "core.sparseCheckout", "false")
            return worktree

        # Control check: prove raw `git ls-files -z --others` in this Git
        # version actually opens and reads an untracked protected `.git` file.
        with self.subTest("control: raw git ls-files --others opens protected .git"):
            control = self.root / "control-git-others"
            control.mkdir()
            git(control, "init", "-q")
            (control / "README.md").write_text("control\n", encoding="utf-8")
            git(control, "add", "README.md")
            git(control, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
            dot_git = control / "guarded" / "zone" / ".git"
            dot_git.parent.mkdir(parents=True, exist_ok=True)
            dot_git.write_text("SYNTHETIC_CONTROL_SECRET\n", encoding="utf-8")
            with self._watch_kernel_file_opens([dot_git]) as events:
                subprocess.run(
                    ["git", "ls-files", "-z", "--others"], cwd=control, capture_output=True, check=True
                )
            self.assertTrue(events, "expected git ls-files --others to open guarded/zone/.git")

        def assert_no_git_scan_or_open(worktree: Path, watched: list[Path], expected: str) -> None:
            with (
                self._watch_kernel_file_opens(watched) as events,
                self._record_all_opens() as (py_opened, os_opened),
                self._record_subprocess_runs() as commands,
            ):
                refusal = wc.protected_body_checkout_refusal(worktree)
            self.assertIsNotNone(refusal)
            self.assertIn(expected, refusal)
            self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)
            self.assertEqual(events, [], f"unexpected kernel open/read events: {events}")
            self.assertFalse(any(str(p) in o for p in watched for o in py_opened), py_opened)
            self.assertFalse(any(str(p) in o for p in watched for o, _fd in os_opened), os_opened)
            self.assertEqual([cmd for cmd in commands if "--others" in cmd], [])
            self.assertEqual([cmd for cmd in commands if "status" in cmd], [])

        for sparse_enabled in (False, True):
            mode = "sparse=false" if not sparse_enabled else "sparse=true"

            with self.subTest(f"{mode}: guarded/zone/.git regular file"):
                worktree = reset_prepared(sparse_enabled)
                target = worktree / "guarded" / "zone" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("SYNTHETIC_PROTECTED_GITFILE\n", encoding="utf-8")
                assert_no_git_scan_or_open(worktree, [target], "protected_body_present")

            with self.subTest(f"{mode}: guarded/zone/.git symlink to protected body"):
                worktree = reset_prepared(sparse_enabled)
                secret = self.root / f"nested-symlink-secret-{int(sparse_enabled)}.txt"
                secret.write_text("SYNTHETIC_SYMLINK_SECRET\n", encoding="utf-8")
                target = worktree / "guarded" / "zone" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(secret)
                assert_no_git_scan_or_open(worktree, [secret], "protected_body_present")

            with self.subTest(f"{mode}: guarded/zone/.git hard link to protected body"):
                worktree = reset_prepared(sparse_enabled)
                secret = self.root / f"nested-hardlink-secret-{int(sparse_enabled)}.txt"
                secret.write_text("SYNTHETIC_HARDLINK_SECRET\n", encoding="utf-8")
                target = worktree / "guarded" / "zone" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                os.link(secret, target)
                assert_no_git_scan_or_open(worktree, [secret, target], "protected_body_present")

            with self.subTest(f"{mode}: guarded/zone/.git FIFO"):
                worktree = reset_prepared(sparse_enabled)
                target = worktree / "guarded" / "zone" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                os.mkfifo(target)
                assert_no_git_scan_or_open(worktree, [target], "protected_body_present")

            with self.subTest(f"{mode}: other/guarded/zone/.git regular file"):
                worktree = reset_prepared(sparse_enabled)
                target = worktree / "other" / "guarded" / "zone" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("SYNTHETIC_NESTED_DOMAIN_GITFILE\n", encoding="utf-8")
                assert_no_git_scan_or_open(worktree, [target], "protected_body_present")

            with self.subTest(f"{mode}: other/nested/.git regular file"):
                worktree = reset_prepared(sparse_enabled)
                target = worktree / "other" / "nested" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("SYNTHETIC_OUTSIDE_DOMAIN_GITFILE\n", encoding="utf-8")
                assert_no_git_scan_or_open(worktree, [target], "unreadable_metadata: untracked entries")

            with self.subTest(f"{mode}: other/nested/.git symlink to protected body"):
                worktree = reset_prepared(sparse_enabled)
                secret = self.root / f"outside-symlink-secret-{int(sparse_enabled)}.txt"
                secret.write_text("SYNTHETIC_OUTSIDE_SYMLINK\n", encoding="utf-8")
                target = worktree / "other" / "nested" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(secret)
                assert_no_git_scan_or_open(worktree, [secret], "unreadable_metadata: untracked entries")

            with self.subTest(f"{mode}: other/nested/.git hard link to protected body"):
                worktree = reset_prepared(sparse_enabled)
                secret = self.root / f"outside-hardlink-secret-{int(sparse_enabled)}.txt"
                secret.write_text("SYNTHETIC_OUTSIDE_HARDLINK\n", encoding="utf-8")
                target = worktree / "other" / "nested" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                os.link(secret, target)
                assert_no_git_scan_or_open(worktree, [secret, target], "unreadable_metadata: untracked entries")

            with self.subTest(f"{mode}: other/nested/.git FIFO"):
                worktree = reset_prepared(sparse_enabled)
                target = worktree / "other" / "nested" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                os.mkfifo(target)
                assert_no_git_scan_or_open(worktree, [target], "unreadable_metadata: untracked entries")

            with self.subTest(f"{mode}: other/nested git dir containing guarded/zone/secret.txt"):
                worktree = reset_prepared(sparse_enabled)
                nested = worktree / "other" / "nested"
                nested.mkdir(parents=True, exist_ok=True)
                git(nested, "init", "-q")
                secret = nested / "guarded" / "zone" / "secret.txt"
                secret.parent.mkdir(parents=True, exist_ok=True)
                secret.write_text("SYNTHETIC_INSIDE_NESTED_REPO\n", encoding="utf-8")
                assert_no_git_scan_or_open(worktree, [secret], "protected_body_present")

        for kind in ("regular", "fifo"):
            with self.subTest(f"drifted_checkout_loss_refusal: guarded/zone/.git ({kind})"):
                worktree = reset_prepared(True)
                sparse_file = Path(
                    git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "info/sparse-checkout")
                )
                sparse_file.write_text("/*\n", encoding="utf-8")
                git(worktree, "update-ref", "refs/remotes/origin/task/x", self.commit)
                time.sleep(0.05)
                git(worktree, "update-index", "--really-refresh")
                target = worktree / "guarded" / "zone" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                if kind == "regular":
                    target.write_text("SYNTHETIC_DRIFT_GITFILE\n", encoding="utf-8")
                else:
                    os.mkfifo(target)
                with (
                    self._watch_kernel_file_opens([target]) as events,
                    self._record_all_opens() as (py_opened, os_opened),
                    self._record_subprocess_runs() as commands,
                ):
                    proof = wc.drifted_checkout_loss_refusal(worktree, "task/x")
                self.assertIsNotNone(proof.refusal)
                self.assertIn("untracked protected-domain entry guarded/zone/", proof.refusal)
                self.assertEqual(events, [], f"unexpected kernel open/read events: {events}")
                self.assertFalse(any(str(target) in o for o in py_opened), py_opened)
                self.assertFalse(any(str(target) in o for o, _fd in os_opened), os_opened)
                self.assertEqual([cmd for cmd in commands if "--others" in cmd], [])
                self.assertEqual([cmd for cmd in commands if "status" in cmd], [])

    def test_untracked_nested_git_files_refuse_without_tracked_protected_entries(self) -> None:
        """Unconditional lstat scan refuses untracked nested .git even with zero tracked domain entries."""
        def make_clean_worktree(label: str, sparse_enabled: bool) -> Path:
            slug = re.sub(r"[^a-zA-Z0-9]+", "-", label).strip("-").lower()
            seed = self.root / f"clean-seed-{slug}"
            worktree = self.root / f"clean-wt-{slug}"
            seed.mkdir()
            git(seed, "init", "-q", "-b", "main")
            (seed / "README.md").write_text("clean repo\n", encoding="utf-8")
            git(seed, "add", "README.md")
            git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
            commit = git(seed, "rev-parse", "HEAD")
            git(seed, "worktree", "add", "--quiet", "--no-checkout", "-b", "task/clean", str(worktree), commit)
            self.assertIsNone(wc.install_protected_body_sparse(worktree))
            git(worktree, "read-tree", "--reset", "-u", commit)
            if not sparse_enabled:
                git(worktree, "config", "--worktree", "core.sparseCheckout", "false")
            head_paths = [p for p in git(worktree, "ls-tree", "-r", "--name-only", "HEAD").splitlines() if p]
            index_paths = [p for p in git(worktree, "ls-files").splitlines() if p]
            self.assertEqual([p for p in head_paths if wc.in_protected_body_domain(p)], [])
            self.assertEqual([p for p in index_paths if wc.in_protected_body_domain(p)], [])
            return worktree

        def assert_no_git_scan_or_open(worktree: Path, watched: list[Path], expected: str) -> None:
            with (
                self._watch_kernel_file_opens(watched) as events,
                self._record_all_opens() as (py_opened, os_opened),
                self._record_subprocess_runs() as commands,
            ):
                refusal = wc.protected_body_checkout_refusal(worktree, require_sparse=False)
            self.assertIsNotNone(refusal)
            self.assertIn(expected, refusal)
            self.assertNotIn(refusal, wc.REBUILDABLE_SPARSE_REFUSALS)
            self.assertEqual(events, [], f"unexpected kernel open/read events: {events}")
            self.assertFalse(any(str(p) in o for p in watched for o in py_opened), py_opened)
            self.assertFalse(any(str(p) in o for p in watched for o, _fd in os_opened), os_opened)
            self.assertEqual([cmd for cmd in commands if "--others" in cmd], [])
            self.assertEqual([cmd for cmd in commands if "status" in cmd], [])

        for sparse_enabled in (False, True):
            mode = "sparse=false" if not sparse_enabled else "sparse=true"

            with self.subTest(f"{mode}: guarded/zone/.git regular file"):
                worktree = make_clean_worktree(f"{mode}-domain-reg", sparse_enabled)
                target = worktree / "guarded" / "zone" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("SYNTHETIC_PROTECTED_GITFILE\n", encoding="utf-8")
                assert_no_git_scan_or_open(worktree, [target], "protected_body_present")

            with self.subTest(f"{mode}: guarded/zone/.git symlink to protected body"):
                worktree = make_clean_worktree(f"{mode}-domain-sym", sparse_enabled)
                secret = self.root / f"clean-domain-sym-secret-{int(sparse_enabled)}.txt"
                secret.write_text("SYNTHETIC_SYMLINK_SECRET\n", encoding="utf-8")
                target = worktree / "guarded" / "zone" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(secret)
                assert_no_git_scan_or_open(worktree, [secret], "protected_body_present")

            with self.subTest(f"{mode}: guarded/zone/.git hard link to protected body"):
                worktree = make_clean_worktree(f"{mode}-domain-hl", sparse_enabled)
                secret = self.root / f"clean-domain-hl-secret-{int(sparse_enabled)}.txt"
                secret.write_text("SYNTHETIC_HARDLINK_SECRET\n", encoding="utf-8")
                target = worktree / "guarded" / "zone" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                os.link(secret, target)
                assert_no_git_scan_or_open(worktree, [secret, target], "protected_body_present")

            with self.subTest(f"{mode}: guarded/zone/.git FIFO"):
                worktree = make_clean_worktree(f"{mode}-domain-fifo", sparse_enabled)
                target = worktree / "guarded" / "zone" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                os.mkfifo(target)
                assert_no_git_scan_or_open(worktree, [target], "protected_body_present")

            with self.subTest(f"{mode}: other/guarded/zone/.git regular file"):
                worktree = make_clean_worktree(f"{mode}-nested-domain-reg", sparse_enabled)
                target = worktree / "other" / "guarded" / "zone" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("SYNTHETIC_NESTED_DOMAIN_GITFILE\n", encoding="utf-8")
                assert_no_git_scan_or_open(worktree, [target], "protected_body_present")

            with self.subTest(f"{mode}: other/nested/.git regular file"):
                worktree = make_clean_worktree(f"{mode}-outside-reg", sparse_enabled)
                target = worktree / "other" / "nested" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("SYNTHETIC_OUTSIDE_DOMAIN_GITFILE\n", encoding="utf-8")
                assert_no_git_scan_or_open(worktree, [target], "unreadable_metadata: untracked entries")

            with self.subTest(f"{mode}: other/nested/.git symlink to protected body"):
                worktree = make_clean_worktree(f"{mode}-outside-sym", sparse_enabled)
                secret = self.root / f"clean-outside-sym-secret-{int(sparse_enabled)}.txt"
                secret.write_text("SYNTHETIC_OUTSIDE_SYMLINK\n", encoding="utf-8")
                target = worktree / "other" / "nested" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(secret)
                assert_no_git_scan_or_open(worktree, [secret], "unreadable_metadata: untracked entries")

            with self.subTest(f"{mode}: other/nested/.git FIFO"):
                worktree = make_clean_worktree(f"{mode}-outside-fifo", sparse_enabled)
                target = worktree / "other" / "nested" / ".git"
                target.parent.mkdir(parents=True, exist_ok=True)
                os.mkfifo(target)
                assert_no_git_scan_or_open(worktree, [target], "unreadable_metadata: untracked entries")

    def test_unreadable_metadata_is_never_read_as_nothing_there(self) -> None:
        worktree = self.prepared()
        with mock.patch.object(wc, "_git_metadata", return_value=None):
            self.assertIn("unreadable_metadata", wc.protected_body_checkout_refusal(worktree))
        failed = subprocess.CompletedProcess([], 128, b"", b"")
        with mock.patch.object(wc, "_git_metadata", return_value=failed):
            self.assertIn("unreadable_metadata", wc.protected_body_checkout_refusal(worktree))
            self.assertIsNone(wc.protected_body_tree_entries(worktree, self.commit))
        self.assertIsNone(wc.protected_body_tree_entries(worktree, ""))

    def _inspect_recording(self, worktree: Path, **kwargs: object) -> tuple[object, list[list[str]], list[str]]:
        """inspect_worktree, recording every Git command and every Python open."""
        commands: list[list[str]] = []
        opened: list[str] = []
        real_run = subprocess.run
        real_open = Path.open

        def recording_run(args, *a, **kw):
            commands.append(list(args))
            return real_run(args, *a, **kw)

        def recording_open(path, *args, **kw):
            opened.append(str(path))
            return real_open(path, *args, **kw)

        with mock.patch.object(wc.subprocess, "run", side_effect=recording_run), \
             mock.patch.object(Path, "open", recording_open):
            inspection = inspect_worktree(worktree, **kwargs)
        return inspection, commands, opened

    def test_untracked_domain_dirt_refuses_before_status_could_open_it(self) -> None:
        """Untracked domain content blocks, and is never listed through an exclude file."""
        cases = {
            "nested body": ("other/guarded/zone/new.txt", "synthetic one\n"),
            # Status would open this .gitignore to decide what to hide.
            "domain .gitignore": ("other/guarded/zone/.gitignore", "hidden.ban\n"),
            "root domain .gitignore": ("guarded/zone/.gitignore", "hidden.ban\n"),
            "named asset": (f"other/{SYNTHETIC_NAME}.bak", "synthetic named\n"),
        }
        for label, (dirt, text) in cases.items():
            with self.subTest(label=label):
                if self.worktree.exists():
                    git(self.seed, "worktree", "remove", "--force", str(self.worktree))
                    git(self.seed, "branch", "-D", "task/x")
                worktree = self.prepared()
                (worktree / dirt).parent.mkdir(parents=True, exist_ok=True)
                (worktree / dirt).write_text(text, encoding="utf-8")
                (worktree / dirt).with_name("hidden.ban").write_text("synthetic ignored\n", encoding="utf-8")
                inspection, commands, opened = self._inspect_recording(
                    worktree, materialized_paths=[dirt, "other", "guarded"]
                )
                self.assertEqual(inspection.kind, "protected_metadata_refused")
                self.assertIn("untracked domain content", inspection.detail)
                self.assertFalse(inspection.handoff_clean)
                self.assertEqual(inspection.fingerprint, "")
                self.assertFalse([command for command in commands if "status" in command])
                self.assertEqual([command for command in commands if "--others" in command], [])
                self.assertFalse(any("guarded/zone" in name or SYNTHETIC_NAME in name for name in opened))
                self.assertTrue((worktree / dirt).is_file(), "refusal never deletes the dirt")
                self.assertFalse(wc.is_reusable_dirt_entry("??", dirt, None, frozenset({dirt})))

    def test_empty_domain_directory_is_no_body(self) -> None:
        """An empty directory (a sandbox mask) holds nothing status could read."""
        worktree = self.prepared()
        (worktree / "guarded" / "zone").mkdir(parents=True)
        self.assertIsNone(wc.protected_body_checkout_refusal(worktree, require_sparse=True))
        self.assertEqual(inspect_worktree(worktree).kind, "clean")

    def test_head_index_union_refuses_same_path_drift_without_opening_it(self) -> None:
        other = git(self.seed, "rev-parse", f"{self.commit}:keep/tracked.txt")

        def head_only(worktree: Path) -> None:
            # Removed from the index while the body is back on disk: only HEAD names it.
            git(worktree, "update-index", "--force-remove", NESTED_COPY)
            (worktree / NESTED_COPY).parent.mkdir(parents=True, exist_ok=True)
            (worktree / NESTED_COPY).write_text("synthetic leftover\n", encoding="utf-8")

        def head_only_absent(worktree: Path) -> None:
            git(worktree, "update-index", "--force-remove", NESTED_COPY)

        def index_only(worktree: Path) -> None:
            git(worktree, "update-index", "--add", "--cacheinfo", f"100644,{other},guarded/zone/staged.txt")

        def object_drift(worktree: Path) -> None:
            git(worktree, "update-index", "--cacheinfo", f"100644,{other},{NESTED_COPY}")

        def mode_drift(worktree: Path) -> None:
            blob = git(worktree, "rev-parse", f":{NESTED_COPY}")
            git(worktree, "update-index", "--cacheinfo", f"100755,{blob},{NESTED_COPY}")

        cases = {
            "HEAD only, body on disk": (head_only, "in HEAD but not in the index"),
            "HEAD only, absent": (head_only_absent, "in HEAD but not in the index"),
            "index only": (index_only, "in the index but not in HEAD"),
            "object drift": (object_drift, "differs between HEAD and the index"),
            "mode drift": (mode_drift, "differs between HEAD and the index"),
        }
        for label, (damage, reason) in cases.items():
            with self.subTest(label=label):
                if self.worktree.exists():
                    git(self.seed, "worktree", "remove", "--force", str(self.worktree))
                    git(self.seed, "branch", "-D", "task/x")
                worktree = self.prepared()
                damage(worktree)
                inspection, commands, opened = self._inspect_recording(worktree)
                self.assertEqual(inspection.kind, "protected_metadata_refused")
                self.assertIn("protected_body_drift", inspection.detail)
                self.assertIn(reason, inspection.detail)
                self.assertEqual(inspection.fingerprint, "")
                self.assertFalse([command for command in commands if "status" in command])
                self.assertFalse(any("guarded/zone" in name for name in opened))

    def test_unmerged_domain_entry_refuses(self) -> None:
        worktree = self.prepared()
        blob = git(worktree, "rev-parse", f":{NESTED_COPY}")
        entries = "".join(
            f"100644 {blob} {stage}\t{NESTED_COPY}\n" for stage in (1, 2, 3)
        )
        git(worktree, "update-index", "--force-remove", NESTED_COPY)
        subprocess.run(
            ["git", "update-index", "--index-info"], cwd=worktree, input=entries.encode(), check=True
        )
        refusal = wc.protected_body_checkout_refusal(worktree)
        self.assertIn("is unmerged in the index", refusal)
        self.assertEqual(inspect_worktree(worktree).kind, "protected_metadata_refused")

    def test_context_paths_in_the_domain_are_refused_for_every_task(self) -> None:
        status = self.root / "status"
        (status / "docs").mkdir(parents=True)
        (status / "docs" / "alias").symlink_to(self.seed / "archive" / "untracked", target_is_directory=True)
        self.assertIn("protected body domain", wc.context_path_protection_error(status, NESTED_COPY, ()))
        self.assertIn("protected body domain", wc.context_path_protection_error(status, NAMED_COPY, ()))
        self.assertIsNone(wc.context_path_protection_error(status, "docs/readme.md", ()))
        self.assertIn("leaving its root", wc.context_path_protection_error(status, "docs/alias/guarded", ()))
        # Ancestor aliases inside the root: the alias target alone ("guarded",
        # "archive/untracked") is outside the domain, the resolved full path is
        # not. Generic names only; no body exists or is opened.
        (status / "guarded").mkdir()
        (status / "archive" / "untracked" / "guarded").mkdir(parents=True)
        (status / "docs" / "up").symlink_to("../guarded", target_is_directory=True)
        (status / "docs" / "copies").symlink_to("../archive/untracked/guarded", target_is_directory=True)
        (status / "docs" / "root").symlink_to("..", target_is_directory=True)
        (status / "docs" / "asset").symlink_to(f"../archive/untracked/{SYNTHETIC_NAME}.txt")
        for context in (
            "docs/up/zone/body.txt",
            "docs/up/zone",
            "docs/copies/zone/body.py.txt",
            "docs/root/guarded/../docs/up/zone/body.txt",
            "docs/asset",
        ):
            with self.subTest(context=context):
                self.assertIn(
                    "symlink alias into the protected body domain",
                    wc.context_path_protection_error(status, context, ()),
                )
        for context in ("docs/up", "docs/up/zone2/x.txt", "docs/copies/plain.md", "docs/root/docs/readme.md"):
            with self.subTest(context=context):
                self.assertIsNone(wc.context_path_protection_error(status, context, ()))
        # The task-specific rule keeps refusing an alias of a protected ancestor.
        self.assertIn("alias of protected path", wc.context_path_protection_error(status, "docs/up", GUARD))

    def test_context_metadata_names_the_literal_filesystem_entry(self) -> None:
        # A POSIX name may contain a literal backslash; a directory listing
        # yields it and the copy opens it, so its metadata is what is judged.
        status = self.root / "status"
        (status / "docs").mkdir(parents=True)
        (status / "guarded" / "zone").mkdir(parents=True)
        (status / "docs" / "alias\\leaf.md").symlink_to("../guarded/zone/empty.md")
        (status / "docs" / "note\\plain.md").touch()
        self.assertIn(
            "symlink alias into the protected body domain",
            wc.context_path_protection_error(status, "docs/alias\\leaf.md", ()),
        )
        self.assertIsNone(wc.context_path_protection_error(status, "docs/note\\plain.md", ()))
        # The logical name keeps its slash-normalized domain classification.
        self.assertIn("protected body domain", wc.context_path_protection_error(status, "docs\\guarded\\zone\\x", ()))


WORKFLOWS = THIS_DIR.parent / ".github" / "workflows"


def _load_workflow(name: str) -> dict:
    import yaml

    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _reference_scripts() -> tuple[str, str]:
    steps = _load_workflow("tooling-scope-review-gate.yml")["jobs"]["classify"]["steps"]
    return steps[0]["run"], steps[2]["run"]


class CheckoutBoundaryProofTests(unittest.TestCase):
    """The reference proof on a checkout made the way actions/checkout makes it.

    A synthetic namespace stands in for the production prefix; the named-asset
    pattern stays the production one and no file of that name exists here.
    """

    PREFIX = "guarded/zone"
    NESTED = "archive/untracked/guarded/zone/body.py.txt"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "gitconfig").touch()
        env = mock.patch.dict(
            os.environ, {"GIT_CONFIG_GLOBAL": str(self.root / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"}
        )
        env.start()
        self.addCleanup(env.stop)
        self.seed = self.root / "seed"
        self.origin = self.root / "origin.git"
        self.checkout = self.root / "checkout"
        git(self.root, "init", "--quiet", "-b", "dev", str(self.seed))
        git(self.seed, "config", "user.email", "test@example.invalid")
        git(self.seed, "config", "user.name", "Test")
        (self.seed / ".orchestrator").mkdir()
        (self.seed / ".orchestrator" / "worktree_cleanliness.py").write_bytes(
            (THIS_DIR / "worktree_cleanliness.py").read_bytes()
        )
        (self.seed / "keep.txt").write_text("keep\n", encoding="utf-8")
        (self.seed / self.NESTED).parent.mkdir(parents=True)
        (self.seed / self.NESTED).write_text("synthetic archived copy one\n", encoding="utf-8")
        git(self.seed, "add", ".")
        git(self.seed, "commit", "--quiet", "-m", "base")
        self.base = git(self.seed, "rev-parse", "HEAD")
        self.base_body = git(self.seed, "rev-parse", f"HEAD:{self.NESTED}")
        (self.seed / self.NESTED).write_text("synthetic archived copy two\n", encoding="utf-8")
        git(self.seed, "commit", "--quiet", "-am", "drift")
        self.drifted = git(self.seed, "rev-parse", "HEAD")
        self.drifted_body = git(self.seed, "rev-parse", f"HEAD:{self.NESTED}")
        git(self.seed, "branch", "drifted")
        git(self.seed, "reset", "--quiet", "--hard", self.base)
        git(self.root, "init", "--quiet", "--bare", str(self.origin))
        git(self.origin, "config", "uploadpack.allowFilter", "true")
        git(self.origin, "config", "uploadpack.allowAnySHA1InWant", "true")
        git(self.seed, "push", "--quiet", str(self.origin), "dev", "drifted")

    def action_checkout(self, patterns: list[str], ref: str = "dev") -> None:
        """git-source-provider.ts: filtered fetch, sparse setup, then checkout."""
        git(self.root, "init", "--quiet", str(self.checkout))
        git(self.checkout, "remote", "add", "origin", f"file://{self.origin}")
        git(self.checkout, "-c", "protocol.version=2", "fetch", "-q", "--no-tags", "--filter=blob:none",
            "origin", "+refs/heads/*:refs/remotes/origin/*")
        git(self.checkout, "config", "core.sparseCheckout", "true")
        sparse = self.checkout / ".git" / "info" / "sparse-checkout"
        sparse.parent.mkdir(exist_ok=True)
        sparse.write_text("\n".join(patterns) + "\n", encoding="utf-8")
        git(self.checkout, "checkout", "-q", "--force", "-B", "current", f"refs/remotes/origin/{ref}")

    def run_proof(self, compare: str | None = None) -> subprocess.CompletedProcess[str]:
        _preflight, proof = _reference_scripts()
        env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
        env.pop("PROTECTED_COMPARE_SHAS", None)
        if compare is not None:
            env["PROTECTED_COMPARE_SHAS"] = compare
        return subprocess.run(
            ["bash", "-e", "-c", proof.replace('denied = "tests/sources"', f'denied = "{self.PREFIX}"')],
            cwd=self.checkout, env=env, capture_output=True, text=True, check=False,
        )

    def local_objects(self) -> str:
        return git(self.checkout, "cat-file", "--batch-check", "--batch-all-objects")

    def test_nested_copy_stays_tracked_unmaterialized_and_unfetched(self) -> None:
        self.action_checkout(list(wc.protected_body_sparse_patterns((self.PREFIX,))))
        self.assertTrue((self.checkout / "keep.txt").is_file())
        self.assertFalse(os.path.lexists(self.checkout / self.NESTED))
        for compare in (None, f"{self.base} {self.base}"):
            proof = self.run_proof(compare)
            self.assertEqual(proof.returncode, 0, proof.stdout + proof.stderr)
        self.assertNotIn(self.base_body, self.local_objects())

    def test_old_root_only_deny_materializes_the_copy_and_is_refused(self) -> None:
        self.action_checkout(["/*", f"!/{self.PREFIX}"])
        self.assertTrue((self.checkout / self.NESTED).is_file(), "the hazard the domain exists for")
        proof = self.run_proof()
        self.assertNotEqual(proof.returncode, 0)
        self.assertIn("deny patterns changed", proof.stderr)
        self.assertIn("protected body domain", proof.stderr)

    def test_copy_differing_between_compared_commits_is_refused_without_fetching_either(self) -> None:
        self.action_checkout(list(wc.protected_body_sparse_patterns((self.PREFIX,))), ref="drifted")
        proof = self.run_proof(f"{self.base} {self.drifted}")
        self.assertNotEqual(proof.returncode, 0)
        self.assertIn("protected body domain differs between compared commits", proof.stderr)
        objects = self.local_objects()
        self.assertNotIn(self.base_body, objects)
        self.assertNotIn(self.drifted_body, objects)

    def test_unreadable_compared_commit_is_refused(self) -> None:
        self.action_checkout(list(wc.protected_body_sparse_patterns((self.PREFIX,))))
        proof = self.run_proof(f"{self.base} {'a' * 40}")
        self.assertNotEqual(proof.returncode, 0)
        self.assertIn("protected body domain unreadable at a compared commit", proof.stderr)


class ProtectedExecutionEnforcementTests(unittest.TestCase):
    """Real Bubblewrap probes against synthetic fixtures outside tests/sources."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "fleet-root"
        self.repo.mkdir()
        init_repo(self.repo)
        self.task = self.root / "task-worktree"
        git(self.repo, "worktree", "add", "--quiet", "-b", "task/GUARD-001", str(self.task))
        for checkout in (self.repo, self.task):
            (checkout / "guarded" / "zone").mkdir(parents=True)
            (checkout / "guarded" / "zone" / "canary.txt").write_text("synthetic canary\n", encoding="utf-8")
        (self.root / "alias").symlink_to(self.task / "guarded", target_is_directory=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run(self, script: str) -> subprocess.CompletedProcess[str]:
        argv = wc.protected_execution_argv(["sh", "-c", script], cwd=self.task, protected_paths=GUARD)
        return subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)

    def test_denied_through_relative_absolute_alias_fleet_root_and_proc_paths(self) -> None:
        sleeper = subprocess.Popen(["sleep", "30"])
        self.addCleanup(sleeper.kill)
        targets = [
            "guarded/zone/canary.txt",
            str(self.task / "guarded" / "zone" / "canary.txt"),
            str(self.root / "alias" / "zone" / "canary.txt"),
            str(self.repo / "guarded" / "zone" / "canary.txt"),
            f"/proc/{sleeper.pid}/root{self.task}/guarded/zone/canary.txt",
        ]
        for target in targets:
            with self.subTest(target=target):
                result = self._run(f"cat '{target}'")
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("synthetic canary", result.stdout)
        result = self._run(f"sh -c 'cat {targets[0]}'")
        self.assertNotEqual(result.returncode, 0)
        for target in ("guarded/zone/new.txt", str(self.repo / "guarded" / "zone" / "new.txt")):
            with self.subTest(write=target):
                self.assertNotEqual(self._run(f"echo x > '{target}'").returncode, 0)
        self.assertFalse((self.task / "guarded" / "zone" / "new.txt").exists())
        self.assertFalse((self.repo / "guarded" / "zone" / "new.txt").exists())

    def test_normal_read_write_commit_and_subprocess_still_work(self) -> None:
        identity = f"{os.getuid()}:{os.getgid()}"
        result = self._run(
            "set -e; cat tracked.txt; echo safe > safe.txt; python3 -c 'print(open(\"safe.txt\").read().strip())'; "
            "git add safe.txt; git -c user.email=t@example.invalid -c user.name=T commit -q -m safe; "
            "echo \"$(id -u):$(id -g)\"; grep -E '^(NoNewPrivs|CapEff)' /proc/self/status"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("base", result.stdout)
        self.assertIn("safe", result.stdout)
        self.assertIn(identity, result.stdout)
        self.assertRegex(result.stdout, r"NoNewPrivs:\s+1")
        self.assertRegex(result.stdout, r"CapEff:\s+0+\n")
        self.assertEqual(git(self.task, "log", "-1", "--format=%s"), "safe")

    def test_nested_foreign_checkout_uses_one_mask_and_shared_git_still_works(self) -> None:
        other = self.repo / "foreign-worktree"
        git(self.repo, "worktree", "add", "--quiet", "-b", "task/GUARD-FOREIGN", str(other))
        (other / "guarded").mkdir()
        for index in range(32):
            (other / "guarded" / f"existing-{index}.txt").write_text("unused\n", encoding="utf-8")

        plan = wc.plan_protected_execution(self.task, GUARD, alias_roots=[self.repo])
        foreign_operations = [op for op in plan.operations if op[1] == other or other in op[1].parents]
        self.assertEqual(foreign_operations, [("hide", other)])
        result = self._run(
            f"set -e; test ! -e '{other}/tracked.txt'; cat tracked.txt; git rev-parse --git-common-dir"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("base", result.stdout)
        self.assertIn(str(self.repo / ".git"), result.stdout)

    def test_missing_alias_paths_and_later_host_additions_stay_denied(self) -> None:
        """Nothing is created in another checkout, yet nothing added later shows through."""
        import shutil

        shutil.rmtree(self.repo / "guarded" / "zone")
        late_root = self.root / "late-worktree"
        runner_root = self.root / "runner-checkout"
        git(self.repo, "worktree", "add", "--quiet", "-b", "task/GUARD-RUNNER", str(runner_root))
        (runner_root / "guarded" / "zone").mkdir(parents=True)
        (runner_root / "guarded" / "zone" / "canary.txt").write_text("synthetic runner canary\n", encoding="utf-8")
        (runner_root / "runner-entry.txt").write_text("runner stays visible\n", encoding="utf-8")
        argv = wc.protected_execution_argv(
            [
                "sh",
                "-c",
                "while [ ! -e trigger ]; do sleep 0.05; done; "
                f"cat '{self.repo}/guarded/zone/late.txt'; echo rc1=$?; "
                f"cat '{late_root}/guarded/zone/canary.txt'; echo rc2=$?; "
                f"mkdir '{self.repo}/guarded/zone'; echo rc3=$?; "
                f"cat '{runner_root}/guarded/zone/canary.txt'; echo rc4=$?; "
                f"cat '{runner_root}/runner-entry.txt'; cat tracked.txt",
            ],
            cwd=self.task,
            protected_paths=GUARD,
            runner_root=runner_root,
        )
        self.assertFalse((self.repo / "guarded" / "zone").exists())
        process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        try:
            (self.repo / "guarded" / "zone").mkdir()
            (self.repo / "guarded" / "zone" / "late.txt").write_text("synthetic late\n", encoding="utf-8")
            git(self.repo, "worktree", "add", "--quiet", "-b", "task/GUARD-LATE", str(late_root))
            (late_root / "guarded" / "zone").mkdir(parents=True)
            (late_root / "guarded" / "zone" / "canary.txt").write_text("synthetic canary\n", encoding="utf-8")
        finally:
            (self.task / "trigger").touch()
        output, _ = process.communicate(timeout=60)
        self.assertNotIn("synthetic", output)
        for marker in ("rc1=0", "rc2=0", "rc3=0", "rc4=0"):
            self.assertNotIn(marker, output)
        self.assertIn("runner stays visible", output)
        self.assertIn("base", output)

    def test_process_filesystem_aliases_are_denied(self) -> None:
        holder = subprocess.Popen(["sleep", "30"], cwd=self.task / "guarded" / "zone")
        self.addCleanup(holder.kill)
        for alias in (f"/proc/{holder.pid}/cwd/canary.txt", f"/proc/{holder.pid}/root{self.task}/guarded/zone/canary.txt"):
            with self.subTest(alias=alias):
                result = self._run(f"cat '{alias}'")
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("synthetic canary", result.stdout)
        result = self._run("cd guarded/zone && cat /proc/self/cwd/canary.txt")
        self.assertNotEqual(result.returncode, 0)

    def test_missing_ancestor_keeps_shared_git_and_refuses_explicit_alias(self) -> None:
        import shutil

        shutil.rmtree(self.repo / "guarded")
        with self.assertRaises(wc.ProtectedExecutionUnavailable):
            wc.protected_execution_argv(["true"], cwd=self.task, protected_paths=GUARD, alias_roots=[self.repo])
        self.assertFalse((self.repo / "guarded").exists())

        other = self.root / "foreign-worktree"
        git(self.repo, "worktree", "add", "--quiet", "-b", "task/GUARD-FOREIGN", str(other))
        plan = wc.plan_protected_execution(self.task, GUARD)
        self.assertIn(("hide", other), plan.operations)
        self.assertFalse((other / "guarded").exists())
        self.assertIn("shadow", [op[0] for op in plan.operations if op[1] == self.repo])
        wc.probe_protected_execution(plan)

        (self.repo / "guarded").mkdir()
        result = subprocess.run(
            plan.wrap(["sh", "-c", f"test ! -e '{self.repo}/guarded' && git rev-parse --git-common-dir"]),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), str(self.repo / ".git"))

    def test_missing_or_fake_sandbox_refuses_before_launch(self) -> None:
        fake = self.root / "fake-bwrap"
        fake.write_text('#!/bin/sh\nwhile [ "$1" != "--" ]; do shift; done\nshift\nexec "$@"\n', encoding="utf-8")
        fake.chmod(0o755)
        for binary in (str(self.root / "missing-bwrap"), str(fake)):
            with self.subTest(binary=binary), self.assertRaises(wc.ProtectedExecutionUnavailable):
                wc.protected_execution_argv(["true"], cwd=self.task, protected_paths=GUARD, bwrap=binary)

    def test_symlinked_protected_ancestor_in_any_checkout_refuses(self) -> None:
        other = self.root / "other-worktree"
        git(self.repo, "worktree", "add", "--quiet", "-b", "task/GUARD-002", str(other))
        (other / "guarded").symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(wc.ProtectedExecutionUnavailable):
            wc.protected_execution_argv(["true"], cwd=self.task, protected_paths=GUARD)


class OwnerContinuationTests(unittest.TestCase):
    def test_only_same_owner_can_resume_exact_unsealed_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            git(repo, "init", "--quiet")
            git(repo, "config", "user.email", "test@example.invalid")
            git(repo, "config", "user.name", "Test")
            (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
            git(repo, "add", "tracked.txt")
            git(repo, "commit", "--quiet", "-m", "base")
            git(repo, "switch", "--quiet", "--create", "task/SEAL-001")
            (repo / "unfinished.py").write_text("print('finish me')\n", encoding="utf-8")
            inspection = inspect_worktree(repo)
            head_sha = git(repo, "rev-parse", "HEAD")
            state = {
                "worker_worktrees": {
                    "handoff_blocks": {
                        "SEAL-001": {
                            "owner": "Codex",
                            "workspace_path": str(repo.resolve()),
                            "workspace_branch": "task/SEAL-001",
                            "head_sha": head_sha,
                            "dirt_fingerprint": inspection.fingerprint,
                            "detail": inspection.detail,
                        }
                    }
                }
            }
            request = supervisor.DeliveryRequest(
                agent_id="codex",
                provider="codex",
                delivery_mode="codex",
                message="close out the existing worktree",
                task_id="SEAL-001",
                reason="owned_in_progress_dispatch",
            )
            task = {"id": "SEAL-001", "owner": "Codex"}

            allowed, _detail = supervisor.sealed_owner_continuation_allowed(
                {"schema": {"assignee_field": "owner"}},
                state,
                request,
                task,
                target_agent="codex",
                worktree_path=repo,
                branch="task/SEAL-001",
            )
            self.assertTrue(allowed)

            owner_ready_request = supervisor.DeliveryRequest(
                agent_id="codex",
                provider="codex",
                delivery_mode="codex",
                message="resume the existing worktree",
                task_id="SEAL-001",
                reason="owned_ready_dispatch",
            )
            allowed, _detail = supervisor.sealed_owner_continuation_allowed(
                {"schema": {"assignee_field": "owner"}},
                state,
                owner_ready_request,
                task,
                target_agent="codex",
                worktree_path=repo,
                branch="task/SEAL-001",
            )
            self.assertTrue(allowed)

            reviewer_request = supervisor.DeliveryRequest(
                agent_id="claude",
                provider="claude",
                delivery_mode="claude",
                message="review",
                task_id="SEAL-001",
                reason="review_ready_dispatch",
            )
            allowed, reason = supervisor.sealed_owner_continuation_allowed(
                {"schema": {"assignee_field": "owner"}},
                state,
                reviewer_request,
                task,
                target_agent="claude",
                worktree_path=repo,
                branch="task/SEAL-001",
            )
            self.assertFalse(allowed)
            self.assertEqual(reason, "not_owner_execution")

            (repo / "unfinished.py").write_text("print('changed')\n", encoding="utf-8")
            allowed, reason = supervisor.sealed_owner_continuation_allowed(
                {"schema": {"assignee_field": "owner"}},
                state,
                request,
                task,
                target_agent="codex",
                worktree_path=repo,
                branch="task/SEAL-001",
            )
            self.assertFalse(allowed)
            self.assertEqual(reason, "dirt_changed")

    def test_review_refresh_fast_forwards_to_the_immutable_submitted_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            git(repo, "init", "--quiet")
            git(repo, "config", "user.email", "test@example.invalid")
            git(repo, "config", "user.name", "Test")
            (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
            git(repo, "add", "tracked.txt")
            git(repo, "commit", "--quiet", "-m", "base")
            git(repo, "switch", "--quiet", "--create", "task/SEAL-REVIEW-001")
            (repo / "reviewed.txt").write_text("review head\n", encoding="utf-8")
            git(repo, "add", "reviewed.txt")
            git(repo, "commit", "--quiet", "-m", "review head")
            expected_head = git(repo, "rev-parse", "HEAD")
            git(repo, "switch", "--quiet", "--create", "dev")
            (repo / "dev-only.txt").write_text("newer dev head\n", encoding="utf-8")
            git(repo, "add", "dev-only.txt")
            git(repo, "commit", "--quiet", "-m", "dev advance")
            dev_head = git(repo, "rev-parse", "HEAD")
            git(repo, "switch", "--quiet", "task/SEAL-REVIEW-001")
            git(repo, "reset", "--hard", "HEAD~1")

            ok, status = supervisor._refresh_reused_worker_worktree(
                repo,
                repo,
                dev_head,
                "task/SEAL-REVIEW-001",
                required_head=expected_head,
            )

            self.assertTrue(ok, status)
            self.assertEqual(status, f"review_head_pinned_at_{expected_head[:12]}")
            self.assertEqual(git(repo, "rev-parse", "HEAD"), expected_head)


class HandoffTransitionTests(unittest.TestCase):
    def test_rejected_owner_exit_reopens_review_without_discarding_its_submission(self) -> None:
        task = {
            "id": "SEAL-REOPEN-001",
            "status": "review",
            "owner": "Codex",
            "reviewer": "Claude",
            "waiting_for": "Claude",
            "approved_head": "a" * 40,
            "review_submission": {"remote_sha": "b" * 40, "pr_number": 42},
        }
        status = {
            "tasks": [task],
            "handoffs": [{"task_id": task["id"], "status": "pending"}],
        }
        with (
            mock.patch.object(status_transition, "commit_canonical_task_transition", return_value=True),
            mock.patch.object(supervisor, "write_activity_log") as write_activity_log,
        ):
            changed = status_transition.reject_unsealed_worker_handoff(
                {"paths": {"status_file": "/tmp/status.json"}},
                status,
                task,
                worker_run_id="owner-run-1",
                reason="owner_dirty",
                detail="1 dirty change (1 untracked): probe.py",
            )

        self.assertTrue(changed)
        self.assertEqual(task["status"], "in_progress")
        self.assertNotIn("waiting_for", task)
        self.assertNotIn("approved_head", task)
        self.assertEqual(task["review_submission"]["pr_number"], 42)
        self.assertEqual(task["handoff_seal"]["status"], "rejected")
        self.assertEqual(status["handoffs"][0]["status"], "done")
        write_activity_log.assert_called_once()

    def test_runtime_state_preserves_only_valid_handoff_block_records(self) -> None:
        state = migrate_state(
            {
                "worker_worktrees": {
                    "leases": {},
                    "handoff_blocks": {"good": {"owner": "Codex"}, "bad": "not-a-record"},
                }
            }
        )

        self.assertEqual(state["worker_worktrees"]["handoff_blocks"], {"good": {"owner": "Codex"}})


if __name__ == "__main__":
    unittest.main()
